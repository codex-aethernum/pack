import json,tempfile,unittest
from pathlib import Path
import stage
import release_gate
import test_delivery as existing

class AuthorizationTransitionTests(unittest.TestCase):
    def test_prepared_release_detects_and_refreshes_new_whitelist(self):
        with tempfile.TemporaryDirectory() as t:
            source,root=existing.RecoveryTests().stage_fixture(Path(t),2)
            release=json.loads((source/'release.json').read_text());release.pop('whitelist')
            (source/'release.json').write_text(json.dumps(release))
            previous='a'*40;candidate='b'*40
            old=root/'releases'/previous;old.mkdir(parents=True)
            first=b'[{"name":"FirstPlayer","uuid":"11111111-2222-3333-8444-555555555555"}]\n'
            latest=b'[{"name":"OtherPlayer","uuid":"66666666-7777-3888-8999-000000000000"}]\n'
            (old/'whitelist.json').write_bytes(first)
            new=stage.stage(source,root,candidate,previous=previous)
            self.assertTrue(release_gate.inherited_current(root,candidate,previous))
            (old/'whitelist.json').write_bytes(latest)
            self.assertFalse(release_gate.inherited_current(root,candidate,previous))
            stage.stage(source,root,candidate,previous=previous,refresh_previous=True)
            self.assertTrue(release_gate.inherited_current(root,candidate,previous))
            self.assertEqual((new/'whitelist.json').read_bytes(),latest)
            self.assertEqual((old/'whitelist.json').read_bytes(),latest)
