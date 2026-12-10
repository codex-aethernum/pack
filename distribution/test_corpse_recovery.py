"""Build boundary tests; native Minecraft behavior is verified separately."""
import tempfile
import unittest
from pathlib import Path
from corpse_recovery import build


class BuildTest(unittest.TestCase):
    def test_build_reproducible(self):
        with tempfile.TemporaryDirectory() as work:
            a = build(Path(work) / 'one')
            b = build(Path(work) / 'two')
            def contents(root):
                return {p.relative_to(root).as_posix():p.read_bytes()
                        for p in root.rglob('*') if p.is_file()}
            self.assertEqual(contents(a), contents(b))

    def test_existing_destination_is_untouched(self):
        with tempfile.TemporaryDirectory() as work:
            destination = Path(work) / 'existing'
            destination.mkdir()
            marker = destination / 'world-data'
            marker.write_bytes(b'preserve')
            with self.assertRaises(FileExistsError):
                build(destination)
            self.assertEqual([p.name for p in destination.iterdir()], ['world-data'])
            self.assertEqual(marker.read_bytes(), b'preserve')


if __name__ == '__main__':
    unittest.main()
