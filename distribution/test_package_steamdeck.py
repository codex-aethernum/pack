"""Check portable launch paths and the Linux runtime boundary."""
import json
import hashlib
import io
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tarfile
import tempfile
import unittest

from package_steamdeck import check_elf_x64, extract_java, instance_config
from package_steamdeck import build_package, JAVA, LAUNCHER, PREFIX
from updater.packaging import compile_updater, hook_config
import test_package_windows as fixture_helpers


def elf_image():
    data = bytearray(64)
    data[:6] = b'\x7fELF\x02\x01'
    struct.pack_into('<H', data, 18, 62)
    return bytes(data)


class SteamDeckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compilation = fixture_helpers.disk_temporary()
        cls.addClassCleanup(cls.compilation.cleanup)
        cls.updater_jar = compile_updater(Path(__file__).resolve().parents[1],
                                          Path(cls.compilation.name) / 'updater.jar')

    def test_launcher_relocates_java_and_passes_server_and_identity(self):
        with fixture_helpers.disk_temporary() as temporary:
            root = Path(temporary) / 'Игры для Deck'
            instance = root / 'Data/instances/CodexAethernum'
            instance.mkdir(parents=True)
            (instance / 'instance.cfg').write_text(instance_config())
            (root / 'Prism').mkdir()
            launcher = root / 'Prism/AppRun'
            launcher.write_text('#!/bin/bash\nprintf "%s\\0" "$@" > "$TEST_RECORD"\n')
            launcher.chmod(0o755)
            (root / 'Java/bin').mkdir(parents=True)
            (root / 'Java/bin/java').touch(mode=0o755)
            (root / 'Start-SteamDeck.sh').write_text(Path(__file__).with_name('Start-SteamDeck.sh').read_text().replace('@NICKNAME@', 'Deck_Test').replace('@SERVER@', '127.0.0.1:25565'))
            record = Path(temporary) / 'args'
            subprocess.run(['bash', str(root / 'Start-SteamDeck.sh'), '--help'], check=True,
                           env=os.environ | {'TEST_RECORD': str(record)})
            args = record.read_bytes().decode().rstrip('\0').split('\0')
            self.assertEqual(args, ['-d', str(root / 'Data'), '-l', 'CodexAethernum',
                                    '-a', 'Deck_Test', '-s', '127.0.0.1:25565', '--help'])
            config = (instance / 'instance.cfg').read_text()
            self.assertIn('JavaPath="' + str(root / 'Java/bin/java') + '"', config)
            self.assertIn('MaxMemAlloc=10240', config)
            self.assertIn(hook_config(), config)
            self.assertEqual(config.count('WrapperCommand='), 1)
            self.assertNotIn('@', config)

    def test_existing_deck_update_script_uses_bundled_java_and_paths_with_spaces(self):
        with fixture_helpers.disk_temporary() as temporary:
            root = Path(temporary) / 'Старые игры Deck'
            payload = root / 'Update-CodexAethernum'
            payload.mkdir(parents=True)
            (payload / 'updater.jar').write_bytes(self.updater_jar.read_bytes())
            (root / 'Data/instances/CodexAethernum/minecraft/mods').mkdir(parents=True)
            (root / 'Java/bin').mkdir(parents=True)
            java = root / 'Java/bin/java'
            java.write_text('#!/bin/bash\nprintf "%s\\0" "$@" > "$TEST_RECORD"\n')
            java.chmod(0o755)
            script = payload / 'Update-SteamDeck.sh'
            shutil.copyfile(Path(__file__).with_name(script.name), script)
            record = Path(temporary) / 'args'
            subprocess.run(['bash', str(script)], check=True, env=os.environ | {'TEST_RECORD': str(record)})
            args = record.read_bytes().decode().rstrip('\0').split('\0')
            self.assertEqual(args, ['-cp', str(payload / 'updater.jar'), 'InstallUpdater',
                                    str(root / 'Data/instances/CodexAethernum/minecraft'), str(payload)])

    def test_portable_deck_archive_has_real_updater_and_own_baseline(self):
        with fixture_helpers.disk_temporary() as temporary:
            root = Path(temporary)
            source, downloads, cache = (root / name for name in ('source', 'downloads', 'cache'))
            for path in (source / 'distribution', downloads, cache):
                path.mkdir(parents=True)
            actual = Path(__file__).parent
            for name in ('Start-SteamDeck.sh', 'Install-SteamDeck.sh', 'SteamDeck-README.txt', 'mmc-pack.json'):
                shutil.copyfile(actual / name, source / 'distribution' / name)
            installer = fixture_helpers.installer_fixture(source, downloads)
            # Execute only a tiny extractor fixture, then inspect the same ELF
            # boundary and complete output tar as the production builder.
            launcher = downloads / LAUNCHER
            launcher.write_text('#!/usr/bin/env python3\nfrom pathlib import Path\n'
                                'root=Path("squashfs-root")\n(root/"bin").mkdir(parents=True)\n'
                                + 'data=' + repr(elf_image()) + '\n'
                                'for name in ("AppRun", "bin/prismlauncher"):\n'
                                ' p=root/name; p.write_bytes(data); p.chmod(0o755)\n')
            java = downloads / JAVA
            with tarfile.open(java, 'w:gz') as archive:
                member = tarfile.TarInfo('jdk-fixture/bin/java')
                member.size, member.mode = len(elf_image()), 0o755
                archive.addfile(member, io.BytesIO(elf_image()))
            assets = [{'filename': path.name, 'hash': hashlib.sha256(path.read_bytes()).hexdigest(),
                       'algorithm': 'sha256', 'size': path.stat().st_size} for path in (launcher, java)]
            (source / 'distribution/launcher-assets.lock.json').write_text(json.dumps(assets))
            mod = b'verified Deck fixture'
            digest = hashlib.sha256(mod).hexdigest()
            (cache / (digest + '.jar')).write_bytes(mod)
            (source / 'distribution/playable-mods.lock.json').write_text(json.dumps({
                'client_count': 1, 'mods': [{'slug': 'fixture', 'filename': 'fixture.jar',
                    'sha256': digest, 'size': len(mod), 'server': True, 'patch': None,
                    'source_url': 'https://cdn.modrinth.com/fixture.jar'}]}))
            config = source / 'minecraft/config/coldsweat/main.toml'
            config.parent.mkdir(parents=True)
            config.write_text('mandatory=true\n')
            output = root / 'deck.tar.gz'
            receipt = build_package(source, downloads, cache, output, nickname='Deck_Test', server='127.0.0.1:25565', updater_jar=self.updater_jar)
            with tarfile.open(output, 'r:gz') as archive:
                game = PREFIX + '/Data/instances/CodexAethernum/minecraft/'
                self.assertEqual(archive.extractfile(game + '.aethernum/updater.jar').read(), self.updater_jar.read_bytes())
                self.assertEqual(archive.extractfile(game + '.aethernum/installer.jar').read(), installer.read_bytes())
                baseline = archive.extractfile(game + '.aethernum/baseline.tsv').read().decode()
                self.assertIn('mods/fixture.jar\t' + str(len(mod)) + '\t' + digest + '\tmanaged\n', baseline)
                self.assertIn('config/coldsweat/main.toml\t', baseline)
                self.assertNotIn('options.txt', baseline)
                config = archive.extractfile(PREFIX + '/Data/instances/CodexAethernum/instance.cfg').read().decode()
                self.assertIn(hook_config(), config)
                self.assertEqual(config.count('WrapperCommand='), 1)
                self.assertIn(b'maxFps:40\n', archive.extractfile(game + 'options.txt').read())
                accounts = json.load(archive.extractfile(PREFIX + '/Data/accounts.json'))
                self.assertEqual(accounts['accounts'][0]['profile']['name'], 'Deck_Test')
            self.assertTrue(receipt['updater_hashes_verified'])
            self.assertFalse(receipt['steam_deck_runtime_tested'])

    def test_non_x64_java_is_rejected(self):
        with fixture_helpers.disk_temporary() as temporary:
            path = Path(temporary) / 'java'
            data = bytearray(64)
            data[:6] = b'\x7fELF\x02\x01'
            struct.pack_into('<H', data, 18, 183)  # AArch64 rather than x86-64.
            path.write_bytes(data)
            with self.assertRaisesRegex(ValueError, 'x86-64'):
                check_elf_x64(path)

    def test_java_tar_cannot_write_outside_bundle(self):
        with fixture_helpers.disk_temporary() as temporary:
            root = Path(temporary)
            archive = root / 'java.tar.gz'
            with tarfile.open(archive, 'w:gz') as package:
                member = tarfile.TarInfo('jdk/../../escaped')
                package.addfile(member)
            with self.assertRaises((ValueError, tarfile.FilterError)):
                extract_java(archive, root / 'Java')
            self.assertFalse((root / 'escaped').exists())


if __name__ == '__main__':
    unittest.main()
