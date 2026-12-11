"""State transitions and fail-closed boundaries; no live service or Docker."""
import json
import hashlib
import errno
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
import time

import deploy
import release_gate as gate
import validation_worker as worker
import client_release

OLD = 'a' * 40
NEW = 'b' * 40


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        # The caller sets TMPDIR to its verified disk-backed test directory.
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        for sha in (OLD, NEW):
            source = self.root / 'sources' / sha
            (source / 'distribution').mkdir(parents=True)
            (source / '.source-ready').write_text(sha + '\n')
            (source / '.source-origin.json').write_text(json.dumps(deploy.github_source.identity(sha)))
            self.lock(sha, ['existing'])
            release = self.root / 'releases' / sha
            (release / 'mods').mkdir(parents=True)
            (release / 'mods/content.jar').write_bytes(b'content')
            (release / 'logs').mkdir()
            (release / 'logs/latest.log').write_text('ready\n')
            (release / 'release-ready.json').write_text(json.dumps({'revision': sha, 'server_mods': 1}))
        marker = self.root / 'releases' / NEW / 'release-ready.json'
        marker.write_text(json.dumps({'revision': NEW, 'server_mods': 1, 'previous': OLD,
            'inherited_fingerprint': gate.retained_fingerprint(self.root / 'releases' / OLD)}))
        self.expected = gate.binding(self.root, NEW, OLD)

    def lock(self, sha, names):
        (self.root / 'sources' / sha / 'distribution/playable-mods.lock.json').write_text(
            json.dumps({'mods': [{'slug': n, 'server': True, 'filename': 'content.jar' if n == 'existing' else n+'.jar',
                                 'size': 7, 'sha256': hashlib.sha256(b'content').hexdigest()}
                                for n in names], 'server_count': len(names)}))

    def accepted(self):
        return {'phase': 'ready', 'revision': OLD, 'verified': 123}

    def test_accepted_release_survives_daily_log_rotation_with_native_confirmation(self):
        with patch.object(deploy, 'ROOT', self.root), patch.object(deploy, 'online', return_value=1), \
             patch.object(deploy, 'Console') as console:
            console.return_value.command.return_value = 'There are 1 of a max of 8 players online: Son'
            self.assertTrue(deploy.release_ready(OLD, accepted=True))
            console.assert_called_once_with(self.root/'releases'/OLD)
            console.return_value.command.assert_called_once_with('list', 'players online:')
            self.assertFalse(deploy.release_ready(OLD))

    def test_accepted_release_needs_its_own_console_and_native_status(self):
        with patch.object(deploy, 'ROOT', self.root), patch.object(deploy, 'online', return_value=0), \
             patch.object(deploy, 'Console') as console:
            console.return_value.command.side_effect = RuntimeError('No reader')
            self.assertFalse(deploy.release_ready(OLD, accepted=True))
            console.return_value.command.side_effect = None
            with patch.object(deploy, 'online', side_effect=OSError('Offline')):
                self.assertFalse(deploy.release_ready(OLD, accepted=True))

    def passed(self):
        return {**self.expected, 'status': 'passed', 'checked_at': time.time(),
                'live_marker': gate.live_marker(self.root, OLD),
                'verification': {'revision': NEW, 'checkpoint_revision': OLD,
                    'booted': True, 'minecraft_status': True, 'clean_stop': True,
                    'isolated_network': 'none', 'published_ports': [], 'live_world_mounted': False,
                    'preservation_format': 7, 'checkpoint_preservation_sha256': 'c' * 64}}

    def test_old_preservation_algorithm_never_authorizes_a_cutover(self):
        receipt=self.passed()
        for value in (None,1,3,4,5,6):
            receipt['verification']['preservation_format']=value
            self.assertEqual(gate.receipt_for(receipt,self.expected),'invalid')

    def test_queue_preserves_accepted_revision_and_phase(self):
        current = self.accepted()
        queued = gate.queue(current, NEW, 'players online')
        self.assertEqual(queued['revision'], OLD)
        self.assertEqual(queued['phase'], 'ready')
        self.assertEqual(queued['pending_revision'], NEW)
        self.assertNotIn('pending_revision', current)

    def test_missing_old_lock_is_not_removal_authorization(self):
        (self.root / 'sources' / OLD / 'distribution/playable-mods.lock.json').unlink()
        with self.assertRaises(FileNotFoundError): gate.no_removal(self.root, NEW, OLD)

    def test_removal_fails_and_addition_passes(self):
        self.lock(NEW, ['different'])
        with self.assertRaises(RuntimeError): gate.no_removal(self.root, NEW, OLD)
        self.lock(NEW, ['existing', 'new'])
        gate.no_removal(self.root, NEW, OLD)

    def test_actual_content_and_scripts_are_bound_but_logs_are_not(self):
        tree = self.root / 'releases' / NEW
        before = gate.fingerprint(self.root, NEW)
        (tree / 'logs/latest.log').write_text('changed live logs')
        self.assertEqual(before, gate.fingerprint(self.root, NEW))
        (tree / 'start-server.sh').write_text('new start script')
        self.assertNotEqual(before, gate.fingerprint(self.root, NEW))

    def test_unexpected_symlink_fails_without_reading_target(self):
        (self.root / 'releases' / NEW / 'evil').symlink_to('/etc/shadow')
        with self.assertRaises(RuntimeError): gate.fingerprint(self.root, NEW)

    def test_removed_actual_jar_cannot_hide_behind_unchanged_source_lock(self):
        (self.root / 'releases' / NEW / 'mods/content.jar').unlink()
        with self.assertRaises(RuntimeError): gate.fingerprint(self.root, NEW)

    def test_inherited_side_data_change_invalidates_prepared_candidate(self):
        self.assertTrue(gate.inherited_current(self.root, NEW, OLD))
        folder = self.root / 'releases' / OLD / 'blueprints'
        folder.mkdir()
        (folder / 'new-user-blueprint.nbt').write_bytes(b'new personal data')
        self.assertFalse(gate.inherited_current(self.root, NEW, OLD))

    def test_real_pointer_maintenance_then_verified_promotion(self):
        published = self.root / 'client-published'
        release = published / 'releases' / OLD
        (release / 'managed/mods').mkdir(parents=True)
        (release / 'managed/mods/content.jar').write_bytes(b'content')
        digest = hashlib.sha256(b'content').hexdigest()
        rows = [('mods/content.jar', 7, digest, 'managed')]
        index, pack = client_release.metadata(rows, OLD)
        (release / 'index.toml').write_bytes(index)
        (release / 'pack.toml').write_bytes(pack)
        (release / 'files.tsv').write_bytes(client_release.tsv(rows))
        gate.maintenance(self.root, self.accepted())
        self.assertIn('status=maintenance\n', (published / 'current.properties').read_text())
        with self.assertRaises(RuntimeError):
            client_release.promote(self.root, OLD, {**self.accepted(), 'phase': 'starting'})
        self.assertIn('status=maintenance\n', (published / 'current.properties').read_text())
        client_release.promote(self.root, OLD, self.accepted())
        pointer = (published / 'current.properties').read_text()
        self.assertIn('release='+OLD+'\n', pointer)
        self.assertIn('pack.sha256=', pointer)
        self.assertNotIn('maintenance', pointer)

    def test_latest_request_is_consumed_and_next_request_remains_processable(self):
        trust = self.root / 'trusted'
        trust.mkdir()
        with patch.object(worker, 'STATE', self.state), patch.object(worker, 'TRUST', trust):
            gate.request_validation(self.state, self.expected)
            self.assertEqual(worker.take_request(), self.expected)
            self.assertIsNone(worker.take_request())
            next_request = {**self.expected, 'fingerprint': 'c' * 64}
            gate.request_validation(self.state, next_request)
            self.assertEqual(worker.take_request(), next_request)
            self.assertFalse((self.state / 'validation-request.json').exists())

    def test_request_symlink_is_consumed_without_following_it(self):
        trust = self.root / 'trusted'
        trust.mkdir()
        target = self.root / 'private-data'
        target.write_text('must stay unchanged')
        (self.state / 'validation-request.json').symlink_to(target)
        with patch.object(worker, 'STATE', self.state), patch.object(worker, 'TRUST', trust):
            with self.assertRaises(RuntimeError): worker.take_request()
        self.assertEqual(target.read_text(), 'must stay unchanged')
        self.assertFalse((self.state / 'validation-request.json').exists())

    def test_request_claim_stays_inside_state_bind_mount(self):
        trust = self.root / 'trusted'
        trust.mkdir()
        replace = Path.replace
        def bind_mount_replace(source, destination):
            if source.parent != Path(destination).parent:
                raise OSError(errno.EXDEV, 'Separate systemd bind mounts')
            return replace(source, destination)
        with patch.object(worker, 'STATE', self.state), patch.object(worker, 'TRUST', trust), \
                patch.object(Path, 'replace', bind_mount_replace):
            gate.request_validation(self.state, self.expected)
            self.assertEqual(worker.take_request(), self.expected)
        self.assertFalse((self.state / 'validation-request.json').exists())

    def test_new_request_arriving_during_claim_read_is_not_deleted(self):
        next_request = {**self.expected, 'fingerprint': 'd' * 64}
        read_request = worker.read_request
        def publish_next(claim):
            gate.request_validation(self.state, next_request)
            return read_request(claim)
        with patch.object(worker, 'STATE', self.state):
            gate.request_validation(self.state, self.expected)
            with patch.object(worker, 'read_request', publish_next):
                self.assertEqual(worker.take_request(), self.expected)
            self.assertEqual(worker.take_request(), next_request)

    def test_oversized_request_is_consumed_without_parsing(self):
        path = self.state / 'validation-request.json'
        path.write_text(' ' * 4097)
        with patch.object(worker, 'STATE', self.state):
            with self.assertRaises(RuntimeError): worker.take_request()
        self.assertFalse(path.exists())

    def test_native_status_count_is_read_and_missing_or_boolean_counts_fail(self):
        class Connection:
            def __init__(self, value):
                text = json.dumps(value).encode()
                packet = b'\x00' + gate._varint(len(text)) + text
                self.data = gate._varint(len(packet)) + packet
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def settimeout(self, value): pass
            def sendall(self, value): pass
            def recv(self, count):
                result, self.data = self.data[:count], self.data[count:]
                return result
        for value, expected in (({'players': {'online': 2}, 'version': {'protocol': 767}}, 2),
                                ({'players': {'online': True}, 'version': {'protocol': 767}}, None),
                                ({'players': {}, 'version': {'protocol': 767}}, None),
                                ({'players': {'online': 0}, 'version': {'protocol': 766}}, None)):
            with patch.object(gate.socket, 'create_connection', return_value=Connection(value)):
                if expected is None:
                    with self.assertRaises(RuntimeError): gate.online()
                else:
                    self.assertEqual(gate.online(), expected)

    def test_receipt_must_match_previous_revision_fingerprint_and_boot_evidence(self):
        receipt = self.passed()
        self.assertEqual(gate.receipt_for(receipt, self.expected), 'passed')
        for key in ('previous', 'fingerprint', 'revision'):
            wrong = {**receipt, key: 'wrong'}
            self.assertEqual(gate.receipt_for(wrong, self.expected), 'missing')
        receipt['verification']['clean_stop'] = False
        self.assertEqual(gate.receipt_for(receipt, self.expected), 'invalid')

    def test_join_rotation_expiry_require_new_world_copy(self):
        receipt = self.passed()
        self.assertTrue(gate.world_still_current(self.root, receipt))
        log = self.root / 'releases' / OLD / 'logs/latest.log'
        with log.open('a') as stream: stream.write('Player joined the game\n')
        self.assertFalse(gate.world_still_current(self.root, receipt))
        receipt = self.passed()
        log.rename(log.with_name('old.log')); log.write_text('other')
        self.assertFalse(gate.world_still_current(self.root, receipt))
        receipt = self.passed(); receipt['checked_at'] -= 121
        self.assertFalse(gate.world_still_current(self.root, receipt))

    def test_late_join_clears_stop_flag_and_sends_only_conditional_command(self):
        tree = self.root / 'releases' / OLD
        (tree / '.stop-requested').touch()
        probe = Mock(side_effect=[0, 1])
        with patch.object(gate.os, 'open', return_value=99), patch.object(gate.os, 'close'), \
             patch.object(gate.os, 'fstat', return_value=SimpleNamespace(st_mode=stat.S_IFIFO)), \
             patch.object(gate.os, 'write') as write:
            self.assertFalse(gate.guarded_stop(tree, probe=probe))
        write.assert_called_once_with(99, b'execute unless entity @a run stop\n')
        self.assertFalse((tree / '.stop-requested').exists())

    def test_conditional_clean_stop_needs_saved_dimensions_and_closed_status(self):
        tree = self.root / 'releases' / OLD
        (tree / '.stop-requested').touch()
        def append(*args):
            with (tree / 'logs/latest.log').open('a') as stream:
                stream.write('ThreadedAnvilChunkStorage: All dimensions are saved\n')
        with patch.object(gate.os, 'open', return_value=99), patch.object(gate.os, 'close'), \
             patch.object(gate.os, 'fstat', return_value=SimpleNamespace(st_mode=stat.S_IFIFO)), \
             patch.object(gate.os, 'write', side_effect=append):
            self.assertTrue(gate.guarded_stop(tree, probe=Mock(side_effect=[0, ConnectionRefusedError()])))
        self.assertTrue((tree / '.stop-requested').exists())

    def drive(self, *, count=0, receipt=None, stop=False, current=None, inherited=None,
              readiness=None, equivalent=True):
        (self.state / 'state.json').write_text(json.dumps(current or self.accepted()))
        (self.state / 'target.json').write_text(json.dumps({'service': 'aethernum00000000', 'repository': 'codex-aethernum/pack'}))
        credentials = self.root / 'credentials'; credentials.mkdir()
        (credentials / 'aethernum-deploy').write_text(json.dumps({'forgejo': 'dummy', 'coolify': 'dummy'}))
        mutations = []
        self.mutations = mutations
        self.events = []
        readiness_values = iter(readiness) if readiness is not None and not callable(readiness) else None
        def ready(revision, **kwargs):
            value = (readiness(revision) if callable(readiness) else
                     next(readiness_values) if readiness_values is not None else True)
            self.events.append(('ready', revision, value))
            return value
        def promoted(root, revision, accepted):
            self.events.append(('promote', revision))
        def api(host, token, path, data=None, method='GET'):
            if '/branches/main' in path: return json.dumps({'commit': {'id': NEW}}).encode()
            if '/statuses/' in path: return b'{}'
            if method != 'GET': mutations.append((path, method))
            return b'{}'
        patches = [patch.object(deploy, 'ROOT', self.root), patch.object(deploy, 'STATE', self.state),
            patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': str(credentials)}),
            patch.object(deploy, 'api', side_effect=api), patch.object(deploy, 'require_world'),
            patch.object(deploy, 'release_ready', side_effect=ready), patch.object(deploy, 'stage', return_value=self.root/'releases'/NEW),
            patch.object(deploy, 'build'), patch.object(deploy, 'promote', side_effect=promoted),
            patch.object(deploy, 'online', side_effect=count if isinstance(count, list) else None, return_value=count if not isinstance(count,list) else 0),
            patch.object(deploy, 'read_receipt', return_value=receipt or {}),
            patch.object(deploy, 'guarded_stop', return_value=stop), patch.object(deploy, 'maintenance'),
            patch.object(deploy, 'wait_service_stopped'), patch.object(deploy, 'snapshot', return_value={'verified': True,'sha256':'e'*64}),
            patch.object(deploy, 'stopped_world_equivalence', return_value={'matched': equivalent, 'observed': 'd' * 64}),
            patch.object(deploy.time, 'sleep'), patch.object(deploy.github_source, 'head', return_value=NEW)]
        if inherited is not None:
            patches.append(patch.object(deploy, 'inherited_current', side_effect=inherited))
        active = [p.start() for p in patches]
        self.staging = active[6]
        self.building = active[7]
        self.promotions = active[8]
        try:
            deploy.main()
            return json.loads((self.state / 'state.json').read_text()), mutations, active[8].call_args_list
        finally:
            for p in reversed(patches): p.stop()

    def test_online_candidate_queues_without_any_coolify_mutation(self):
        current, mutations, _ = self.drive(count=1)
        self.staging.assert_not_called()
        self.building.assert_called_once_with(self.root/'sources'/OLD,self.root,OLD)
        self.assertEqual(current['revision'], OLD)
        self.assertEqual(current['pending_revision'], NEW)
        self.assertEqual(mutations, [])
        self.assertFalse((self.state / 'validation-request.json').exists())

    def test_idle_without_receipt_requests_validation_without_stopping(self):
        current, mutations, _ = self.drive()
        self.assertEqual(current['phase'], 'ready')
        self.assertEqual(mutations, [])
        self.assertEqual(json.loads((self.state / 'validation-request.json').read_text()), self.expected)

    def test_unknown_player_count_is_queued_without_validation_or_mutation(self):
        current, mutations, _ = self.drive(count=[RuntimeError('unknown count')])
        self.assertEqual(current['revision'], OLD)
        self.assertIn('unavailable', current['pending_reason'])
        self.assertEqual(mutations, [])
        self.assertFalse((self.state / 'validation-request.json').exists())

    def test_unchanged_failed_candidate_is_not_revalidated(self):
        current, mutations, _ = self.drive(receipt={**self.expected, 'status': 'failed'})
        self.assertEqual(current['revision'], OLD)
        self.assertEqual(mutations, [])
        self.assertFalse((self.state / 'validation-request.json').exists())

    def test_guard_defer_restores_previous_accepted_state(self):
        current, mutations, promotions = self.drive(receipt=self.passed(), stop=False)
        self.assertEqual(current['revision'], OLD)
        self.assertEqual(current['phase'], 'ready')
        self.assertEqual(mutations, [])
        self.assertEqual(promotions[-1].args[1], OLD)

    def test_success_only_promotes_after_server_is_ready(self):
        current, mutations, promotions = self.drive(receipt=self.passed(), stop=True,
                                                   readiness=[True, False, False, True])
        self.assertEqual(current['revision'], NEW)
        self.assertEqual(current['phase'], 'ready')
        self.assertEqual([method for _, method in mutations], ['POST', 'PATCH', 'POST'])
        self.assertEqual(promotions[-1].args[1], NEW)
        self.assertEqual(promotions[-1].args[2]['phase'], 'ready')
        candidate_events = [e for e in self.events if e[1] == NEW]
        self.assertEqual(candidate_events, [('ready', NEW, False), ('ready', NEW, False),
                                            ('ready', NEW, True), ('promote', NEW)])

    def test_completed_uncertain_start_reconciles_and_promotes_without_repeating_mutations(self):
        current, mutations, promotions = self.drive(current={'phase': 'starting', 'revision': NEW, 'previous': OLD})
        self.assertEqual(current['revision'], NEW)
        self.assertEqual(current['phase'], 'ready')
        self.assertEqual(mutations, [])
        self.assertEqual(promotions[-1].args[1], NEW)

    def test_uncertain_stop_is_not_repeated_or_patched(self):
        with self.assertRaises(RuntimeError):
            self.drive(current={'phase': 'stopping', 'revision': NEW, 'previous': OLD})
        self.assertEqual(self.mutations, [])
        current = json.loads((self.state / 'state.json').read_text())
        self.assertEqual(current['phase'], 'stopping')

    def test_shutdown_side_data_drift_requests_final_stopped_validation(self):
        current, mutations, promotions = self.drive(receipt=self.passed(), stop=True,
                                                   inherited=[True, True, False])
        self.assertEqual(current['revision'], NEW)
        self.assertEqual(current['phase'], 'validating-stopped')
        self.assertEqual(current['checkpoint'], {'verified': True,'sha256':'e'*64})
        self.assertIn('checkpoint_equivalence', current)
        self.assertEqual(mutations, [])
        self.assertEqual(promotions[-1].args[1], OLD)

    def test_blocked_shutdown_candidate_is_not_retried(self):
        current, mutations, _ = self.drive(current={**self.accepted(), 'blocked_revision': NEW})
        self.assertEqual(current['revision'], OLD)
        self.assertEqual(current['blocked_revision'], NEW)
        self.assertEqual(mutations, [])

    def test_candidate_readiness_timeout_never_promotes_or_repeats_start(self):
        with self.assertRaisesRegex(RuntimeError, 'failed readiness'):
            self.drive(receipt=self.passed(), stop=True, readiness=lambda rev: rev == OLD)
        current = json.loads((self.state / 'state.json').read_text())
        self.assertEqual(current['phase'], 'starting')
        self.assertNotIn('verified', current)
        self.assertEqual([method for _, method in self.mutations], ['POST', 'PATCH', 'POST'])
        self.assertEqual([call.args[1] for call in self.promotions.call_args_list], [OLD])
        self.assertEqual(len([e for e in self.events if e == ('ready', NEW, False)]), 180)

    def test_shutdown_preserved_world_change_requests_exact_final_checkpoint_check(self):
        current, mutations, promotions = self.drive(receipt=self.passed(), stop=True, equivalent=False)
        self.assertEqual(current['revision'], NEW)
        self.assertEqual(current['phase'], 'validating-stopped')
        self.assertEqual(mutations, [])
        self.assertEqual([call.args[1] for call in promotions], [OLD])
        request=json.loads((self.state/'validation-request.json').read_text())
        self.assertEqual(request['mode'],'stopped')
        self.assertEqual(request['checkpoint_sha256'],'e'*64)
        self.assertFalse(any(e == ('ready', NEW, True) for e in self.events))

    def test_actual_stopped_world_digest_is_required_and_records_unknown_evidence(self):
        receipt = self.passed()
        with patch.object(deploy, 'world_fingerprint', return_value={'preserved': 'world'}) as fingerprint, \
             patch.object(deploy, 'preservation_digest', return_value='c' * 64):
            result = deploy.stopped_world_equivalence(self.root, receipt)
        self.assertTrue(result['matched'])
        fingerprint.assert_called_once_with(self.root / 'world/world')
        with patch.object(deploy, 'world_fingerprint', return_value={}), \
             patch.object(deploy, 'preservation_digest', return_value='d' * 64):
            self.assertFalse(deploy.stopped_world_equivalence(self.root, receipt)['matched'])
        with patch.object(deploy, 'world_fingerprint', side_effect=OSError('private details')):
            result = deploy.stopped_world_equivalence(self.root, receipt)
        self.assertFalse(result['matched'])
        self.assertEqual(result['error'], 'OSError')
        self.assertNotIn('private details', json.dumps(result))
        receipt['verification'].pop('checkpoint_preservation_sha256')
        with patch.object(deploy, 'world_fingerprint') as fingerprint:
            self.assertFalse(deploy.stopped_world_equivalence(self.root, receipt)['matched'])
        fingerprint.assert_not_called()
        self.assertEqual(gate.receipt_for(receipt, self.expected), 'invalid')

    def final_state(self):
        request={**self.expected,'mode':'stopped','checkpoint_sha256':'e'*64}
        return {'phase':'validating-stopped','revision':NEW,'previous':OLD,
                'accepted':self.accepted(),'validation':request,
                'checkpoint':{'verified':True,'sha256':'e'*64},
                'checkpoint_equivalence':{'matched':False},
                'final_validation_deadline':time.time()+1800}

    def final_proof(self):
        proof={**self.passed(),**self.final_state()['validation']}
        proof['verification']['checkpoint_sha256']='e'*64
        return proof

    def test_final_wait_does_not_repeat_stop_or_accept_preliminary_proof(self):
        with patch.object(deploy,'require_stopped'):
            current,mutations,_=self.drive(current=self.final_state(),receipt=self.passed())
        self.assertEqual(current['phase'],'validating-stopped')
        self.assertEqual(mutations,[])
        self.assertEqual(self.events,[])
        self.assertEqual(json.loads((self.state/'validation-request.json').read_text()),current['validation'])

    def test_final_verified_exact_world_promotes_only_after_new_server_ready(self):
        with patch.object(deploy,'require_stopped'):
            current,mutations,_=self.drive(current=self.final_state(),receipt=self.final_proof())
        self.assertEqual(current['revision'],NEW);self.assertEqual(current['phase'],'ready')
        self.assertEqual([method for _,method in mutations],['POST','PATCH','POST'])
        self.assertEqual(self.events[-1],('promote',NEW))
        self.assertIn(('ready',NEW,True),self.events)

    def test_final_failure_timeout_wrong_archive_or_world_drift_restarts_same_files(self):
        cases=('failed','timeout','late-pass','wrong-archive','world-drift')
        # Each case owns a fresh fixture because drive creates its credentials.
        for case in cases:
            if case!=cases[0]:self.setUp()  # Each temporary fixture registers its own cleanup.
            current=self.final_state();proof=self.final_proof()
            if case=='failed':proof['status']='failed'
            elif case=='timeout':current['final_validation_deadline']=0;proof={}
            elif case=='late-pass':current['final_validation_deadline']=0
            elif case=='wrong-archive':proof['verification']['checkpoint_sha256']='f'*64
            with self.subTest(case=case),patch.object(deploy,'require_stopped'):
                result,mutations,_=self.drive(current=current,receipt=proof,equivalent=case!='world-drift')
            self.assertEqual(result['revision'],OLD);self.assertEqual(result['blocked_revision'],NEW)
            self.assertEqual([method for _,method in mutations],['POST','POST'])
            self.assertEqual(self.events[-1],('promote',OLD))

    def test_uncertain_stopped_observation_becomes_inspection_without_blind_restart(self):
        for expired in (False,True):
            if expired:self.setUp()
            current=self.final_state()
            if expired:current['final_validation_deadline']=0
            with patch.object(deploy,'require_stopped',side_effect=TimeoutError('private')):
                result,mutations,_=self.drive(current=current,receipt=self.final_proof())
            self.assertEqual(result['phase'],'inspect-stopped' if expired else 'validating-stopped')
            self.assertEqual(mutations,[])
            self.assertNotIn('private',json.dumps(result))

    def test_missing_stopped_candidate_restarts_known_previous_files(self):
        with patch.object(deploy,'require_stopped'),patch.object(deploy,'stopped_binding',side_effect=FileNotFoundError()):
            result,mutations,_=self.drive(current=self.final_state(),receipt=self.final_proof())
        self.assertEqual(result['revision'],OLD);self.assertEqual(result['blocked_revision'],NEW)
        self.assertEqual([method for _,method in mutations],['POST','POST'])

    def test_deadline_crossed_during_final_hashing_never_switches_candidate(self):
        current=self.final_state();current['final_validation_deadline']=1100;proof=self.final_proof()
        with patch.object(deploy,'require_stopped'),patch.object(deploy.time,'time',side_effect=[1000,1200,1200]):
            result,mutations,_=self.drive(current=current,receipt=proof)
        self.assertEqual(result['revision'],OLD);self.assertEqual(result['blocked_revision'],NEW)
        self.assertEqual([method for _,method in mutations],['POST','POST'])

    def test_stopped_request_is_bounded_and_checkpoint_bound(self):
        path=self.state/'request.json';path.write_text(json.dumps(self.final_state()['validation']))
        self.assertEqual(worker.read_request(path),self.final_state()['validation'])
        for fields in ({'mode':'live'},{'checkpoint_sha256':'../wrong'},{'extra':True}):
            value={**self.final_state()['validation'],**fields};path.write_text(json.dumps(value))
            with self.subTest(fields=fields),self.assertRaises(RuntimeError):worker.read_request(path)

    def test_completed_final_proof_does_not_repeat_native_validation(self):
        request=self.final_state()['validation']
        with patch.object(worker,'process') as process:
            worker.handle_request(request,self.final_proof())
        process.assert_not_called()

    def test_native_stopped_probe_requires_hold_clean_save_and_connection_refusal(self):
        release=self.root/'releases'/OLD;flag=release/'.stop-requested';flag.touch()
        log=release/'logs/latest.log';log.write_text('AETHERNUM_RELEASE_READY='+OLD+'\nThreadedAnvilChunkStorage: All dimensions are saved\n')
        with patch.object(gate,'online',side_effect=ConnectionRefusedError()):gate.require_stopped(self.root,OLD)
        log.write_text('Daily log rotated\nThreadedAnvilChunkStorage: All dimensions are saved\n')
        with patch.object(gate,'online',side_effect=ConnectionRefusedError()):gate.require_stopped(self.root,OLD)
        for error in (TimeoutError(),ValueError(),None):
            with self.subTest(error=type(error).__name__),patch.object(gate,'online',side_effect=error,return_value=0):
                with self.assertRaises((RuntimeError,TimeoutError,ValueError)):gate.require_stopped(self.root,OLD)
        log.write_text('ThreadedAnvilChunkStorage: All dimensions are saved\nAETHERNUM_RELEASE_READY='+OLD)
        with patch.object(gate,'online',side_effect=ConnectionRefusedError()),self.assertRaises(RuntimeError):gate.require_stopped(self.root,OLD)

    def test_worker_final_checkpoint_uses_current_archive_and_rejects_changed_bytes(self):
        archive=self.root/'backups'/'final.tar.gz';archive.parent.mkdir();archive.write_bytes(b'final saved bytes')
        current=self.final_state();current['checkpoint'].update(archive='/srv/aethernum/backups/final.tar.gz',
            sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),consistency='stopped-instance')
        current['validation']['checkpoint_sha256']=current['checkpoint']['sha256']
        (self.state/'state.json').write_text(json.dumps(current));writes=[]
        verification={**self.passed()['verification'],'checkpoint_sha256':current['checkpoint']['sha256']}
        with patch.object(worker,'ROOT',self.root),patch.object(worker,'STATE',self.state), \
             patch.object(worker,'require_world'),patch.object(worker,'require_stopped'), \
             patch.object(worker,'validate',return_value=verification) as validate, \
             patch.object(worker,'write_receipt',side_effect=writes.append):
            worker.process(current['validation'])
            validate.assert_called_once_with(self.root,NEW,str(archive))
            self.assertEqual(writes[-1]['status'],'passed')
            self.assertEqual(writes[-1]['checkpoint']['archive'],str(archive))
            self.assertEqual(gate.receipt_for(writes[-1],current['validation']),'passed')
            def damage(*args):archive.write_bytes(b'changed');return verification
            validate.side_effect=damage;writes.clear()
            with self.assertRaises(RuntimeError):worker.process(current['validation'])
            self.assertFalse(any(x.get('status')=='passed' for x in writes))

    def test_join_between_marker_and_empty_probe_invalidates_worker_result(self):
        (self.state / 'state.json').write_text(json.dumps({**self.accepted(), 'pending_revision': NEW}))
        log = self.root / 'releases' / OLD / 'logs/latest.log'
        observations = []
        def marker(root, revision):
            observations.append('marker')
            return gate.live_marker(root, revision)
        def count():
            observations.append('online')
            if observations.count('online') == 1:
                with log.open('a') as stream:
                    stream.write('Racing player joined the game\nRacing player left the game\n')
            return 0
        with patch.object(worker, 'ROOT', self.root), patch.object(worker, 'STATE', self.state), \
             patch.object(worker, 'require_world'), patch.object(worker, 'live_marker', side_effect=marker), \
             patch.object(worker, 'online', side_effect=count), \
             patch.object(worker, 'snapshot', return_value={'archive': 'isolated-checkpoint'}), \
             patch.object(worker, 'validate', return_value=self.passed()['verification']), \
             patch.object(worker, 'write_receipt') as write:
            worker.process(self.expected)
        self.assertEqual(observations[:2], ['marker', 'online'])
        receipt = write.call_args.args[0]
        self.assertEqual(receipt['status'], 'deferred')
        self.assertNotIn('retryable', receipt)

    def test_transient_validation_failures_back_off_and_stop_after_three_attempts(self):
        receipts = []
        with patch.object(worker, 'process', side_effect=[OSError('secret'),
                  worker.subprocess.SubprocessError('secret'), OSError('secret')]) as process, \
             patch.object(worker, 'write_receipt', side_effect=receipts.append), \
             patch.object(worker.time, 'time', return_value=1000) as now:
            worker.handle_request(self.expected, {})
            first = receipts[-1]
            self.assertEqual(first['status'], 'deferred')
            self.assertEqual(first['attempts'], 1)
            self.assertEqual(first['retry_after'], 1060)
            self.assertEqual(gate.receipt_for(first, self.expected), 'deferred')
            worker.handle_request(self.expected, first)
            self.assertEqual(process.call_count, 1)
            now.return_value = 1060
            worker.handle_request(self.expected, first)
            second = receipts[-1]
            self.assertEqual(second['retry_after'], 1360)
            self.assertEqual(second['attempts'], 2)
            now.return_value = 1360
            worker.handle_request(self.expected, second)
            self.assertEqual(receipts[-1]['status'], 'inspect')
            self.assertEqual(receipts[-1]['attempts'], 3)
            worker.handle_request(self.expected, receipts[-1])
            self.assertEqual(process.call_count, 3)
        self.assertNotIn('secret', json.dumps(receipts))

    def test_proven_rejection_and_unknown_failure_have_distinct_terminal_receipts(self):
        for error, expected in ((worker.CandidateRejected('unsafe'), 'failed'),
                                (RuntimeError('unknown'), 'inspect')):
            with self.subTest(expected=expected), patch.object(worker, 'process', side_effect=error) as process, \
                 patch.object(worker, 'write_receipt') as write:
                worker.handle_request(self.expected, {})
                receipt = write.call_args.args[0]
                self.assertEqual(receipt['status'], expected)
                worker.handle_request(self.expected, receipt)
                self.assertEqual(process.call_count, 1)

    def test_idle_deferrals_do_not_consume_infrastructure_retry_budget(self):
        with patch.object(worker, 'process') as process:
            worker.handle_request(self.expected, {**self.expected, 'status': 'deferred', 'attempts': 2})
        process.assert_called_once_with(self.expected, attempts=1)

    def test_controller_respects_retry_backoff_without_stopping_or_requesting(self):
        current, mutations, _ = self.drive(receipt={**self.expected, 'status': 'deferred',
            'retryable': True, 'attempts': 1, 'retry_after': time.time() + 300})
        self.assertEqual(current['revision'], OLD)
        self.assertEqual(mutations, [])
        self.assertFalse((self.state / 'validation-request.json').exists())

    def test_controller_requests_due_retry_without_stopping(self):
        _, mutations, _ = self.drive(receipt={**self.expected, 'status': 'deferred',
            'retryable': True, 'attempts': 1, 'retry_after': time.time() - 1})
        self.assertEqual(mutations, [])
        self.assertTrue((self.state / 'validation-request.json').exists())

    def test_malformed_or_exhausted_retry_receipt_cannot_reset_the_boot_budget(self):
        for fields in ({'attempts': 3, 'retry_after': 1000},
                       {'attempts': True, 'retry_after': 1000},
                       {'attempts': 1, 'retry_after': float('nan')}):
            receipt = {**self.expected, 'status': 'deferred', 'retryable': True, **fields}
            self.assertEqual(gate.receipt_for(receipt, self.expected), 'inspect')
            with patch.object(worker, 'process') as process:
                worker.handle_request(self.expected, receipt)
            process.assert_not_called()

    def test_controller_does_not_retry_inspection_receipt(self):
        _, mutations, _ = self.drive(receipt={**self.expected, 'status': 'inspect'})
        self.assertEqual(mutations, [])
        self.assertFalse((self.state / 'validation-request.json').exists())


if __name__ == '__main__': unittest.main()
