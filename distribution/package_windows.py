#!/usr/bin/env python3
"""Build the family Windows bundle from pinned public downloads and pack sources."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import sys
import tempfile
import uuid
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))
from content import materialize, sha256
from updater.packaging import bundle_payload, hook_config


LAUNCHER = "PrismLauncher-Windows-MinGW-w64-Portable-12.0.0.zip"
JAVA = "OpenJDK21U-jre_x64_windows_hotspot_21.0.13.1_2.zip"
PREFIX = "CodexAethernum-Windows"
SOURCE_ROOTS = ("blueprints", "config", "defaultconfigs", "kubejs", "resourcepacks", "icon.png")
RUNTIME_PARTS = {"cache", "logs", "saves", "crash-reports", "screenshots", "backups", ".sable"}


def checked_asset(downloads, record):
    path = downloads / record["filename"]
    if (record["algorithm"] != "sha256" or path.stat().st_size != record["size"]
            or sha256(path) != record["hash"]):
        raise ValueError("Pinned asset does not match: " + record["filename"])
    return path


def unpack_asset(path, destination, strip_root=False):
    """Reject archive paths that could overwrite files outside this asset's directory."""
    with zipfile.ZipFile(path) as archive:
        entries = []
        roots = set()
        seen = set()
        for info in archive.infolist():
            name = info.filename
            member = PurePosixPath(name)
            mode = info.external_attr >> 16
            if (not name or name.startswith("/") or "\\" in name or ":" in name
                    or ".." in member.parts or stat.S_ISLNK(mode)
                    or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))):
                raise ValueError("Unsafe asset archive path")
            key = name.rstrip("/").casefold()
            if key in seen:
                raise ValueError("Duplicate Windows asset path")
            seen.add(key)
            roots.add(member.parts[0])
            entries.append((info, member))
        if strip_root and len(roots) != 1:
            raise ValueError("Java archive must have one root directory")
        for info, member in entries:
            parts = member.parts[1:] if strip_root else member.parts
            if not parts:
                continue
            target = destination.joinpath(*parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)


def check_pe_amd64(path):
    with path.open("rb") as source:
        dos = source.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            raise ValueError("Invalid Windows executable: " + path.name)
        source.seek(struct.unpack_from("<I", dos, 0x3C)[0])
        header = source.read(26)
    if (len(header) != 26 or header[:4] != b"PE\0\0"
            or struct.unpack_from("<H", header, 4)[0] != 0x8664
            or struct.unpack_from("<H", header, 24)[0] != 0x20B):
        raise ValueError("Windows executable is not AMD64 PE32+: " + path.name)


def offline_accounts(nickname):
    player_id = uuid.UUID(bytes=hashlib.md5(("OfflinePlayer:" + nickname).encode()).digest(), version=3).hex
    return {"formatVersion": 3, "accounts": [{
        "active": True, "type": "Offline",
        "entitlement": {"canPlayMinecraft": True, "ownsMinecraft": True},
        "profile": {"id": player_id, "name": nickname, "capes": [],
                    "skin": {"id": "", "url": "", "variant": "classic"}},
        "ygg": {"extra": {"clientToken": uuid.uuid4().hex, "userName": nickname}, "token": "0"},
    }]}


def instance_config(heap_mib):
    return f"""[General]
ConfigVersion=1.3
InstanceType=OneSix
name=Codex Aethernum
iconKey=default
ManagedPack=false
AutomaticJava=false
JavaPath=
JavaVersion=21.0.13.1
JavaArchitecture=64
JavaRealArchitecture=amd64
JavaVendor=Eclipse Adoptium
OverrideJavaLocation=true
OverrideMemory=true
MinMemAlloc=1024
MaxMemAlloc={heap_mib}
OverrideJavaArgs=true
JvmArgs=-XX:ActiveProcessorCount=4
{hook_config().rstrip()}
OverrideWindow=true
MinecraftWinWidth=1280
MinecraftWinHeight=720
ShowConsole=true
ShowConsoleOnError=true
UseAccountForInstance=false
"""


def build_package(source_root, downloads, cache, output, *, nickname="Player",
                  server="127.0.0.1:25565", heap_mib=12288,
                  java_home=None, updater_jar=None):
    source_root, downloads, cache, output = map(Path, (source_root, downloads, cache, output))
    if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", nickname):
        raise ValueError("Minecraft nickname must contain 3–16 Latin letters, digits or underscores")
    if not re.fullmatch(r"[A-Za-z0-9.-]+:[0-9]{1,5}", server) or not 1 <= int(server.rsplit(":", 1)[1]) <= 65535:
        raise ValueError("Server must be a hostname or IPv4 address with a TCP port")
    if not 1024 <= heap_mib <= 32768:
        raise ValueError("Heap must be between 1024 and 32768 MiB")
    distribution = source_root / "distribution"
    assets = {item["filename"]: item for item in json.loads((distribution / "launcher-assets.lock.json").read_text())}
    launcher = checked_asset(downloads, assets[LAUNCHER])
    java = checked_asset(downloads, assets[JAVA])
    manifest_path = distribution / "playable-mods.lock.json"
    manifest = json.loads(manifest_path.read_text())
    mods = manifest["mods"]
    if len(mods) != manifest["client_count"] or len({m["filename"].casefold() for m in mods}) != len(mods):
        raise ValueError("Client mod manifest count or filenames do not match")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aethernum-windows-", dir=output.parent) as temporary:
        work = Path(temporary)
        bundle = work / PREFIX
        bundle.mkdir()
        unpack_asset(launcher, bundle / "Prism")
        unpack_asset(java, bundle / "Java", strip_root=True)
        for executable in (bundle / "Prism/prismlauncher.exe", bundle / "Java/bin/java.exe",
                           bundle / "Java/bin/javaw.exe"):
            check_pe_amd64(executable)
        data = bundle / "Data"
        instance = data / "instances/CodexAethernum"
        game = instance / "minecraft"
        game.mkdir(parents=True)
        for name in SOURCE_ROOTS:
            original = source_root / "minecraft" / name
            if original.is_symlink():
                raise ValueError("Pack source contains a symlink")
            if not original.exists():
                continue
            candidates = [original] if original.is_file() else original.rglob("*")
            for path in candidates:
                relative = path.relative_to(source_root / "minecraft")
                if path.is_symlink():
                    raise ValueError("Pack source contains a symlink")
                if (not path.is_file() or RUNTIME_PARTS.intersection(relative.parts)
                        or path.name.endswith((".disabled", ".log", ".lock"))):
                    continue
                target = game / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        for number, mod in enumerate(mods, 1):
            materialize(mod, game / "mods", cache)
            print(f"Verified client mod {number}/{len(mods)}: {mod['filename']}", flush=True)
        updater_hashes = bundle_payload(source_root, downloads, game, java_home=java_home, updater_jar=updater_jar)
        shutil.copyfile(distribution / "mmc-pack.json", instance / "mmc-pack.json")
        (instance / "instance.cfg").write_text(instance_config(heap_mib), encoding="utf-8")
        (data / "accounts.json").write_text(json.dumps(offline_accounts(nickname), indent=2), encoding="utf-8")
        (data / "prismlauncher.cfg").write_text(
            "[General]\nLanguage=ru\nIgnoreJavaWizard=true\nAutomaticJavaDownload=false\n"
            "AutomaticJavaSwitch=false\nUserAskedAboutAutomaticJavaDownload=true\n", encoding="utf-8")
        starter = (distribution / "Start-Windows.cmd").read_text(encoding="utf-8").replace("@SERVER@", server)
        (bundle / "Start-Windows.cmd").write_bytes(starter.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii"))
        readme = (distribution / "Windows-README.txt").read_text(encoding="utf-8")
        readme = readme.replace("@SERVER@", server).replace("@NICKNAME@", nickname).replace("@HEAP_MIB@", str(heap_mib))
        (bundle / "ПРОЧИТАЙ.txt").write_text(readme, encoding="utf-8-sig")
        shutil.copyfile(manifest_path, bundle / "playable-mods.lock.json")
        built = work / "bundle.zip"
        with zipfile.ZipFile(built, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(bundle.rglob("*")):
                if path.is_file():
                    compression = zipfile.ZIP_STORED if path.suffix.lower() in {".jar", ".zip", ".png", ".ogg"} else zipfile.ZIP_DEFLATED
                    archive.write(path, path.relative_to(work).as_posix(), compress_type=compression)
        with zipfile.ZipFile(built) as archive:
            if archive.testzip() is not None:
                raise ValueError("Final archive CRC verification failed")
            for mod in mods:
                member = PREFIX + "/Data/instances/CodexAethernum/minecraft/mods/" + mod["filename"]
                with archive.open(member) as content:
                    if hashlib.file_digest(content, "sha256").hexdigest() != mod["sha256"]:
                        raise ValueError("Final archive mod verification failed")
            for name, digest in updater_hashes.items():
                member = PREFIX + "/Data/instances/CodexAethernum/minecraft/.aethernum/" + name
                if hashlib.sha256(archive.read(member)).hexdigest() != digest:
                    raise ValueError("Final archive updater verification failed")
            file_count = len(archive.infolist())
        receipt = {
            "format": 1, "filename": output.name, "sha256": sha256(built),
            "size": built.stat().st_size, "file_count": file_count, "mod_count": len(mods),
            "manifest_sha256": sha256(manifest_path), "server": server, "nickname": nickname,
            "heap_mib": heap_mib, "windows_architecture": "AMD64 PE32+",
            "windows_runtime_tested": False, "crc_verified": True, "mod_hashes_verified": True,
            "first_launch_requires_internet": True,
            "updater_files": updater_hashes, "updater_hashes_verified": True,
            "assets": [{"filename": name, "sha256": assets[name]["hash"]} for name in (LAUNCHER, JAVA)],
        }
        built.replace(output)
        output.with_suffix(output.suffix + ".json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--downloads", type=Path, required=True)
    parser.add_argument("--mod-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--nickname", required=True)
    parser.add_argument("--server", required=True)
    parser.add_argument("--heap-mib", type=int, default=12288)
    parser.add_argument("--java-home", type=Path, help="Build JDK 21 or newer (not the bundled Windows JRE)")
    args = parser.parse_args()
    receipt = build_package(args.source_root, args.downloads, args.mod_cache, args.output,
                            nickname=args.nickname, server=args.server, heap_mib=args.heap_mib,
                            java_home=args.java_home)
    print(json.dumps(receipt, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
