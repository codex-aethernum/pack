#!/usr/bin/python3
"""Installed root-owned broker. No Git Python, credentials or live deployment."""
import fcntl
import json
import os
from pathlib import Path
import stat
import signal
import subprocess
import time
import uuid
from release_gate import (atomic_json, binding, no_removal, no_symlink_path,
                          online, receipt_for, revision, live_marker, world_still_current)
from release_gate import inherited_current, VALIDATION_ATTEMPTS, VALIDATION_BACKOFF
from release_gate import stopped_binding, require_stopped, PRESERVATION_SHA
from world import state_names, require_world, snapshot, digest
from validate_world import CandidateRejected, validate

ROOT = Path('/data/aethernum')
STATE = Path('/var/lib/homelab/aethernum')
TRUST = Path('/var/lib/homelab/aethernum-validation')


def read_request(path):
    path = no_symlink_path(path)
    # Bind validation and the bounded read to one descriptor, not two path
    # lookups in the controller-owned request directory.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            raise RuntimeError('Invalid validation request file')
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise RuntimeError('Invalid validation request size')
    request = json.loads(raw)
    base={'format','revision','previous','fingerprint'}
    if set(request) not in (base,base|{'mode','checkpoint_sha256'}) or request['format'] != 1:
        raise RuntimeError('Invalid validation request shape')
    if 'mode' in request:
        value=request['checkpoint_sha256']
        if request['mode']!='stopped' or not isinstance(value,str) or not PRESERVATION_SHA.fullmatch(value):
            raise RuntimeError('Invalid stopped checkpoint request')
    revision(request['revision']); revision(request['previous'])
    value = request['fingerprint']
    if not isinstance(value, str) or len(value) != 64 or any(c not in 'abcdef0123456789' for c in value):
        raise RuntimeError('Invalid candidate fingerprint')
    return request


def take_request():
    """Claim within the same mount; newer requests retain the watched name."""
    path = no_symlink_path(STATE) / 'validation-request.json'
    # ProtectSystem/ReadWritePaths creates separate bind mounts even when
    # stat().st_dev matches. Moving into TRUST can therefore fail with EXDEV.
    # The claimed file remains untrusted input; only write_receipt writes TRUST.
    incoming = path.with_name('.validation-incoming-' + uuid.uuid4().hex + '.json')
    try:
        path.replace(incoming)
    except FileNotFoundError:
        return None
    try:
        return read_request(incoming)
    finally:
        incoming.unlink(missing_ok=True)


def write_receipt(value):
    atomic_json(TRUST / 'receipt.json', value, 0o640)
    os.chown(TRUST / 'receipt.json', 0, 1000)


def process(request, *, attempts=1):
    if request.get('mode')=='stopped':
        return process_stopped(request,attempts=attempts)
    # Shared controller lock makes acceptance/current snapshot one operation.
    lock_path = no_symlink_path(STATE / 'deploy.lock')
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        current = json.loads(no_symlink_path(STATE / 'state.json').read_text())
        if current.get('phase') != 'ready' or not current.get('verified') or current.get('revision') != request['previous']:
            raise RuntimeError('Live accepted revision changed before validation')
        if current.get('pending_revision') != request['revision']:
            write_receipt({**request, 'status': 'deferred', 'checked_at': time.time(),
                           'reason': 'controller has queued a different candidate'})
            return
        require_world(no_symlink_path(ROOT / 'world'))
        no_symlink_path(ROOT / 'backups')
        no_symlink_path(ROOT / 'validation')
        previous_release = no_symlink_path(ROOT / 'releases' / request['previous'])
        for name in state_names(previous_release):
            no_symlink_path(previous_release / name)
        no_removal(ROOT, request['revision'], request['previous'])
        expected = binding(ROOT, request['revision'], request['previous'])
        if expected != request:
            raise RuntimeError('Staged candidate changed before validation')
        if not inherited_current(ROOT, request['revision'], request['previous']):
            write_receipt({**request, 'status': 'deferred', 'checked_at': time.time(),
                           'reason': 'previous runtime side-data changed before validation'})
            return
        # Capture before the idle probe: a join-and-leave racing that probe
        # must remain visible in the post-validation log scan.
        marker = live_marker(ROOT, request['previous'])
        try:
            count = online()
        except (OSError, ValueError, RuntimeError):
            count = None
        if count != 0:
            # Keep the request; an idle controller tick will retrigger it.
            write_receipt({**request, 'status': 'deferred', 'checked_at': time.time()})
            return
        write_receipt({**request, 'status': 'running', 'started': time.time(), 'attempts': attempts})
        checkpoint = snapshot(ROOT, request['previous'], live=True)
    finally:
        os.close(fd)
    verification = validate(ROOT, request['revision'], checkpoint['archive'])
    # Acceptance cannot be bound to files changed during an isolated boot.
    if binding(ROOT, request['revision'], request['previous']) != request:
        raise RuntimeError('Staged candidate changed during validation')
    result = {**request, 'status': 'passed', 'checked_at': time.time(),
              'checkpoint': checkpoint, 'verification': verification, 'live_marker': marker}
    try:
        idle = online() == 0
    except (OSError, ValueError, RuntimeError):
        idle = False
    if not world_still_current(ROOT, result) or not idle or not inherited_current(ROOT, request['revision'], request['previous']):
        result['status'] = 'deferred'
    write_receipt(result)


def stopped_checkpoint(request):
    current=json.loads(no_symlink_path(STATE/'state.json').read_text())
    if (current.get('phase')!='validating-stopped' or current.get('revision')!=request['revision']
            or current.get('previous')!=request['previous'] or current.get('validation')!=request):
        raise RuntimeError('Stopped validation state changed')
    checkpoint=current['checkpoint']
    archive=Path(checkpoint['archive'])
    # The unprivileged controller sees this same bind mount as /srv/aethernum.
    if archive.parent==Path('/srv/aethernum/backups'):
        archive=ROOT/'backups'/archive.name
    archive=no_symlink_path(archive)
    if archive.parent!=ROOT/'backups' or not archive.is_file():
        raise RuntimeError('Final checkpoint is outside the backup directory')
    if checkpoint.get('verified') is not True or checkpoint.get('consistency')!='stopped-instance':
        raise RuntimeError('Final checkpoint was not captured stopped')
    if stopped_binding(ROOT,request['revision'],request['previous'],checkpoint)!=request:
        raise RuntimeError('Stopped candidate binding changed')
    if digest(archive)!=request['checkpoint_sha256']:
        raise RuntimeError('Final checkpoint bytes changed')
    require_world(no_symlink_path(ROOT/'world'))
    no_removal(ROOT,request['revision'],request['previous'])
    require_stopped(ROOT,request['previous'])
    if not inherited_current(ROOT,request['revision'],request['previous']):
        raise RuntimeError('Stopped runtime side-data changed')
    return {**checkpoint,'archive':str(archive)}


def process_stopped(request, *, attempts):
    fd=os.open(no_symlink_path(STATE/'deploy.lock'),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        checkpoint=stopped_checkpoint(request)
        write_receipt({**request,'status':'running','started':time.time(),'attempts':attempts})
    finally:os.close(fd)
    verification=validate(ROOT,request['revision'],checkpoint['archive'])
    fd=os.open(no_symlink_path(STATE/'deploy.lock'),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        if stopped_checkpoint(request)!=checkpoint:raise RuntimeError('Final checkpoint state changed')
        if verification.get('checkpoint_sha256')!=request['checkpoint_sha256']:
            raise RuntimeError('Isolated result belongs to another checkpoint')
        write_receipt({**request,'status':'passed','checked_at':time.time(),
                       'checkpoint':checkpoint,'verification':verification})
    finally:os.close(fd)


def handle_request(request, prior):
    """Retry only classified infrastructure faults, with a finite boot budget."""
    state = receipt_for(prior, request)
    if state in ('failed', 'inspect') or (state == 'passed' and
            (request.get('mode')=='stopped' or world_still_current(ROOT, prior))):
        return
    if state == 'running' or (all(prior.get(k) == v for k, v in request.items()) and prior.get('status') == 'running'):
        # A previous worker may have died while its disposable server was active.
        # Do not silently start another instance before that outcome is inspected.
        write_receipt({**request, 'status': 'inspect', 'checked_at': time.time(),
                       'reason': 'previous validation outcome requires reconciliation'})
        return
    attempts = 1
    if state == 'deferred' and prior.get('retryable') is True:
        if time.time() < prior['retry_after']:
            return
        attempts = prior['attempts'] + 1
    try:
        process(request, attempts=attempts)
    except CandidateRejected as error:
        write_receipt({**request, 'status': 'failed', 'checked_at': time.time(),
                       'error': type(error).__name__, 'reason': 'candidate rejected by isolated verification'})
    except (OSError, subprocess.SubprocessError) as error:
        # Keep command output, environment and exception text out of receipts.
        result = {**request, 'checked_at': time.time(), 'attempts': attempts,
                  'error': type(error).__name__}
        if attempts < VALIDATION_ATTEMPTS:
            result.update(status='deferred', retryable=True,
                          retry_after=time.time() + VALIDATION_BACKOFF[attempts - 1],
                          reason='temporary validation infrastructure failure')
        else:
            result.update(status='inspect', reason='validation infrastructure retry budget exhausted')
        write_receipt(result)
    except Exception as error:
        write_receipt({**request, 'status': 'inspect', 'checked_at': time.time(),
                       'error': type(error).__name__, 'reason': 'unclassified validation failure requires inspection'})


def main():
    if os.geteuid() != 0: raise RuntimeError('Trusted validation worker requires root')
    def interrupted(signum, frame):
        raise RuntimeError('Validation worker interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    for path in (ROOT, STATE, TRUST): no_symlink_path(path)
    for parent in TRUST.parents:
        info = parent.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Trusted receipt parent is not root controlled')
    info = TRUST.stat()
    if info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError('Invalid trusted receipt directory')
    with (TRUST / 'worker.lock').open('w') as worker_lock:
        fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # A request arriving after the final check stays present and PathExists
        # starts another oneshot. Consumed failed requests cannot create a loop.
        while True:
            request = take_request()
            if request is None:
                break
            prior_path = TRUST / 'receipt.json'
            prior = json.loads(prior_path.read_text()) if prior_path.exists() else {}
            handle_request(request, prior)


if __name__ == '__main__':
    main()
