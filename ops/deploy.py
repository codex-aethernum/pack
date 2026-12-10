#!/usr/bin/python3
import base64
import hashlib
import github_source
from deployment_settings import coolify_url
import fcntl
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import shutil
import time
import urllib.request
import zipfile
from compose import game_compose
from stage import stage
from client_release import build, promote
from world import Console, require_world, snapshot
from nbt import fingerprint as world_fingerprint, preservation_digest
from release_gate import (binding, guarded_stop, maintenance, no_removal, online,
                          queue, read_receipt, receipt_for, request_validation, world_still_current)
from release_gate import inherited_current, no_symlink_path, PRESERVATION_SHA, stopped_binding, require_stopped

ROOT = Path(os.environ.get('AETHERNUM_DATA_ROOT', '/data/aethernum'))
STATE = Path(os.environ.get('AETHERNUM_STATE_ROOT', '/var/lib/homelab/aethernum'))
TRUST = Path(os.environ.get('AETHERNUM_VALIDATION_ROOT', '/var/lib/homelab/aethernum-validation'))
REPOSITORY = github_source.REPOSITORY


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(host, token, path, data=None, method='GET'):
    headers = {'Authorization': 'Bearer ' + token,
               'Content-Type': 'application/json', 'Accept': 'application/json'}
    request = urllib.request.Request(host + path, method=method, headers=headers,
        data=json.dumps(data).encode() if data is not None else None)
    with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as reply:
        raw = reply.read(100 * 1024 * 1024 + 1)
    assert len(raw) <= 100 * 1024 * 1024
    return raw


def save(state):
    temporary = STATE / 'state.tmp'
    with temporary.open('w') as stream:
        json.dump(state, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(STATE / 'state.json')


def unpack(raw, destination):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        files = archive.infolist()
        assert len(files) <= 3000 and sum(x.file_size for x in files) <= 100 * 1024 * 1024
        prefix = files[0].filename.split('/')[0]
        for item in files:
            path = Path(item.filename)
            assert not path.is_absolute() and '..' not in path.parts and '\\' not in item.filename
            assert path.parts[0] == prefix and (item.external_attr >> 16) & 0o170000 != 0o120000
            relative = Path(*path.parts[1:])
            if not relative.parts or item.is_dir():
                continue
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(item))


def cache_source(raw, destination, origin=None):
    temporary = destination.with_name(destination.name + '.downloading')
    if temporary.exists():
        shutil.rmtree(temporary)
    temporary.mkdir(parents=True)
    unpack(raw, temporary)
    if origin is not None:
        (temporary / '.source-origin.json').write_text(json.dumps({**origin, 'archive_sha256': hashlib.sha256(raw).hexdigest()}) + '\n')
    (temporary / '.source-ready').write_text(destination.name + '\n')
    if destination.exists():
        shutil.rmtree(destination)
    temporary.rename(destination)


def wait_service_stopped(cf, service):
    # Coolify queues stop asynchronously and rejects start while its resource
    # still says running. Wait for the API's observed terminal state.
    for _ in range(90):
        resource = cf('/services/' + service)
        assert resource['uuid'] == service
        states = [resource.get('status', '')] + [a.get('status', '') for a in resource.get('applications', [])]
        if states and all(s.startswith(('exited', 'stopped')) for s in states):
            return
        time.sleep(2)
    raise RuntimeError('Coolify stop did not finish')


def release_ready(revision, *, accepted=False):
    log = ROOT / 'releases' / revision / 'logs/latest.log'
    if not log.exists():
        return False
    try:
        if accepted:
            # Only an already verified ready state may use continuity evidence.
            # Daily log rotation removes the boot marker from latest.log. A
            # fresh native reply through this release's FIFO binds the observed
            # game to this directory; status on the shared port alone cannot.
            Console(ROOT / 'releases' / revision).command('list', 'players online:')
        elif ('AETHERNUM_RELEASE_READY=' + revision) not in log.read_text(errors='replace'):
            return False
        online()
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def stopped_world_equivalence(root, receipt):
    """Compare preserved fields of the actual stopped world to the tested copy.

    This is evidence for those fields only, not a future compatibility guarantee.
    Missing/old proofs and unreadable worlds must take the safe old-files path.
    """
    expected = receipt.get('verification', {}).get('checkpoint_preservation_sha256')
    result = {'matched': False, 'expected': expected}
    if not isinstance(expected, str) or not PRESERVATION_SHA.fullmatch(expected):
        result['reason'] = 'validated checkpoint preservation digest unavailable'
        return result
    try:
        result['observed'] = preservation_digest(world_fingerprint(
            no_symlink_path(Path(root) / 'world/world')))
        result['matched'] = result['observed'] == expected
    except Exception as error:
        result['error'] = type(error).__name__
        result['reason'] = 'stopped current world preservation digest unavailable'
    return result


def activate(current, cf, service, status):
    sha=current['revision'];release=ROOT/'releases'/sha
    current['phase']='stopping'
    save(current)
    cf('/services/' + service + '/stop', method='POST')
    wait_service_stopped(cf, service)
    current['phase'] = 'patching'
    save(current)
    cf('/services/' + service, {
        'docker_compose_raw': base64.b64encode(game_compose(service, sha).encode()).decode(),
        'connect_to_docker_network': False, 'is_container_label_escape_enabled': False,
        'redact_all_env_values_in_logs': True}, 'PATCH')
    current['phase'] = 'starting'
    save(current)
    log = release / 'logs/latest.log'
    if log.exists():
        log.rename(log.with_name('before-start-' + str(time.time_ns()) + '.log'))
    cf('/services/' + service + '/start', method='POST')
    for _ in range(180):
        if release_ready(sha):
            current.update(phase='verified', verified=time.time())
            save(current)
            status('success', 'Minecraft status and running release verified')
            current['phase'] = 'ready'
            save(current)
            promote(ROOT, sha, current)
            print('Aethernum release verified: ' + sha)
            return
        time.sleep(5)
    raise RuntimeError('New game release failed readiness checks')


def recover_previous(current, accepted, cf, service, status, reason):
    sha=current['revision'];old=current['previous'];expected=current['validation']
    current.update(phase='restoring-previous-stop', accepted=accepted,
                   recovery_reason=reason,
                   rejected_candidate={'revision': sha, 'checkpoint': current['checkpoint'],
                       'checkpoint_equivalence': current['checkpoint_equivalence'],
                       'validation': expected})
    save(current)
    cf('/services/' + service + '/stop', method='POST')
    wait_service_stopped(cf, service)
    current['phase'] = 'restoring-previous-start'
    save(current)
    old_log = ROOT / 'releases' / old / 'logs/latest.log'
    if old_log.exists():
        old_log.rename(old_log.with_name('before-recovery-' + str(time.time_ns()) + '.log'))
    cf('/services/' + service + '/start', method='POST')
    for _ in range(180):
        if release_ready(old):
            current = {**accepted, 'phase': 'ready', 'verified': time.time(),
                       'blocked_revision': sha, 'rejected_candidate': current['rejected_candidate'],
                       'pending_reason': current['recovery_reason']}
            save(current)
            promote(ROOT, old, current)
            status('failure', 'Previous server restarted with current world; candidate needs checkpoint or side-data review')
            return
        time.sleep(5)
    raise RuntimeError('Previous release restart did not reach readiness')


def finish_stopped(current, cf, service, status):
    sha=current['revision'];old=current['previous'];accepted=current['accepted']
    maintenance(ROOT,accepted)
    expired=time.time()>current['final_validation_deadline']
    try:require_stopped(ROOT,old)
    except (OSError,ValueError,RuntimeError) as error:
        expired=time.time()>current['final_validation_deadline']
        current['stopped_observation_error']=type(error).__name__
        if expired:
            current.update(phase='inspect-stopped',pending_reason='Final stop is uncertain; reconcile before restart')
        save(current)
        status('failure' if expired else 'pending','Cannot confirm stopped server; no uncertain restart repeated')
        return
    if expired:
        recover_previous(current,accepted,cf,service,status,'Final stopped verification timed out')
        return
    try:expected=stopped_binding(ROOT,sha,old,current['checkpoint'])
    except (OSError,ValueError,RuntimeError):
        recover_previous(current,accepted,cf,service,status,'Stopped candidate identity is unavailable')
        return
    if expected!=current['validation'] or not inherited_current(ROOT,sha,old):
        recover_previous(current,accepted,cf,service,status,'Stopped candidate or runtime state changed')
        return
    try:receipt=read_receipt(TRUST)
    except FileNotFoundError:receipt={}
    except (OSError,ValueError,RuntimeError):
        recover_previous(current,accepted,cf,service,status,'Trusted final verification receipt is unavailable')
        return
    outcome=receipt_for(receipt,expected)
    if outcome=='passed':
        current['checkpoint_equivalence']=stopped_world_equivalence(ROOT,receipt)
        save(current)
        if not current['checkpoint_equivalence']['matched']:
            recover_previous(current,accepted,cf,service,status,'Stopped world changed after final validation')
            return
        if time.time()>current['final_validation_deadline']:
            recover_previous(current,accepted,cf,service,status,'Final verification exceeded its deadline')
            return
        activate(current,cf,service,status)
        return
    if outcome in ('failed','inspect','invalid'):
        recover_previous(current,accepted,cf,service,status,'Final stopped verification failed or timed out')
        return
    if outcome!='running' and not (outcome=='deferred' and receipt.get('retryable') is True
                                  and time.time()<receipt['retry_after']):
        request_validation(STATE,expected)
    status('pending','Maintenance: waiting for final stopped checkpoint verification')


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'deploy.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        credentials = json.loads((Path(os.environ['CREDENTIALS_DIRECTORY']) / 'aethernum-deploy').read_text())
        target = json.loads((STATE / 'target.json').read_text())
        if (target.get('repository') != REPOSITORY or
                not re.fullmatch('[a-z0-9]{16,40}', target.get('service', ''))):
            raise RuntimeError('Unexpected Coolify deployment target')
        cf = lambda path, data=None, method='GET': json.loads(api(coolify_url(), credentials['coolify'], path, data, method))
        current = json.loads((STATE / 'state.json').read_text()) if (STATE / 'state.json').exists() else {}
        sha = current.get('revision')
        def status(state, description, revision=None):
            record = {'state': state, 'description': description, 'revision': revision or sha,
                      'source_repository': REPOSITORY, 'observed_at': datetime.now(timezone.utc).isoformat()}
            temporary = STATE / 'delivery-status.new'
            temporary.write_text(json.dumps(record) + '\n')
            temporary.replace(STATE / 'delivery-status.json')
        require_world(ROOT / 'world')
        if current.get('phase')=='validating-stopped':
            finish_stopped(current,cf,target['service'],status)
            return
        if current.get('phase') in ('restoring-previous-stop', 'restoring-previous-start'):
            # Only positive readiness reconciles a lost restart reply; an
            # uncertain stop/start is never repeated automatically.
            if current['phase'] == 'restoring-previous-start' and release_ready(current['previous']):
                current = {**current['accepted'], 'phase': 'ready', 'verified': time.time(),
                           'blocked_revision': current['revision'], 'rejected_candidate': current.get('rejected_candidate'),
                           'pending_reason': current.get('recovery_reason', 'checkpoint or runtime side-data changed during shutdown; inspect candidate')}
                save(current)
            else:
                raise RuntimeError('Previous-release restart requires reconciliation')
        if current.get('phase') in ('stopping', 'patching', 'starting'):
            # A positive observation can reconcile a completed start; no
            # uncertain mutation is repeated to reach that observation.
            if current['phase'] == 'starting' and release_ready(current['revision']):
                current.update(phase='verified', verified=time.time())
                save(current)
            else:
                raise RuntimeError('Uncertain previous deployment requires reconciliation')
        if current.get('phase') == 'verified':
            status('success', 'Minecraft status and running release verified', current['revision'])
            current['phase'] = 'ready'
            save(current)
        # A lost promotion response is recovered from accepted state without
        # repeating a Coolify mutation. Rebuild only the safe client subtree.
        if current.get('phase') == 'ready' and current.get('verified'):
            if not release_ready(current['revision'], accepted=True):
                maintenance(ROOT, current)
                raise RuntimeError('Accepted server is not currently observed ready')
            accepted_source = ROOT / 'sources' / current['revision']
            if not (accepted_source / '.source-ready').is_file():
                # A private historical commit cannot be fetched from public GitHub.
                # Preserve the verified source cache before switching the controller.
                raise RuntimeError('Accepted source cache is missing; explicit recovery required')
            build(accepted_source, ROOT, current['revision'])
            promote(ROOT, current['revision'], current)
        sha = github_source.head()
        if current.get('revision') == sha and current.get('phase') == 'ready':
            if current.pop('pending_revision', None):
                current.pop('pending_reason', None)
                save(current)
            return
        if current.get('blocked_revision') == sha:
            status('failure', 'Candidate blocked after checkpoint or side-data changed; accepted server retained')
            return
        if current.get('phase') != 'ready' or not current.get('verified'):
            raise RuntimeError('Existing verified live server state is required')
        status('pending', 'Verifying pinned server content')
        source = ROOT / 'sources' / sha
        if not (source / '.source-ready').is_file():
            raw = github_source.archive(sha)
            cache_source(raw, source, github_source.identity(sha))
        provenance = json.loads((source / '.source-origin.json').read_text())
        if any(provenance.get(k) != v for k, v in github_source.identity(sha).items()):
            raise RuntimeError('Candidate source provenance does not match GitHub')
        try:
            old = current['revision']
            no_removal(ROOT, sha, old)
            current = queue(current, sha, 'waiting for an empty server')
            save(current)
            try:
                count = online()
            except (OSError, ValueError, RuntimeError):
                current['pending_reason'] = 'reliable player count unavailable'
                save(current)
                status('pending', 'Queued: player status is unavailable; live server unchanged')
                return
            if count:
                status('pending', 'Queued: players are online; live server unchanged')
                return
            # Do not copy mutable runtime state or hash/package a candidate
            # while the family is playing. Refresh it from the eventual idle save.
            stage(source, ROOT, sha, previous=old)
            build(source, ROOT, sha)
            expected = binding(ROOT, sha, old)
            if not inherited_current(ROOT, sha, old):
                # Do not replace input files while a trusted validator is still
                # using this exact prepared candidate. Refresh on its next tick.
                try:
                    active_receipt = read_receipt(TRUST)
                except FileNotFoundError:
                    active_receipt = {}
                if receipt_for(active_receipt, expected) == 'running':
                    status('pending', 'Queued: finishing isolated check before refreshing runtime side-data')
                    return
                stage(source, ROOT, sha, previous=old, refresh_previous=True)
                expected = binding(ROOT, sha, old)
            try:
                receipt = read_receipt(TRUST)
            except FileNotFoundError:
                receipt = {}
            validation = receipt_for(receipt, expected)
            if validation == 'passed' and not world_still_current(ROOT, receipt):
                validation = 'missing'
            if validation in ('failed', 'inspect'):
                current['pending_reason'] = ('isolated candidate rejected; candidate requires inspection' if validation == 'failed'
                                             else 'isolated validation requires inspection; no automatic retry')
                save(current)
                status('failure', 'Isolated validation requires inspection; live server unchanged')
                return
            if validation == 'deferred' and receipt.get('retryable') is True and time.time() < receipt['retry_after']:
                current['pending_reason'] = 'waiting for bounded validation infrastructure retry'
                save(current)
                status('pending', 'Queued: validation infrastructure retry is waiting for backoff')
                return
            if validation != 'passed':
                if validation != 'running':
                    request_validation(STATE, expected)
                current['pending_reason'] = 'waiting for isolated current-world validation'
                save(current)
                status('pending', 'Queued: isolated current-world verification requested')
                return
            # Never trust a receipt for a tree modified since isolated validation.
            if (binding(ROOT, sha, old) != expected or online() != 0 or
                    not inherited_current(ROOT, sha, old) or not world_still_current(ROOT, receipt)):
                status('pending', 'Queued: live server or candidate changed before cutover')
                return
            accepted = dict(current)
            maintenance(ROOT, accepted)
            current = {'revision': sha, 'previous': old, 'phase': 'stopping',
                       'started': time.time(), 'validation': expected, 'source': provenance}
            save(current)
            if not guarded_stop(ROOT / 'releases' / old):
                current = queue(accepted, sha, 'a player joined before the atomic stop guard')
                save(current)
                promote(ROOT, old, current)
                status('pending', 'Queued: late player joined; previous accepted release retained')
                return
            # All saved dimensions and a closed game port were observed. The
            # wrapper holds Java stopped while this final checkpoint is taken.
            current['checkpoint'] = snapshot(ROOT, old, live=False)
            current['checkpoint_equivalence'] = stopped_world_equivalence(ROOT, receipt)
            save(current)
            if not inherited_current(ROOT, sha, old) or not current['checkpoint_equivalence']['matched']:
                try:stage(source, ROOT, sha, previous=old, refresh_previous=True)
                except Exception:
                    recover_previous(current,accepted,cf,target['service'],status,
                                     'Final stopped candidate preparation failed')
                    return
                current.update(phase='validating-stopped',accepted=accepted,
                               final_validation_deadline=time.time()+1800)
                current['validation']=stopped_binding(ROOT,sha,old,current['checkpoint'])
                save(current)
                request_validation(STATE,current['validation'])
                status('pending','Maintenance: verifying the final stopped checkpoint')
                return
            activate(current, cf, target['service'], status)
            return
        except Exception as error:
            if current.get('phase') != 'verified':
                try:
                    status('failure', 'Server verification failed; inspect private deployment evidence')
                except Exception:
                    pass
            # Preserve the phase and previous release for explicit reconciliation.
            print('Deployment incomplete: ' + type(error).__name__)
            raise


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # HTTP errors and command stderr may contain private infrastructure data.
        print('Deployment requires inspection: ' + type(error).__name__)
        raise SystemExit(1)
