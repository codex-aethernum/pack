import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import validate_world


class ResourceBoundaryTests(unittest.TestCase):
    def test_low_resources_prevent_restore_and_container_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'backups').mkdir()
            archive = root / 'backups' / 'fixture.tar.gz'
            archive.touch()
            for ram_kib, disk_bytes in ((7 * 1024**2, 10 * 1024**3),
                                       (10 * 1024**2, 2 * 1024**3)):
                with self.subTest(ram_kib=ram_kib, disk_bytes=disk_bytes), \
                     patch.object(validate_world.os, 'geteuid', return_value=0), \
                     patch.object(Path, 'read_text', return_value=f'MemAvailable: {ram_kib} kB\n'), \
                     patch.object(validate_world.shutil, 'disk_usage', return_value=SimpleNamespace(free=disk_bytes)), \
                     patch.object(validate_world, 'restore') as restore, \
                     patch.object(validate_world.subprocess, 'check_output') as docker:
                    with self.assertRaises(OSError):
                        validate_world.validate(root, 'a' * 40, archive)
                    restore.assert_not_called()
                    docker.assert_not_called()
                    self.assertFalse((root / 'validation').exists())


if __name__ == '__main__':
    unittest.main()
