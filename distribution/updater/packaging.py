"""Build the pinned Java 21 updater payload and the one-time adoption kit.

No launcher profile is opened or changed here. The normal bundle builders use
the same payload as the kit, with a baseline for their own packaged content.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))
from client_release import BASE_URL, records, tsv
from content import sha256

INSTALLER_FILENAME = "packwiz-installer-0.5.14.jar"
PAYLOAD_FILES = ("updater.jar", "installer.jar", "baseline.tsv", "updater.properties")
KIT_PREFIX = "Update-CodexAethernum"


def installer_record(source):
    record = json.loads((Path(source) / "distribution/updater-assets.lock.json").read_text(encoding="utf-8"))["packwiz_installer"]
    if (record.get("version") != "0.5.14" or not isinstance(record.get("size"), int)
            or record["size"] <= 0 or not re.fullmatch(r"[a-f0-9]{64}", record.get("sha256", ""))
            or record.get("url") != "https://github.com/packwiz/packwiz-installer/releases/download/v0.5.14/packwiz-installer.jar"):
        raise ValueError("Invalid pinned packwiz installer lock")
    return record


def checked_installer(source, downloads):
    """Use a verified cache entry, or download exactly the locked release."""
    record = installer_record(source)
    downloads = Path(downloads)
    downloads.mkdir(parents=True, exist_ok=True)
    target = downloads / INSTALLER_FILENAME
    if target.is_symlink():
        raise ValueError("Pinned updater asset must not be a symlink")
    if not target.exists():
        # A partial response is never installed as a cache hit on the next run.
        with tempfile.TemporaryDirectory(prefix=".installer-", dir=downloads) as temporary:
            partial = Path(temporary) / INSTALLER_FILENAME
            with urlopen(record["url"], timeout=30) as incoming, partial.open("wb") as outgoing:
                total = 0
                while chunk := incoming.read(65536):
                    total += len(chunk)
                    if total > record["size"]:
                        raise ValueError("Pinned updater asset exceeds locked size")
                    outgoing.write(chunk)
            _check_installer(partial, record)
            partial.replace(target)
    _check_installer(target, record)
    return target


def _check_installer(path, record):
    if not path.is_file() or path.stat().st_size != record["size"] or sha256(path) != record["sha256"]:
        raise ValueError("Pinned updater asset does not match: " + INSTALLER_FILENAME)
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() is not None or "META-INF/MANIFEST.MF" not in archive.namelist():
                raise ValueError("Invalid packwiz installer JAR")
    except zipfile.BadZipFile as ex:
        raise ValueError("Invalid packwiz installer JAR") from ex


def java_compiler(java_home=None):
    """Prefer the configured or pinned JDK; never download an unpinned JDK."""
    explicit = java_home or os.environ.get("JAVA21_HOME")
    if explicit:
        candidate = Path(explicit) / "bin" / ("javac.exe" if os.name == "nt" else "javac")
    else:
        located = shutil.which("javac")
        if not located:
            raise ValueError("A JDK 21 or newer is required; set JAVA21_HOME")
        candidate = Path(located)
    version = subprocess.run([str(candidate), "-version"], check=True, capture_output=True,
                             text=True, timeout=30)
    match = re.search(r"javac\s+(\d+)", version.stdout + version.stderr)
    if not match or int(match.group(1)) < 21:
        raise ValueError("Updater compilation requires JDK 21 or newer")
    return candidate


def check_updater_jar(path):
    """Reject absent/placeholder payloads even when a caller supplies a JAR."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or archive.testzip() is not None:
                raise ValueError("Invalid updater JAR")
            manifest = archive.read("META-INF/MANIFEST.MF").decode("ascii")
            if "Main-Class: FamilyUpdater\r\n" not in manifest:
                raise ValueError("Updater JAR must start FamilyUpdater")
            for name in ("FamilyUpdater.class", "InstallUpdater.class"):
                content = archive.read(name)
                if content[:4] != b"\xca\xfe\xba\xbe" or len(content) < 8 or int.from_bytes(content[6:8], "big") != 65:
                    raise ValueError("Updater JAR must contain both Java 21 entry points")
    except (zipfile.BadZipFile, KeyError, UnicodeError) as ex:
        raise ValueError("Incomplete updater JAR") from ex


def _zip_write(archive, name, content, executable=False):
    info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = (0o100755 if executable else 0o100644) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, content)


def compile_updater(source, destination, *, java_home=None):
    """Compile both entry points; use stable ZIP metadata for a reproducible JAR."""
    source, destination = Path(source), Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".updater-build-", dir=destination.parent) as temporary:
        work = Path(temporary)
        classes = work / "classes"
        classes.mkdir()
        sources = [source / "distribution/updater/src" / name for name in ("FamilyUpdater.java", "InstallUpdater.java")]
        subprocess.run([str(java_compiler(java_home)), "--release", "21", "-encoding", "UTF-8",
                        "-d", str(classes), *map(str, sources)], check=True, timeout=120)
        built = work / "updater.jar"
        with zipfile.ZipFile(built, "w") as archive:
            _zip_write(archive, "META-INF/MANIFEST.MF", b"Manifest-Version: 1.0\r\nMain-Class: FamilyUpdater\r\n\r\n")
            for path in sorted(classes.rglob("*.class")):
                _zip_write(archive, path.relative_to(classes).as_posix(), path.read_bytes())
        check_updater_jar(built)
        built.replace(destination)
    return destination


def hook_config():
    # QSettings INI escaping must match InstallUpdater.encode, including the
    # outer quotes. Prism substitutes these portable variables before launch.
    def encode(text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    prefix = '"$INST_JAVA" -jar "$INST_MC_DIR/.aethernum/updater.jar" '
    return ("OverrideCommands=true\nPreLaunchCommand=" + encode(prefix + "sync")
            + "\nWrapperCommand=" + encode(prefix + "run") + "\n")


def build_payload(source, downloads, destination, *, java_home=None, updater_jar=None):
    source, destination = Path(source), Path(destination)
    installer = checked_installer(source, downloads)
    baseline = tsv(records(source))
    destination.mkdir(parents=True, exist_ok=True)
    if updater_jar is None:
        compile_updater(source, destination / "updater.jar", java_home=java_home)
    else:
        check_updater_jar(updater_jar)
        shutil.copyfile(updater_jar, destination / "updater.jar")
    shutil.copyfile(installer, destination / "installer.jar")
    (destination / "baseline.tsv").write_bytes(baseline)
    properties = "base.url=" + BASE_URL + "\ninstaller.sha256=" + installer_record(source)["sha256"] + "\n"
    (destination / "updater.properties").write_text(properties, encoding="ascii")
    return {name: sha256(destination / name) for name in PAYLOAD_FILES}


def bundle_payload(source, downloads, game, *, java_home=None, updater_jar=None):
    """Check that the bundle really contains every owned baseline file."""
    game = Path(game)
    for name, size, digest, _mode in records(source):
        path = game / name
        if not path.is_file() or path.is_symlink() or path.stat().st_size != size or sha256(path) != digest:
            raise ValueError("Bundle differs from its updater baseline: " + name)
    return build_payload(source, downloads, game / ".aethernum", java_home=java_home, updater_jar=updater_jar)


def build_kit(source, downloads, output_zip, *, java_home=None, updater_jar=None):
    """Prepare a small, offline-installable kit; this does not publish a release."""
    source, output_zip = Path(source), Path(output_zip)
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".adoption-kit-", dir=output_zip.parent) as temporary:
        work = Path(temporary)
        payload = work / KIT_PREFIX
        hashes = build_payload(source, downloads, payload, java_home=java_home, updater_jar=updater_jar)
        for name in ("Update-Windows.cmd", "Update-SteamDeck.sh", "Update-README.txt"):
            content = (source / "distribution" / name).read_bytes()
            if name.endswith(".cmd"):
                content = content.decode("ascii").replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii")
            elif name.endswith(".txt"):
                content = content.decode("utf-8-sig").encode("utf-8-sig")
            else:
                content = content.decode("utf-8").replace("\r\n", "\n").encode("utf-8")
            (payload / name).write_bytes(content)
            hashes[name] = sha256(payload / name)
        built = work / "kit.zip"
        with zipfile.ZipFile(built, "w") as archive:
            for path in sorted(payload.iterdir()):
                _zip_write(archive, KIT_PREFIX + "/" + path.name, path.read_bytes(), path.suffix == ".sh")
        with zipfile.ZipFile(built) as archive:
            if archive.testzip() is not None or len(archive.infolist()) != len(hashes):
                raise ValueError("Adoption kit archive verification failed")
            for name, digest in hashes.items():
                if hashlib.sha256(archive.read(KIT_PREFIX + "/" + name)).hexdigest() != digest:
                    raise ValueError("Adoption kit archive hash mismatch")
        receipt = {"format": 1, "filename": output_zip.name, "sha256": sha256(built),
                   "size": built.stat().st_size, "files": hashes, "crc_verified": True,
                   "windows_runtime_tested": False, "steam_deck_runtime_tested": False}
        built.replace(output_zip)
        output_zip.with_suffix(output_zip.suffix + ".json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--downloads", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--java-home", type=Path)
    args = parser.parse_args()
    print(json.dumps(build_kit(args.source_root, args.downloads, args.output, java_home=args.java_home), indent=2))


if __name__ == "__main__":
    main()
