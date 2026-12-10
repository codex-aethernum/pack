"""World preservation, native checkpoints and verified isolated restores."""
import hashlib
import gzip
import json
import os
from pathlib import Path
import shutil
import stat
import tarfile
import tempfile
import time

MUTABLE = ('blueprints', 'local', 'patchouli_books', 'moonlight-global-datapacks',
           'usernamecache.json', 'config', 'defaultconfigs', 'server.properties',
           'whitelist.json', 'release-ready.json', 'kubejs')
NON_STATE = {'mods','libraries','world','logs','.mixin.out','.sable','dynamic-data-pack-cache',
             'console.fifo','start-server.sh','content-manifest.json','.stop-requested','.ever-started'}


class SnapshotBusy(BlockingIOError):
    """No consistent copy was published; a bounded retry may succeed later."""


def changed_files(before, after):
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def side_changes(before, after):
    result=[]
    for folder in before.keys() | after.keys():
        result.extend(folder+'/'+name for name in changed_files(before.get(folder,{}),after.get(folder,{})))
    return sorted(result)


def state_names(release):
    """Unknown mod side-data is part of the backup, not disposable by default."""
    names=set(MUTABLE)
    for path in Path(release).iterdir():
        if path.name in NON_STATE:continue
        if path.is_symlink():
            # These are included once in persistent world data.
            if path.name in {'ops.json','banned-players.json','banned-ips.json','usercache.json'}:continue
            raise RuntimeError('Unexpected side-data symlink')
        names.add(path.name)
    return sorted(n for n in names if (Path(release)/n).exists())


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def require_world(persistent):
    world = Path(persistent) / 'world'
    if world.is_symlink() or not (world / 'level.dat').is_file():
        raise RuntimeError('Existing world/level.dat is required; refusing a new empty world')
    if (world / 'level.dat').stat().st_size == 0:
        raise RuntimeError('World metadata is empty')
    return world


def inventory(root):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise RuntimeError('Unexpected symlink in persistent data: ' + str(path.relative_to(root)))
        if path.is_file():
            result[path.relative_to(root).as_posix()] = {'size': path.stat().st_size, 'sha256': digest(path)}
    return result


class Console:
    def __init__(self, release, timeout=20):
        self.release, self.timeout = Path(release), timeout

    def command(self, command, expected):
        log = self.release / 'logs/latest.log'
        position = log.stat().st_size
        fd = os.open(self.release / 'console.fifo', os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                raise RuntimeError('Console is not the expected FIFO')
            os.write(fd, (command + '\n').encode())
        finally:
            os.close(fd)
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            with log.open('rb') as stream:
                stream.seek(position)
                text = stream.read().decode(errors='replace')
            if expected in text:
                return text
            time.sleep(.1)
        raise RuntimeError('Console did not acknowledge ' + command)


def snapshot(root, revision, *, live=True, attempts=3):
    """Use vanilla save-all/flush; accept only a byte-stable checkpoint window.

    No game stop is needed. Independent mod writes or player logout during the
    snapshot invalidate that attempt. Autosave is never disabled.
    Offline callers must have stopped their isolated instance before this call.
    """
    root = Path(root)
    persistent, release = root / 'world', root / 'releases' / revision
    require_world(persistent)
    backups = root / 'backups'
    backups.mkdir(exist_ok=True)
    name = time.strftime('%Y%m%d-%H%M%S') + '-' + revision[:12] + '-' + str(time.time_ns())[-6:]
    console = Console(release)
    with tempfile.TemporaryDirectory(prefix='.checkpoint-', dir=backups) as temporary:
        payload = Path(temporary) / 'payload'
        for attempt in range(attempts):
            if payload.exists():
                shutil.rmtree(payload)
            if live:
                console.command('save-all flush', 'Saved the game')
            before = inventory(persistent)
            names=state_names(release)
            mutable_before = {n: inventory(release / n) if (release / n).is_dir()
                              else {'@file': {'size': (release/n).stat().st_size, 'sha256': digest(release/n)}}
                              for n in names}
            shutil.copytree(persistent, payload / 'world')
            for n in mutable_before:
                source, target = release/n, payload/'server-state'/n
                target.parent.mkdir(parents=True, exist_ok=True)
                if source.is_dir(): shutil.copytree(source, target)
                else: shutil.copy2(source, target)
            after = inventory(persistent)
            mutable_after = {n: inventory(release / n) if (release / n).is_dir()
                             else {'@file': {'size': (release/n).stat().st_size, 'sha256': digest(release/n)}}
                             for n in mutable_before}
            copied = {n: inventory(payload/'server-state'/n) if (payload/'server-state'/n).is_dir()
                      else {'@file': {'size': (payload/'server-state'/n).stat().st_size, 'sha256': digest(payload/'server-state'/n)}}
                      for n in mutable_before}
            if names==state_names(release) and before == after == inventory(payload/'world') and mutable_before == mutable_after == copied:
                break
            diagnostics={'world_changed':changed_files(before,after),
                         'world_copy_mismatch':changed_files(before,inventory(payload/'world')),
                         'side_changed':side_changes(mutable_before,mutable_after),
                         'side_copy_mismatch':side_changes(mutable_before,copied),
                         'side_names_changed':sorted(set(names)^set(state_names(release)))}
        else:
            # Retain paths only, never inventory contents or file bodies. This
            # distinguishes a busy player/world from a copying defect without
            # weakening the consistency check or publishing a partial archive.
            diagnostics={k:v[:32] for k,v in diagnostics.items()}
            path=backups/('.checkpoint-unavailable-'+name+'.json')
            fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'w') as stream:json.dump(diagnostics,stream,indent=2)
            raise SnapshotBusy('No byte-stable checkpoint; no archive published. Changed paths: '+json.dumps(diagnostics))
        files = inventory(payload)
        mods = {p.name: {'size': p.stat().st_size, 'sha256': digest(p)}
                for p in sorted((release/'mods').glob('*.jar'))}
        manifest = {'format': 1, 'revision': revision, 'created': time.time(), 'server_mods': mods,
                    'consistency': 'native-save-all-flush-and-stable-file-window' if live else 'stopped-instance',
                    'files': files}
        (payload/'checkpoint.json').write_text(json.dumps(manifest, indent=2)+'\n')
        archive = backups / (name+'.tar.gz')
        temporary_archive = backups / (name+'.tar.gz.partial')
        with tarfile.open(temporary_archive, 'w:gz') as package:
            package.add(payload, arcname='checkpoint')
        check_archive(temporary_archive)
        temporary_archive.replace(archive)
        receipt = {'archive': str(archive), 'sha256': digest(archive), 'size': archive.stat().st_size,
                   'revision': revision, 'files': len(files), 'verified': True, 'consistency': manifest['consistency']}
        archive.with_suffix('.json').write_text(json.dumps(receipt, indent=2)+'\n')
        return receipt


def check_archive(archive):
    # tar ends before gzip's trailer. Read through EOF explicitly to verify CRC
    # and truncation, including bytes after the last tar member.
    with gzip.open(archive, 'rb') as stream:
        while stream.read(1024*1024):
            pass
    with tarfile.open(archive, 'r:gz') as package:
        members = package.getmembers()
        names = [m.name for m in members]
        if len(names) != len(set(names)):
            raise RuntimeError('Duplicate checkpoint member')
        for member in members:
            p = Path(member.name)
            if p.is_absolute() or '..' in p.parts or p.parts[0] != 'checkpoint' or not (member.isfile() or member.isdir()):
                raise RuntimeError('Unsafe checkpoint member')
        manifest = json.load(package.extractfile('checkpoint/checkpoint.json'))
        expected = manifest['files']
        actual = {m.name[len('checkpoint/'):]: m for m in members if m.isfile() and m.name != 'checkpoint/checkpoint.json'}
        if set(actual) != set(expected):
            raise RuntimeError('Checkpoint file set mismatch')
        for name, record in expected.items():
            with package.extractfile(actual[name]) as stream:
                if actual[name].size != record['size'] or hashlib.file_digest(stream, 'sha256').hexdigest() != record['sha256']:
                    raise RuntimeError('Checkpoint content mismatch: ' + name)
        if 'world/world/level.dat' not in actual:
            raise RuntimeError('Checkpoint has no existing world')
        return manifest


def restore(archive, destination):
    """Never merge an archive into existing data, especially live data."""
    destination = Path(destination)
    if destination.exists():
        raise RuntimeError('Restore destination must not exist')
    manifest = check_archive(archive)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.restore-', dir=destination.parent) as temp:
        with tarfile.open(archive, 'r:gz') as package:
            package.extractall(temp, filter='data')
        payload = Path(temp)/'checkpoint'
        require_world(payload/'world')
        payload.rename(destination)
    return manifest
