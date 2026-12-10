"""Build immutable packwiz client releases from explicitly allowed pack data."""
import json
import os
from pathlib import Path,PurePosixPath
import re
import shutil
import tempfile
import hashlib
from content import materialize,sha256

from deployment_settings import updates_url
BASE_URL=updates_url()
MANDATORY_CONFIGS={'config/coldsweat/main.toml','config/toughasnails/thirst.toml',
                   'config/toughasnails/temperature.toml','config/sol_valheim_reforged-common.toml'}
DEFAULT_CONFIGS={'config/appleskin-client.toml','config/MouseTweaks.cfg',
                 'config/controlling-client.toml','config/betteradvancements-client.toml',
                 'kubejs/config/client.json','kubejs/config/common.json'}


def policy(path):
    p=PurePosixPath(path)
    if p.is_absolute() or '..' in p.parts or any(c in path for c in '\\:\t\r\n'):
        raise ValueError('Unsafe client content path')
    # Match the client contract: AlmostUnified owns JSON rules, never repository
    # housekeeping files. This policy also generates the first-adoption baseline.
    if path in MANDATORY_CONFIGS or (path.startswith('config/almostunified/') and p.suffix=='.json'):
        return 'managed'
    if p.parts[0]=='mods' and len(p.parts)==2 and p.suffix=='.jar':return 'managed'
    if p.parts[0]=='defaultconfigs':return 'managed'
    if len(p.parts)>2 and p.parts[:2] in [('kubejs','server_scripts'),('kubejs','startup_scripts'),
            ('kubejs','client_scripts'),('kubejs','assets'),('kubejs','data')]:return 'managed'
    if path.startswith('resourcepacks/CodexAethernum/'):return 'managed'
    if path in DEFAULT_CONFIGS:return 'default'
    return None


def source_files(source):
    root=Path(source)/'minecraft'
    for folder in ('config','defaultconfigs','kubejs','resourcepacks'):
        if not (root/folder).is_dir():continue
        for path in sorted((root/folder).rglob('*')):
            relative=path.relative_to(root).as_posix()
            mode=policy(relative)
            if not mode:continue
            if path.is_symlink():raise ValueError('Client source symlink')
            if path.is_file():yield relative,path,mode


def records(source):
    result=[]
    for path,file,mode in source_files(source):
        result.append((path,file.stat().st_size,sha256(file),mode))
    lock=json.loads((Path(source)/'distribution/playable-mods.lock.json').read_text())
    mods=lock['mods']
    if len(mods)!=lock['client_count']:raise ValueError('Client manifest count mismatch')
    for item in mods:
        name='mods/'+item['filename']
        if policy(name)!='managed':raise ValueError('Unsafe mod filename')
        result.append((name,item['size'],item['sha256'],'managed'))
    if len({r[0].casefold() for r in result})!=len(result):raise ValueError('Case-colliding client files')
    return sorted(result)


def tsv(rows):
    return ''.join(f'{path}\t{size}\t{hash_}\t{mode}\n' for path,size,hash_,mode in rows).encode('utf-8')


def metadata(rows, revision):
    index='hash-format = "sha256"\n'
    for path,size,hash_,mode in rows:
        wire=('managed/' if mode=='managed' else 'defaults/')+path
        index+='\n[[files]]\nfile = '+json.dumps(wire)+'\nhash = "'+hash_+'"\n'
    index=index.encode()
    pack='name = "Codex Aethernum Family"\npack-format = "packwiz:1.1.0"\nversion = "'+revision+'"\n'
    pack+='\n[index]\nfile = "index.toml"\nhash-format = "sha256"\nhash = "'+hashlib.sha256(index).hexdigest()+'"\n'
    pack+='\n[versions]\nminecraft = "1.21.1"\nneoforge = "21.1.251"\n'
    return index,pack.encode()


def verify_release(path, revision=None):
    path=Path(path)
    revision=revision or path.name
    if not re.fullmatch('[a-f0-9]{40}',revision):raise ValueError('Invalid release identity')
    rows=[]
    for line in (path/'files.tsv').read_text().splitlines():
        name,size,hash_,mode=line.split('\t');rows.append((name,int(size),hash_,mode))
        if mode not in ('managed','default') or policy(name)!=mode:raise ValueError('Invalid published policy')
        if int(size)<0 or not re.fullmatch('[a-f0-9]{64}',hash_):raise ValueError('Invalid content identity')
        wire=path/('managed' if mode=='managed' else 'defaults')/name
        if any(p.is_symlink() for p in (wire,*wire.parents)):raise ValueError('Published symlink')
        if wire.stat().st_size!=int(size) or sha256(wire)!=hash_:raise ValueError('Published content mismatch')
    if rows!=sorted(rows) or len({r[0].casefold() for r in rows})!=len(rows):
        raise ValueError('Invalid published file set')
    index,pack=metadata(rows,revision)
    if (path/'index.toml').read_bytes()!=index or (path/'pack.toml').read_bytes()!=pack:
        raise ValueError('Published packwiz metadata mismatch')
    expected={'files.tsv','index.toml','pack.toml'}|{
        ('managed/' if mode=='managed' else 'defaults/')+name for name,_,_,mode in rows}
    actual=set()
    for item in path.rglob('*'):
        if item.is_symlink():raise ValueError('Published symlink')
        if item.is_file():actual.add(item.relative_to(path).as_posix())
    if actual!=expected:raise ValueError('Unexpected published content')
    return rows


def build(source,root,revision):
    if not re.fullmatch('[a-f0-9]{40}',revision):raise ValueError('Invalid release identity')
    source,root=Path(source),Path(root)
    versions=json.loads((source/'release.json').read_text())
    if versions['minecraft']!='1.21.1' or versions['neoforge']!='21.1.251':
        raise RuntimeError('Minecraft and loader changes require a separate migration')
    # Candidates stay outside the HTTP document root until live acceptance.
    destination=root/'client-prepared'/revision
    published=root/'client-published/releases'/revision
    expected=records(source)
    for existing in (published,destination):
        if existing.exists():
            if verify_release(existing)!=expected:raise RuntimeError('Immutable release differs; never overwrite it')
            return existing
    destination.parent.mkdir(parents=True,exist_ok=True)
    for parent in (destination.parent,):
        parent.chmod(0o750)
        if os.geteuid()==0:os.chown(parent,1000,1000)
    with tempfile.TemporaryDirectory(prefix='.building-',dir=destination.parent) as temp:
        temp=Path(temp)
        mods=json.loads((source/'distribution/playable-mods.lock.json').read_text())['mods']
        for item in mods:materialize(item,temp/'managed/mods',root/'cache')
        for name,path,mode in source_files(source):
            target=temp/('managed' if mode=='managed' else 'defaults')/name
            target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(path,target)
        (temp/'files.tsv').write_bytes(tsv(expected))
        index,pack=metadata(expected,revision)
        (temp/'index.toml').write_bytes(index)
        (temp/'pack.toml').write_bytes(pack)
        verify_release(temp,revision)
        # A root-operated recovery build must remain readable by the UID1000
        # read-only HTTP container. Only the safe published subtree is exposed.
        for path in temp.rglob('*'):
            path.chmod(0o755 if path.is_dir() else 0o644)
        temp.chmod(0o755)
        # All files are client-safe; no source archives, server properties,
        # profiles, maps, worlds, tokens or controller state are under this root.
        temp.rename(destination)
    return destination


def promote(root,revision,accepted):
    if accepted.get('phase')!='ready' or accepted.get('revision')!=revision or not accepted.get('verified'):
        raise RuntimeError('Only a verified running server release can be published')
    root=Path(root);published=root/'client-published';release=published/'releases'/revision
    prepared=root/'client-prepared'/revision
    if not release.exists():
        verify_release(prepared)
        release.parent.mkdir(parents=True,exist_ok=True)
        for parent in (published,release.parent):
            parent.chmod(0o750)
            if os.geteuid()==0:os.chown(parent,1000,1000)
        prepared.rename(release)
    verify_release(release)
    text='format.version=1\nrelease='+revision+'\npack.sha256='+sha256(release/'pack.toml')+'\nfiles.sha256='+sha256(release/'files.tsv')+'\n'
    temporary=published/'current.properties.new'
    with temporary.open('w') as stream:
        stream.write(text);stream.flush();os.fsync(stream.fileno())
    temporary.replace(published/'current.properties')
    return {'release':revision,'pack_sha256':sha256(release/'pack.toml'),'files_sha256':sha256(release/'files.tsv')}
