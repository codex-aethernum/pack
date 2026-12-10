"""Exercise the produced portable archive with small, local fixtures."""

import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile

from package_windows import build_package
from updater.packaging import (INSTALLER_FILENAME, KIT_PREFIX, build_kit,
                               compile_updater, hook_config)


def disk_temporary():
    root = Path.home() / ".cache/codex-tmp"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=root)


def installer_fixture(source, downloads):
    """A locked local JAR fixture: packaging must verify its real ZIP/hash."""
    path = downloads / INSTALLER_FILENAME
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\nMain-Class: TestInstaller\r\n\r\n")
        archive.writestr("fixture.txt", b"offline installer packaging fixture")
    record = {"version": "0.5.14", "size": path.stat().st_size,
              "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
              "url": "https://github.com/packwiz/packwiz-installer/releases/download/v0.5.14/packwiz-installer.jar"}
    (source / "distribution/updater-assets.lock.json").write_text(json.dumps({"packwiz_installer": record}))
    return path


def pe_image():
    data = bytearray(256)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", data, 0x84, 0x8664)
    struct.pack_into("<H", data, 0x98, 0x20B)
    return bytes(data)


class PackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compilation = disk_temporary()
        cls.addClassCleanup(cls.compilation.cleanup)
        cls.updater_jar = compile_updater(Path(__file__).resolve().parents[1],
                                          Path(cls.compilation.name) / "updater.jar")

    def setUp(self):
        self.temporary = disk_temporary()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.downloads = self.root / "downloads"
        self.cache = self.root / "cache"
        for path in (self.source / "distribution", self.downloads, self.cache):
            path.mkdir(parents=True)
        actual = Path(__file__).parent
        for name in ("Start-Windows.cmd", "Windows-README.txt", "mmc-pack.json",
                     "Update-Windows.cmd", "Update-SteamDeck.sh", "Update-README.txt"):
            (self.source / "distribution" / name).write_bytes((actual / name).read_bytes())
        self.installer = installer_fixture(self.source, self.downloads)
        assets = []
        for name, entries in (
            ("PrismLauncher-Windows-MinGW-w64-Portable-12.0.0.zip",
             {"prismlauncher.exe": pe_image(), "portable.txt": b""}),
            ("OpenJDK21U-jre_x64_windows_hotspot_21.0.13.1_2.zip",
             {"jdk-test-jre/bin/java.exe": pe_image(),
              "jdk-test-jre/bin/javaw.exe": pe_image(), "jdk-test-jre/release": b"fixture"}),
        ):
            path = self.downloads / name
            with zipfile.ZipFile(path, "w") as archive:
                for entry, content in entries.items():
                    archive.writestr(entry, content)
            assets.append({"filename": name, "hash": hashlib.sha256(path.read_bytes()).hexdigest(),
                           "algorithm": "sha256", "size": path.stat().st_size})
        (self.source / "distribution/launcher-assets.lock.json").write_text(json.dumps(assets))
        mod = b"verified mod fixture"
        digest = hashlib.sha256(mod).hexdigest()
        (self.cache / (digest + ".jar")).write_bytes(mod)
        self.mod = {"slug": "fixture", "filename": "fixture.jar", "sha256": digest,
                    "size": len(mod), "server": True, "patch": None,
                    "source_url": "https://cdn.modrinth.com/fixture.jar"}
        (self.source / "distribution/playable-mods.lock.json").write_text(
            json.dumps({"client_count": 1, "mods": [self.mod]}))
        for path in ("config/pack.toml", "config/coldsweat/main.toml", "config/appleskin-client.toml",
                     "kubejs/server_scripts/pack.js", "logs/latest.log",
                     "saves/private/level.dat", "options.txt", "mods/old.jar.disabled",
                     "kubejs/cache/generated.json"):
            target = self.source / "minecraft" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixture")

    def build(self):
        return build_package(self.source, self.downloads, self.cache, self.root / "family.zip",
                             nickname="Child_Test", server="127.0.0.1:25565", heap_mib=12288,
                             updater_jar=self.updater_jar)

    def test_archive_has_pinned_pack_portable_java_and_no_runtime_data(self):
        receipt = self.build()
        with zipfile.ZipFile(self.root / "family.zip") as archive:
            self.assertIsNone(archive.testzip())
            names = archive.namelist()
            prefix = "CodexAethernum-Windows/"
            game = prefix + "Data/instances/CodexAethernum/minecraft/"
            self.assertEqual(archive.read(game + "mods/fixture.jar"), b"verified mod fixture")
            self.assertEqual(archive.read(game + "config/pack.toml"), b"fixture")
            self.assertIn(prefix + "Java/bin/javaw.exe", names)
            self.assertIn(prefix + "Prism/prismlauncher.exe", names)
            self.assertFalse(any("/logs/" in n or "/saves/" in n or "/cache/" in n
                                 or n.endswith(".disabled") or n.endswith("options.txt") for n in names))
            accounts = json.loads(archive.read(prefix + "Data/accounts.json"))
            self.assertEqual(accounts["accounts"][0]["profile"]["name"], "Child_Test")
            self.assertEqual(accounts["accounts"][0]["type"], "Offline")
            config = archive.read(prefix + "Data/instances/CodexAethernum/instance.cfg").decode()
            self.assertIn("MaxMemAlloc=12288", config)
            self.assertIn(hook_config(), config)
            self.assertEqual(config.count("WrapperCommand="), 1)
            self.assertNotIn("/home/", config)
            self.assertEqual(archive.read(game + ".aethernum/updater.jar"), self.updater_jar.read_bytes())
            self.assertEqual(archive.read(game + ".aethernum/installer.jar"), self.installer.read_bytes())
            baseline = archive.read(game + ".aethernum/baseline.tsv").decode("utf-8")
            self.assertIn("mods/fixture.jar\t" + str(self.mod["size"]) + "\t" + self.mod["sha256"] + "\tmanaged\n", baseline)
            self.assertIn("config/appleskin-client.toml\t7\t", baseline)
            self.assertIn("\tdefault\n", baseline)
            self.assertNotIn("options.txt", baseline)
            self.assertNotIn("config/pack.toml", baseline)
            starter = archive.read(prefix + "Start-Windows.cmd").decode()
            self.assertIn("127.0.0.1:25565", starter)
            self.assertNotIn("@SERVER@", starter)
        self.assertEqual(receipt["mod_count"], 1)
        self.assertEqual(receipt["sha256"], hashlib.sha256((self.root / "family.zip").read_bytes()).hexdigest())
        self.assertFalse(receipt["windows_runtime_tested"])
        self.assertTrue(receipt["updater_hashes_verified"])

    def test_changed_updater_asset_is_rejected(self):
        self.installer.write_bytes(self.installer.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "Pinned updater asset"):
            self.build()
        self.assertFalse((self.root / "family.zip").exists())

    def test_missing_updater_entry_point_does_not_produce_a_bundle(self):
        bad = self.root / "incomplete-updater.jar"
        with zipfile.ZipFile(bad, "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Main-Class: FamilyUpdater\r\n")
        self.updater_jar = bad
        with self.assertRaisesRegex(ValueError, "Incomplete updater JAR"):
            self.build()
        self.assertFalse((self.root / "family.zip").exists())

    def test_legacy_kit_is_complete_and_contains_no_profile_or_personal_data(self):
        output = self.root / "обновление семьи.zip"
        receipt = build_kit(self.source, self.downloads, output, updater_jar=self.updater_jar)
        with zipfile.ZipFile(output) as archive:
            names = archive.namelist()
            self.assertEqual(len(names), 7)
            self.assertTrue(all(name.startswith(KIT_PREFIX + "/") for name in names))
            self.assertEqual(archive.read(KIT_PREFIX + "/updater.jar"), self.updater_jar.read_bytes())
            self.assertEqual(archive.read(KIT_PREFIX + "/installer.jar"), self.installer.read_bytes())
            self.assertNotIn(b"options.txt", archive.read(KIT_PREFIX + "/baseline.tsv"))
            self.assertIn(b"base.url=https://updates.example.invalid/aethernum/\n",
                          archive.read(KIT_PREFIX + "/updater.properties"))
            windows = archive.read(KIT_PREFIX + "/Update-Windows.cmd")
            self.assertIn(b"\r\n", windows)
            self.assertNotIn(b"\n", windows.replace(b"\r\n", b""))
            archive.read(KIT_PREFIX + "/Update-README.txt").decode("utf-8-sig")
            self.assertTrue(archive.getinfo(KIT_PREFIX + "/Update-SteamDeck.sh").external_attr >> 16 & 0o111)
        self.assertTrue(receipt["crc_verified"])
        self.assertFalse(receipt["windows_runtime_tested"])

    def test_legacy_kit_rejects_corrupt_asset_without_output(self):
        self.installer.write_bytes(b"corrupt")
        output = self.root / "kit.zip"
        with self.assertRaisesRegex(ValueError, "Pinned updater asset"):
            build_kit(self.source, self.downloads, output, updater_jar=self.updater_jar)
        self.assertFalse(output.exists())

    def test_changed_download_is_rejected(self):
        path = self.downloads / "PrismLauncher-Windows-MinGW-w64-Portable-12.0.0.zip"
        path.write_bytes(path.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "Pinned asset"):
            self.build()
        self.assertFalse((self.root / "family.zip").exists())

    def replace_launcher(self, entries):
        path = self.downloads / "PrismLauncher-Windows-MinGW-w64-Portable-12.0.0.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name, value in entries.items():
                archive.writestr(name, value)
        lock = self.source / "distribution/launcher-assets.lock.json"
        records = json.loads(lock.read_text())
        record = next(item for item in records if item["filename"] == path.name)
        record.update(hash=hashlib.sha256(path.read_bytes()).hexdigest(), size=path.stat().st_size)
        lock.write_text(json.dumps(records))

    def test_asset_cannot_escape_its_directory(self):
        self.replace_launcher({"prismlauncher.exe": pe_image(), "../../escape.txt": b"wrong"})
        with self.assertRaisesRegex(ValueError, "Unsafe asset archive path"):
            self.build()
        self.assertFalse((self.root / "escape.txt").exists())

    def test_non_windows_x64_launcher_is_rejected(self):
        wrong_machine = bytearray(pe_image())
        struct.pack_into("<H", wrong_machine, 0x84, 0x14C)
        self.replace_launcher({"prismlauncher.exe": bytes(wrong_machine), "portable.txt": b""})
        with self.assertRaisesRegex(ValueError, "not AMD64"):
            self.build()


if __name__ == "__main__":
    unittest.main()
