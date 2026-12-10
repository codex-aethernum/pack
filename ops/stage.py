"""Build a server directory from source data and pinned mod content."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import uuid
import zipfile
import time
import re
from content import materialize, sha256
from compose import JAVA_IMAGE
from world import require_world
from client_release import policy, source_files
from deployment_settings import setting

RETAIN_IGNORED={'mods','libraries','world','logs','.mixin.out','.sable',
               'dynamic-data-pack-cache','console.fifo','start-server.sh','server.properties',
               'release-ready.json','content-manifest.json','.stop-requested','.ever-started',
               'eula.txt','ops.json','banned-players.json','banned-ips.json','usercache.json'}


def temporary_spark_recording(relative):
    # Spark 1.10.124 TemporaryFiles + AsyncProfilerJob: nanoTime hex names,
    # deleteOnExit recordings. Keep config, about.txt and unknown files strict.
    return re.fullmatch(r'config/spark/(?:tmp|tmp-client)/spark-[0-9a-f]{1,16}-profile-data\.jfr\.tmp',
                        str(relative)) is not None


def whitelist_bytes(release, previous):
    configured = setting('whitelist', release.get('whitelist'))
    prior = previous / 'whitelist.json' if previous else None
    raw = None
    if prior and prior.exists():
        if prior.is_symlink() or not prior.is_file():
            raise RuntimeError('Existing whitelist must be a regular file')
        raw = prior.read_bytes()
        entries = json.loads(raw)
    else:
        if not isinstance(configured, list) or not configured:
            raise RuntimeError('An existing or explicitly configured whitelist is required')
        entries = [{'name': name, 'uuid': str(uuid.UUID(bytes=hashlib.md5(
            ('OfflinePlayer:' + name).encode()).digest(), version=3))} for name in configured
            if isinstance(name, str)]
        if len(entries) != len(configured):
            raise ValueError('Invalid whitelist names')
    if not isinstance(entries, list) or not entries:
        raise ValueError('Empty or invalid existing whitelist')
    names, identities = set(), set()
    for entry in entries:
        name, identity = entry['name'], str(uuid.UUID(entry['uuid']))
        if (not re.fullmatch('[A-Za-z0-9_]{3,16}', name) or name in names or identity in identities):
            raise ValueError('Invalid or duplicate whitelist identity')
        names.add(name); identities.add(identity)
    if configured is not None and (not isinstance(configured, list) or set(configured) != names):
        raise RuntimeError('Changing existing player authorization requires a separate migration')
    return raw if raw is not None else (json.dumps(entries, indent=2) + '\n').encode()


def retained_fingerprint(release):
    """The previous runtime state inherited by a prepared release, without logs/caches."""
    release=Path(release);files={}
    for path in sorted(release.iterdir()):
        if path.name in RETAIN_IGNORED or path.is_symlink():continue
        for item in ([path] if path.is_file() else sorted(path.rglob('*'))):
            if item.is_symlink():raise RuntimeError('Unexpected symlink in retained runtime state')
            if item.is_file() and not temporary_spark_recording(item.relative_to(release)):
                files[item.relative_to(release).as_posix()]=sha256(item)
    return hashlib.sha256(json.dumps(files,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def stage(source, root, revision, previous=None, refresh_previous=False):
    source, root = Path(source), Path(root)
    require_world(root / 'world')
    release = json.loads((source / 'release.json').read_text())
    assert release['minecraft'] == '1.21.1' and release['neoforge'] == '21.1.251'
    assert release['java_image'] == JAVA_IMAGE and release['heap_mib'] == 4096
    assert release['port'] == 25565
    lock = json.loads((source / 'distribution/playable-mods.lock.json').read_text())
    assert len(lock['mods']) == lock['client_count'] and lock['client_count'] > 0
    mods = [m for m in lock['mods'] if m['server']]
    assert len(mods) == lock['server_count'] and lock['server_count'] > 0
    assert len({m['filename'] for m in lock['mods']}) == lock['client_count']
    old_release = root / 'releases' / previous if previous else None
    old_lock = root / 'sources' / previous / 'distribution/playable-mods.lock.json' if previous else None
    if old_lock and old_lock.exists():
        old_mods = {m['slug'] for m in json.loads(old_lock.read_text())['mods'] if m['server']}
        if old_mods - {m['slug'] for m in mods}:
            raise RuntimeError('Removing server content mods requires a separately verified migration')
    destination = root / 'releases' / revision
    if destination.exists():
        assert (destination / 'release-ready.json').is_file(), 'Incomplete release needs inspection'
        if not refresh_previous:return destination
        if previous==revision or (destination/'.ever-started').exists() or (destination/'logs').exists():
            raise RuntimeError('Cannot refresh a release which may have run; retain it for explicit recovery')
        # Preserve the old prepared copy, including all copied personal side-data.
        # Only a never-started candidate is replaced; no live data is removed.
        history=root/'prepared-history';history.mkdir(exist_ok=True)
        destination.rename(history/(revision+'-'+str(time.time_ns())))
    inherited=retained_fingerprint(old_release) if old_release and old_release.is_dir() else None
    authorization = whitelist_bytes(release, old_release)
    temporary = root / 'releases' / (revision + '.building')
    if temporary.exists():
        shutil.rmtree(temporary)
    temporary.mkdir(parents=True)
    shutil.copyfile(source / 'ops/start-server.sh', temporary / 'start-server.sh')
    if old_release and old_release.is_dir():
        def ignore_recordings(directory, names):
            return [name for name in names
                    if temporary_spark_recording((Path(directory)/name).relative_to(old_release))
                    and not (Path(directory)/name).is_dir()]
        # Preserve generated configuration and user content before applying the
        # explicitly owned rules. Unknown future mod state is retained by default.
        for path in old_release.iterdir():
            if path.name in RETAIN_IGNORED or path.is_symlink():continue
            if path.is_dir():shutil.copytree(path,temporary/path.name,dirs_exist_ok=True,ignore=ignore_recordings)
            elif path.is_file():shutil.copy2(path,temporary/path.name)
        # Retaining personal KubeJS data must not retain an obsolete managed
        # script as well as its replacement. Delete only proven old ownership.
        wanted={name for name,_,mode in source_files(source) if mode=='managed'}
        for name,baseline,mode in source_files(root/'sources'/previous):
            target=temporary/name
            if mode=='managed' and name not in wanted and target.exists():
                if target.is_symlink() or not target.is_file() or sha256(target)!=sha256(baseline):
                    raise RuntimeError('Removed managed server file has local changes; preserve and inspect')
                target.unlink()
    for folder in ('config', 'defaultconfigs', 'kubejs', 'resourcepacks', 'blueprints'):
        original = source / 'minecraft' / folder
        if original.is_dir():
            for path in original.rglob('*'):
                if path.is_symlink():raise RuntimeError('Source symlink not allowed')
                if not path.is_file():continue
                relative=path.relative_to(source/'minecraft');target=temporary/relative
                if temporary_spark_recording(relative):continue
                # Blueprints are personal; other configs are initial defaults.
                mandatory=policy(relative.as_posix())=='managed'
                if mandatory or not target.exists():
                    target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(path,target)
    scripts = temporary / 'kubejs/server_scripts'
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / 'family_release.js').write_text(
        "ServerEvents.loaded(event => console.info('AETHERNUM_RELEASE_READY=" + revision + "'))\n")
    for mod in mods:
        path = materialize(mod, temporary / 'mods', root / 'cache')
        with zipfile.ZipFile(path) as jar:
            assert jar.testzip() is None, 'Invalid mod archive'
    libraries = json.loads((source / 'distribution/server-libraries.lock.json').read_text())
    for item in libraries['files']:
        assert item['path'].startswith('libraries/') and '..' not in Path(item['path']).parts
        path = root / 'base' / item['path']
        assert path.stat().st_size == item['size'] and sha256(path) == item['sha256']
    (temporary / 'libraries').symlink_to('/base/libraries')
    (temporary / 'world').symlink_to('/world/world')
    for name in ('ops.json', 'banned-players.json', 'banned-ips.json', 'usercache.json'):
        persistent = root / 'world' / name
        if not persistent.exists():
            persistent.write_text('[]\n')
        (temporary / name).symlink_to('/world/' + name)
    (temporary / 'whitelist.json').write_bytes(authorization)
    properties = {
        'server-ip': '', 'server-port': 25565, 'online-mode': 'false',
        'white-list': 'true', 'enforce-whitelist': 'true', 'enforce-secure-profile': 'false',
        'max-players': 4, 'view-distance': release['view_distance'],
        'simulation-distance': release['simulation_distance'], 'motd': release['motd'],
        'enable-command-block': 'false', 'enable-rcon': 'false', 'enable-query': 'false',
        'spawn-protection': 0, 'level-name': 'world', 'difficulty': 'normal',
        'gamemode': 'survival', 'allow-flight': 'true',
    }
    assert 2 <= properties['view-distance'] <= 10 and 2 <= properties['simulation-distance'] <= 10
    # Java properties supports escaped Unicode on every platform.
    text = ''.join(str(k) + '=' + str(v) + '\n' for k, v in properties.items())
    (temporary / 'server.properties').write_bytes(text.encode('ascii', 'backslashreplace').replace(b'\\x', b'\\u00'))
    (temporary / 'eula.txt').write_text('eula=true\n')
    if inherited is not None and inherited!=retained_fingerprint(old_release):
        raise RuntimeError('Previous runtime data changed while staging; defer and refresh the prepared candidate')
    (temporary / 'release-ready.json').write_text(json.dumps({'revision': revision, 'server_mods': len(mods),
        'previous':previous,'inherited_fingerprint':inherited}) + '\n')
    if os.geteuid()==0:
        os.chown(temporary,1000,1000)
        for path in temporary.rglob('*'):
            if not path.is_symlink():os.chown(path,1000,1000)
    temporary.rename(destination)
    return destination
