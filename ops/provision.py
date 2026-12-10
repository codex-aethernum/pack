#!/usr/bin/python3
"""Install reviewed fixed controllers; never start/restart the game or its timer."""
import json
import fcntl
import pwd
import re
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import subprocess
from release_gate import no_symlink_path
from github_source import REPOSITORY
from deployment_settings import setting, identifier, updates_url, coolify_url

HERE = Path(__file__).resolve().parent
ROOT = Path('/data/aethernum')
STATE = Path('/var/lib/homelab/aethernum')
TRUST = Path('/var/lib/homelab/aethernum-validation')


MODULES = ('compose.py', 'content.py', 'stage.py', 'deploy.py', 'release_gate.py',
           'validation_worker.py', 'world.py', 'validate_world.py', 'nbt.py', 'client_release.py',
           'github_source.py', 'deployment_settings.py')


def backup_installation(backup, installed, units, state, site):
    backup = no_symlink_path(backup)
    backup.mkdir(parents=True, mode=0o700)
    if installed.exists():
        shutil.copytree(no_symlink_path(installed), backup / 'handlers')
    (backup / 'units').mkdir(mode=0o700)
    for name in ('homelab-aethernum-deploy.service', 'homelab-aethernum-validation.service', 'homelab-aethernum-validation.path'):
        if (units / name).exists():
            shutil.copy2(no_symlink_path(units / name), backup / 'units' / name)
    for filename in ('state.json', 'target.json'):
        shutil.copy2(no_symlink_path(state / filename), backup / filename)
    shutil.copy2(no_symlink_path(site), backup / 'deployment.json')


def copy_handlers(source, install):
    for name in MODULES:
        original = no_symlink_path(source / name)
        destination = no_symlink_path(install / name)
        shutil.copyfile(original, destination)
        destination.chmod(0o644)
        if destination.read_bytes() != original.read_bytes():
            raise RuntimeError('Installed handler differs from reviewed source')


def validate_target(target):
    repositories = {REPOSITORY}
    legacy = setting('legacy_repository')
    if legacy is not None:
        if not isinstance(legacy, str) or not re.fullmatch('[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', legacy):
            raise ValueError('Invalid legacy repository identity')
        repositories.add(legacy)
    if target.get('repository') not in repositories or not re.fullmatch('[a-z0-9]{16,40}', target.get('service', '')):
        raise RuntimeError('Unexpected deployment target')


def main():
    if os.geteuid() != 0: raise RuntimeError('Installation requires the administrator boundary')
    for unit in ('homelab-aethernum-deploy.timer', 'homelab-aethernum-deploy.service',
                 'homelab-aethernum-validation.path', 'homelab-aethernum-validation.service'):
        if subprocess.run(['systemctl', 'is-active', '--quiet', unit]).returncode == 0:
            raise RuntimeError('Pause inactive project delivery triggers before installation: ' + unit)
    if not os.environ.get('AETHERNUM_SITE_CONFIG'):
        raise RuntimeError('Explicit external installation configuration required')
    site = no_symlink_path(os.environ['AETHERNUM_SITE_CONFIG'])
    info = site.stat()
    if info.st_uid != 0 or info.st_mode & 0o022 or not site.is_file():
        raise RuntimeError('Installation configuration must be root controlled')
    updates_url(); coolify_url()
    account = pwd.getpwnam(identifier('controller_user', 'aethernum'))
    if account.pw_uid != 1000 or account.pw_gid != 1000:
        raise RuntimeError('Existing runtime requires UID/GID 1000; migrate identity separately')
    credential = no_symlink_path(setting('credential_file', '/etc/credstore.encrypted/homelab-aethernum-deploy.cred'))
    if not credential.is_file(): raise RuntimeError('Existing encrypted controller credential required')
    # This upgrades the existing family deployment only. Infrastructure,
    # credentials and network provisioning remain separate explicit actions.
    for path in (ROOT, STATE): no_symlink_path(path)
    if not (STATE / 'target.json').is_file(): raise RuntimeError('Existing Coolify target is required')
    target = json.loads((STATE / 'target.json').read_text())
    validate_target(target)
    state = json.loads((STATE / 'state.json').read_text())
    if state.get('phase') != 'ready' or not state.get('verified') or state.get('pending_revision'):
        raise RuntimeError('Reconcile pending delivery before installing the controller')
    if not (ROOT / 'sources' / state['revision'] / '.source-ready').is_file():
        raise RuntimeError('Preserve the accepted source cache before the source transition')
    locks = []
    for path in (STATE / 'deploy.lock', TRUST / 'worker.lock'):
        stream = no_symlink_path(path).open('a')
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB); locks.append(stream)
    backup = Path('/var/lib/homelab/aethernum-controller-upgrades') / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ-github')
    installed = Path('/usr/local/libexec/homelab-aethernum')
    units = Path('/etc/systemd/system')
    backup_installation(backup, installed, units, STATE, site)
    for path in (ROOT / 'client-published', ROOT / 'client-published/releases', ROOT / 'client-prepared',
                 ROOT / 'http-temp', ROOT / 'game-temp', ROOT / 'validation'):
        no_symlink_path(path)
        path.mkdir(parents=True, exist_ok=True, mode=0o750)
        path.chmod(0o750); os.chown(path, 1000, 1000)
    no_symlink_path(TRUST)
    for parent in TRUST.parents:
        info = parent.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Trusted receipt parents must be root controlled')
    TRUST.mkdir(exist_ok=True, mode=0o750)
    os.chown(TRUST, 0, 1000); TRUST.chmod(0o750)
    if TRUST.stat().st_dev != STATE.stat().st_dev:
        raise RuntimeError('Atomic validation request handoff requires the same disk filesystem')
    temporary = Path(setting('root_temporary', '/var/cache/aethernum'))
    no_symlink_path(temporary)
    temporary.mkdir(exist_ok=True, mode=0o700)
    if temporary.stat().st_uid != 0 or temporary.stat().st_mode & 0o077:
        raise RuntimeError('Root temporary directory must be private')
    filesystem = subprocess.check_output(['findmnt', '-n', '-o', 'FSTYPE', '-T', str(temporary)], text=True).strip()
    if filesystem in ('tmpfs', 'ramfs'): raise RuntimeError('Disk-backed root temporary directory required')
    install = no_symlink_path('/usr/local/libexec/homelab-aethernum')
    install.mkdir(exist_ok=True, mode=0o755)
    os.chown(install, 0, 0); install.chmod(0o755)
    copy_handlers(HERE, install)
    for name in MODULES:
        os.chown(install / name, 0, 0)
    for path in ('/srv/aethernum', '/srv/aethernum-state', '/srv/aethernum-validation'):
        no_symlink_path(path)
        Path(path).mkdir(exist_ok=True, mode=0o700)
    controller = '''[Unit]
Description=Check and safely deploy the private Aethernum server
After=network-online.target
[Service]
Type=oneshot
User=@CONTROLLER_USER@
Group=@CONTROLLER_GROUP@
Environment=AETHERNUM_DATA_ROOT=/srv/aethernum AETHERNUM_STATE_ROOT=/srv/aethernum-state AETHERNUM_VALIDATION_ROOT=/srv/aethernum-validation
Environment=AETHERNUM_SITE_CONFIG=@SITE_CONFIG@
Environment=TMPDIR=/srv/aethernum/controller-temp TMP=/srv/aethernum/controller-temp TEMP=/srv/aethernum/controller-temp NODE_COMPILE_CACHE=/srv/aethernum/node-compile-cache PYTHONDONTWRITEBYTECODE=1
BindPaths=/data/aethernum:/srv/aethernum /var/lib/homelab/aethernum:/srv/aethernum-state
BindReadOnlyPaths=/var/lib/homelab/aethernum-validation:/srv/aethernum-validation
LoadCredentialEncrypted=aethernum-deploy:@CREDENTIAL@
ExecStart=/usr/bin/python3 -I -c "import sys, runpy; sys.path.insert(0,'/usr/local/libexec/homelab-aethernum'); runpy.run_module('deploy',run_name='__main__')"
TimeoutStartSec=20min
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/srv/aethernum /srv/aethernum-state
PrivateTmp=true
'''
    worker = '''[Unit]
Description=Validate an Aethernum candidate on an isolated existing-world copy
After=docker.service
[Service]
Type=oneshot
User=root
Group=@CONTROLLER_GROUP@
Environment=AETHERNUM_SITE_CONFIG=@SITE_CONFIG@
Environment=TMPDIR=@ROOT_TEMP@ TMP=@ROOT_TEMP@ TEMP=@ROOT_TEMP@ NODE_COMPILE_CACHE=@ROOT_TEMP@/node-compile-cache PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 -I -c "import sys, runpy; sys.path.insert(0,'/usr/local/libexec/homelab-aethernum'); runpy.run_module('validation_worker',run_name='__main__')"
TimeoutStartSec=20min
UMask=0027
TimeoutStopSec=2min
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/data/aethernum /var/lib/homelab/aethernum /var/lib/homelab/aethernum-validation @ROOT_TEMP@
PrivateTmp=true
'''
    path_unit = '''[Unit]
Description=Watch only the Aethernum validation request
[Path]
PathExists=/var/lib/homelab/aethernum/validation-request.json
Unit=homelab-aethernum-validation.service
[Install]
WantedBy=multi-user.target
'''
    for folder in ('controller-temp', 'node-compile-cache'):
        path = ROOT / folder
        no_symlink_path(path); path.mkdir(exist_ok=True, mode=0o700)
        os.chown(path, 1000, 1000); path.chmod(0o700)
    substitutions = {'@CONTROLLER_USER@': account.pw_name, '@CONTROLLER_GROUP@': account.pw_name,
                     '@ROOT_TEMP@': str(temporary), '@CREDENTIAL@': str(credential), '@SITE_CONFIG@': str(site)}
    for token, value in substitutions.items():
        if any(c.isspace() for c in value) or any(c in value for c in '\n\r%\"'):
            raise ValueError('Unsafe systemd installation parameter')
        controller = controller.replace(token, value); worker = worker.replace(token, value)
    target['repository'] = REPOSITORY
    target['source_provider'] = 'github'
    target['branch'] = 'main'
    (STATE / 'target.json').write_text(json.dumps(target, indent=2) + '\n')
    (units / 'homelab-aethernum-deploy.service').write_text(controller)
    (units / 'homelab-aethernum-validation.service').write_text(worker)
    (units / 'homelab-aethernum-validation.path').write_text(path_unit)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    # This is the only service activation: the existing game and deployment
    # timer keep their active/enabled/paused states.
    # The operator restores the previous trigger states only after file/units readback.
    print(json.dumps({'service': target['service'], 'prepared': True,
                      'backup': str(backup), 'triggers_resumed': False, 'game_start_requested': False}))


if __name__ == '__main__':
    main()
