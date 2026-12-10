import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import shutil
from world import snapshot, restore, check_archive, require_world, inventory, SnapshotBusy


class WorldTests(unittest.TestCase):
    def fixture(self, p):
        (p/'world/world/playerdata').mkdir(parents=True)
        (p/'world/world/level.dat').write_bytes(b'existing metadata')
        (p/'world/world/playerdata/existing-uuid.dat').write_bytes(b'character inventory')
        (p/'world/world/dimensions/mod/example').mkdir(parents=True)
        (p/'world/world/dimensions/mod/example/data.nbt').write_bytes(b'modded dimension')
        (p/'world/world/ftbteams').mkdir()
        (p/'world/world/ftbteams/team.snbt').write_text('shared progress')
        (p/'world/usercache.json').write_text('[]')
        release=p/'releases'/('a'*40)
        (release/'blueprints/Ilusha').mkdir(parents=True)
        (release/'blueprints/Ilusha/pack.json').write_text('personal blueprint')
        (release/'kubejs/config').mkdir(parents=True)
        (release/'kubejs/config/common.json').write_text('personal configuration')
        (release/'unknown-mod-data').mkdir()
        (release/'unknown-mod-data/progress.json').write_text('retained progress')

    def test_roundtrip_all_dimensions_players_mod_data_and_blueprints(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);self.fixture(p)
            receipt=snapshot(p,'a'*40,live=False)
            target=p/'isolated'
            restore(receipt['archive'],target)
            self.assertEqual(inventory(p/'world'),inventory(target/'world'))
            self.assertEqual((target/'server-state/blueprints/Ilusha/pack.json').read_text(),'personal blueprint')
            self.assertEqual((target/'server-state/kubejs/config/common.json').read_text(),'personal configuration')
            self.assertEqual((target/'server-state/unknown-mod-data/progress.json').read_text(),'retained progress')
            with self.assertRaises(RuntimeError):restore(receipt['archive'],target)

    def test_missing_world_is_not_recreated(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)
            with self.assertRaises(RuntimeError):require_world(p)
            self.assertFalse((p/'world').exists())

    def test_busy_snapshot_never_publishes_archive_and_reports_changed_progress_path(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);self.fixture(p);original=shutil.copytree;changes=0
            def copy(*args,**kwargs):
                nonlocal changes
                result=original(*args,**kwargs)
                if Path(args[0])==p/'world':
                    changes+=1
                    (p/'world/world/ftbteams/team.snbt').write_text('progress during copy '+str(changes))
                return result
            with patch('world.shutil.copytree',side_effect=copy):
                with self.assertRaisesRegex(SnapshotBusy,'ftbteams/team.snbt'):
                    snapshot(p,'a'*40,live=False,attempts=2)
            self.assertEqual(changes,2)
            self.assertEqual(list((p/'backups').glob('*.tar.gz')),[])
            diagnostics=list((p/'backups').glob('.checkpoint-unavailable-*.json'))
            self.assertEqual(len(diagnostics),1)
            self.assertEqual(json.loads(diagnostics[0].read_text())['world_changed'],['world/ftbteams/team.snbt'])

    def test_untrusted_archive_path_and_links_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'bad.tar.gz'
            with tarfile.open(p,'w:gz') as a:
                m=tarfile.TarInfo('checkpoint/../../escaped');m.size=3;a.addfile(m,io.BytesIO(b'bad'))
            with self.assertRaises(RuntimeError):check_archive(p)

    def test_corruption_rejected_before_destination_is_created(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);self.fixture(p);r=snapshot(p,'a'*40,live=False)
            archive=Path(r['archive']);data=bytearray(archive.read_bytes());data[-10]^=255;archive.write_bytes(data)
            with self.assertRaises(Exception):restore(archive,p/'isolated')
            self.assertFalse((p/'isolated').exists())

if __name__=='__main__':unittest.main()
