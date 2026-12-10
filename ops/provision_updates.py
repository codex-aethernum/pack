"""Prepare/start only the independent private client-file distributor in Coolify."""
import argparse
import base64
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import urllib.request
from compose import updates_compose, JAVA_IMAGE
from deployment_settings import setting, identifier, coolify_url

ROOT=Path('/data/aethernum')
STATE=Path('/var/lib/homelab/aethernum')
SUBNET=setting('updates_subnet', '10.253.240.0/28')
API=coolify_url()
NAME='homelab-aethernum-updates'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):return None


def atomic(path,data):
    temporary=path.with_suffix('.new')
    with temporary.open('w') as stream:
        json.dump(data,stream,indent=2);stream.flush();os.fsync(stream.fileno())
    temporary.replace(path)


def ensure_network(name):
    ids=subprocess.check_output(['docker','network','ls','-q'],text=True).split()
    networks=json.loads(subprocess.check_output(['docker','network','inspect',*ids]))
    existing=[n for n in networks if n['Name']==name]
    if existing:
        if len(existing)!=1 or not any(c.get('Subnet')==SUBNET for c in existing[0]['IPAM']['Config']):
            raise RuntimeError('Unexpected update service network')
        return
    wanted=ipaddress.ip_network(SUBNET)
    for network in networks:
        for config in network['IPAM'].get('Config') or []:
            if config.get('Subnet') and ':' not in config['Subnet'] and wanted.overlaps(ipaddress.ip_network(config['Subnet'])):
                raise RuntimeError('Update service subnet is occupied')
    for route in json.loads(subprocess.check_output(['ip','-j','-4','route','show','table','all'])):
        dst=route.get('dst')
        if dst and dst!='default' and wanted.overlaps(ipaddress.ip_network(dst,strict=False)):
            raise RuntimeError('Update service subnet conflicts with a route')
    subprocess.run(['docker','network','create','--subnet',SUBNET,'--gateway',str(next(wanted.hosts())),
                    '-o','com.docker.network.bridge.name='+identifier('updates_bridge', 'br-aeth-upd'),name],check=True,capture_output=True)


def verify_running(uuid):
    ids=subprocess.check_output(['docker','ps','-q','--filter','label=homelab.project=aethernum-updates'],text=True).split()
    containers=json.loads(subprocess.check_output(['docker','inspect',*ids])) if ids else []
    own=[c for c in containers if uuid in c['Name']]
    if len(own)!=1:raise RuntimeError('Expected exactly one running update distributor')
    c=own[0]
    if c['Config']['Image']!=JAVA_IMAGE or c['HostConfig']['PortBindings']:
        raise RuntimeError('Unexpected update image or published ports')
    mounts={m['Destination']:m for m in c['Mounts']}
    if set(mounts)!={'/published','/tmp'} or mounts['/published']['Source']!=str(ROOT/'client-published') or mounts['/published']['RW']:
        raise RuntimeError('Update distributor must only read the published client subtree')
    if mounts['/tmp']['Source']!=str(ROOT/'http-temp'):
        raise RuntimeError('Unexpected update temporary storage')
    return {'container':c['Name'],'published_ports':[],'world_mounted':False,'published_read_only':True}


def main(start=False):
    if os.geteuid()!=0:raise RuntimeError('Use the existing administrator boundary')
    # This encrypted credential already belongs to this project. Neither token is
    # written to source, the published directory, the container or command argv.
    credentials=json.loads(subprocess.check_output(['systemd-creds','decrypt','--name=aethernum-deploy',
        setting('credential_file', '/etc/credstore.encrypted/homelab-aethernum-deploy.cred'),'-']))
    def cf(path,data=None,method='GET'):
        req=urllib.request.Request(API+path,method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={'Authorization':'Bearer '+credentials['coolify'],'Content-Type':'application/json'})
        with urllib.request.build_opener(NoRedirect).open(req,timeout=30) as reply:return json.load(reply)
    game_target=json.loads((STATE/'target.json').read_text())
    game=cf('/services/'+game_target['service'])
    if game['name']!='homelab-aethernum':raise RuntimeError('Unexpected game resource')
    environment=game['environment'];project=environment['project']
    if project['uuid']!=identifier('coolify_project') or environment['uuid']!=identifier('coolify_environment') or game['server_id']!=setting('coolify_server_id'):
        raise RuntimeError('Unexpected homelab project/environment/server')
    for folder in ('client-published','client-published/releases','http-temp'):
        path=ROOT/folder
        if path.is_symlink():raise RuntimeError('Unexpected distributor directory symlink')
        path.mkdir(parents=True,exist_ok=True,mode=0o750);os.chown(path,1000,1000)
    target_path=STATE/'updates-target.json'
    services=cf('/services');existing=[s for s in services if s['name']==NAME]
    if len(existing)>1:raise RuntimeError('Duplicate update service names need reconciliation')
    state=json.loads(target_path.read_text()) if target_path.exists() else {}
    if state:
        if not existing or existing[0]['uuid']!=state['service']:raise RuntimeError('Update service identity changed')
    elif existing:
        state={'service':existing[0]['uuid'],'phase':'prepared'};atomic(target_path,state)
    else:
        # A lost create reply is reconciled by the exact unique name on a retry.
        created=cf('/services',{'name':NAME,'project_uuid':project['uuid'],'environment_uuid':environment['uuid'],
            'server_uuid':identifier('coolify_server_uuid'),'destination_uuid':identifier('coolify_destination_uuid'),
            'instant_deploy':False,'connect_to_docker_network':False,
            'docker_compose_raw':base64.b64encode(updates_compose('aethernumupdates00').encode()).decode(),
            'is_container_label_escape_enabled':False,'redact_all_env_values_in_logs':True},'POST')
        state={'service':created['uuid'],'phase':'prepared'};atomic(target_path,state)
    service=cf('/services/'+state['service'])
    if service['name']!=NAME or service.get('environment_id')!=game['environment_id'] or service.get('server_id')!=game['server_id']:
        raise RuntimeError('Update resource belongs to another environment')
    if service.get('status','').startswith('running'):
        evidence=verify_running(state['service']);state.update(phase='running',evidence=evidence);atomic(target_path,state)
        print(json.dumps({'service':state['service'],'running':True,'start_requested':False,**evidence}));return
    if state['phase']=='starting':raise RuntimeError('Prior start needs reconciliation; it is not repeated automatically')
    if not service.get('status','').startswith(('exited','stopped')):
        raise RuntimeError('Update service is not in a safely observed stopped state')
    ensure_network(state['service'])
    cf('/services/'+state['service'],{
        'docker_compose_raw':base64.b64encode(updates_compose(state['service']).encode()).decode(),
        'connect_to_docker_network':False,'is_container_label_escape_enabled':False,
        'redact_all_env_values_in_logs':True},'PATCH')
    if start:
        state['phase']='starting';atomic(target_path,state)
        cf('/services/'+state['service']+'/start',method='POST')
    print(json.dumps({'service':state['service'],'prepared':True,'start_requested':start,'game_mutations':False}))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--start',action='store_true');args=p.parse_args();main(args.start)
