"""Boot an existing-world checkpoint in a disposable, offline Docker instance."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid
import re
from compose import JAVA_IMAGE
from deployment_settings import setting
from world import Console, restore, digest
from nbt import fingerprint, compare, preservation_digest, FINGERPRINT_FORMAT


class CandidateRejected(RuntimeError):
    """The isolated candidate demonstrably failed its compatibility checks."""


def require_resources(root):
    # Reserve the disposable container's complete 6 GiB limit plus 2 GiB for
    # its fingerprint reader and the running family game. Do not start it by
    # relying on swap or by taking memory away from the accepted server.
    available = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
                         if line.startswith('MemAvailable:'))) * 1024
    if available < 8 * 1024**3 or shutil.disk_usage(root).free < 3 * 1024**3:
        raise OSError('Insufficient memory or disk headroom for isolated world validation')


def validate(root, revision, archive, *, timeout=600):
    root=Path(root);archive=Path(archive)
    if os.geteuid()!=0:raise RuntimeError('Validation needs the existing administrator boundary')
    if not re.fullmatch('[a-f0-9]{40}',revision):raise RuntimeError('Invalid candidate revision')
    if archive.is_symlink() or archive.resolve().parent!=(root/'backups').resolve():raise RuntimeError('Checkpoint must be in the project backup directory')
    require_resources(root)
    run='aethernum-validation-'+uuid.uuid4().hex[:12]
    work=root/'validation'/run
    work.mkdir(parents=True,mode=0o700)
    payload=work/'checkpoint'
    manifest=restore(archive,payload)
    before=fingerprint(payload/'world/world')
    (work/'world-before.json').write_text(json.dumps(before,separators=(',',':')))
    server=work/'server'
    subprocess.run(['cp','-a','--reflink=auto',str(root/'releases'/revision),str(server)],check=True)
    for name in ('logs','.mixin.out','.sable'):
        p=server/name
        if p.is_dir():shutil.rmtree(p)
    # The checkpoint's mutable user data is retained. Candidate rules from config,
    # defaultconfigs and KubeJS must still be exercised, never masked by old rules.
    for name in ('blueprints','local','patchouli_books','moonlight-global-datapacks','usernamecache.json'):
        src=payload/'server-state'/name
        if src.is_dir():shutil.copytree(src,server/name,dirs_exist_ok=True)
        elif src.is_file():shutil.copy2(src,server/name)
    (server/'.stop-requested').unlink(missing_ok=True)
    fifo=server/'console.fifo'
    fifo.unlink(missing_ok=True)
    (work/'temp').mkdir()
    for tree in (server,payload/'world',work/'temp'):
        os.chown(tree,1000,1000)
        for p in tree.rglob('*'):
            if not p.is_symlink():os.chown(p,1000,1000)
    mounts=[(server,'/server',False),(payload/'world','/world',False),
            (root/'base','/base',True),(root/'bootstrap','/opt/runtime',True),(work/'temp','/tmp',False)]
    assert all(not str(src.resolve()).startswith(str((root/'world').resolve())) for src,_,_ in mounts)
    args=['docker','create','--name',run,'--label','homelab.project=aethernum-validation',
          '--network','none','--read-only','--user','1000:1000','--init','--memory','6g','--memory-swap','8g',
          '--cpus','2','--pids-limit','512','--cap-drop','ALL','--security-opt','no-new-privileges:true',
          '--env','AETHERNUM_REVISION='+revision,'--env','TZ='+setting('timezone','UTC'),'--workdir','/server']
    for src,dst,ro in mounts:
        args+=['--mount',f'type=bind,src={src},dst={dst}'+(',readonly' if ro else '')]
    args+=['--entrypoint','/bin/sh',JAVA_IMAGE,'/server/start-server.sh']
    container=None
    try:
        container=subprocess.check_output(args,text=True).strip()
        observed=json.loads(subprocess.check_output(['docker','inspect',container]))[0]
        assert not observed['HostConfig']['PortBindings'] and observed['HostConfig']['NetworkMode']=='none'
        assert {m['Destination']:m['Source'] for m in observed['Mounts']}['/world']==str(payload/'world')
        subprocess.run(['docker','start',container],check=True,capture_output=True)
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            log=server/'logs/latest.log'
            text=log.read_text(errors='replace') if log.exists() else ''
            if 'AETHERNUM_RELEASE_READY='+revision in text and 'Done (' in text:
                probe=subprocess.run(['docker','exec',container,'java','-Xmx32m','-cp','/opt/runtime/health','MinecraftStatus'],capture_output=True,timeout=12)
                if probe.returncode==0:break
            status=json.loads(subprocess.check_output(['docker','inspect',container]))[0]['State']
            if not status['Running']:raise CandidateRejected('Isolated server exited before ready')
            time.sleep(3)
        else:raise CandidateRejected('Isolated world startup timed out')
        (work/'boot-observation.json').write_text(json.dumps({'revision':revision,'minecraft_status':True,
             'live_world_mounted':False,'published_ports':[],'network':'none','observed':time.time()}))
        # Vanilla executes condition and stop on the server thread. Exercise the
        # same idle guard used by the real deployment controller.
        Console(server,timeout=60).command('execute unless entity @a run stop','All dimensions are saved')
        exited=subprocess.run(['docker','wait',container],capture_output=True,text=True,timeout=60)
        if exited.returncode:
            raise subprocess.CalledProcessError(exited.returncode,exited.args,output=exited.stdout,stderr=exited.stderr)
        if exited.stdout.strip()!='0':raise CandidateRejected('Isolated world did not stop cleanly')
        after=fingerprint(payload/'world/world')
        (work/'world-after.json').write_text(json.dumps(after,separators=(',',':')))
        try:
            evidence=compare(before,after)
        except RuntimeError as error:
            raise CandidateRejected(str(error)) from error
        receipt={'format':1,'revision':revision,'checkpoint_sha256':digest(archive),
                 'checkpoint_revision':manifest['revision'],
                 'checkpoint_preservation_sha256':preservation_digest(before),
                 'preservation_format':FINGERPRINT_FORMAT,'checked_at':time.time(),'booted':True,
                 'minecraft_status':True,'clean_stop':True,'isolated_network':'none','published_ports':[],
                 'live_world_mounted':False,'work':str(work),**evidence}
        (work/'verification.json').write_text(json.dumps(receipt,indent=2)+'\n')
        return receipt
    finally:
        if container:
            (work/'container.log').write_bytes(subprocess.run(['docker','logs',container],capture_output=True).stdout)
            subprocess.run(['docker','stop','--time','30',container],capture_output=True)
            subprocess.run(['docker','rm',container],capture_output=True)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',default='/data/aethernum');p.add_argument('--revision',required=True);p.add_argument('--archive',required=True)
    a=p.parse_args();print(json.dumps(validate(a.root,a.revision,a.archive),indent=2))
