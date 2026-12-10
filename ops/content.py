"""Recreate the exact pinned mod files, including two resource-only fixes."""

import hashlib
import io
import json
from pathlib import Path
import shutil
import urllib.parse
import urllib.request
import zipfile

HOSTS = {"cdn.modrinth.com", "mediafilez.forgecdn.net", "edge.forgecdn.net",
         "ldtteam.jfrog.io", "maven.blamejared.com", "github.com"}
ARMOR = {"three_bolt_boots": "salvager_boots", "three_bolt_helmet": "salvager_helmet",
         "three_bolt_leggings": "salvager_waders", "three_bolt_suit": "salvager_suit"}


def sha256(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def patched_jar(data, slug):
    output = io.BytesIO()
    changed = []
    with zipfile.ZipFile(io.BytesIO(data)) as original, zipfile.ZipFile(output, "w") as archive:
        for info in original.infolist():
            value = original.read(info.filename)
            if slug == "cold-sweat" and "/insulator/aquamirae_three_bolt/" in info.filename:
                for old, new in ARMOR.items():
                    value = value.replace(("aquamirae:" + old).encode(), ("aquamirae:" + new).encode())
                if value != original.read(info.filename):
                    json.loads(value)
                    changed.append(info.filename)
            if slug == "structory-towers" and info.filename == "META-INF/neoforge.mods.toml":
                value = b'modLoader="lowcodefml"\nloaderVersion="[1,)"\n' + value
                changed.append(info.filename)
            archive.writestr(info, value)
    expected = 4 if slug == "cold-sweat" else 1
    if slug not in {"cold-sweat", "structory-towers"} or len(changed) != expected:
        raise ValueError("Unexpected mod resource patch")
    return output.getvalue()


def materialize(mod, destination, cache):
    name = mod["filename"]
    if not name.endswith(".jar") or Path(name).name != name or "\\" in name:
        raise ValueError("Invalid mod filename")
    digest = mod["sha256"]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Invalid pinned mod digest")
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    cached = cache / (digest + ".jar")
    if not (cached.is_file() and sha256(cached) == digest):
        url = urllib.parse.urlsplit(mod["source_url"])
        if url.scheme != "https" or url.hostname not in HOSTS or url.username or url.password:
            raise ValueError("Mod source is outside the pinned public repositories")
        request = urllib.request.Request(mod["source_url"], headers={"User-Agent": "homelab-aethernum/1.0"})
        with urllib.request.urlopen(request, timeout=120) as response:
            data = response.read(256 * 1024 * 1024 + 1)
        if len(data) > 256 * 1024 * 1024:
            raise ValueError("Mod download exceeds the size boundary")
        if mod.get("patch"):
            data = patched_jar(data, mod["slug"])
        if hashlib.sha256(data).hexdigest() != digest or len(data) != mod["size"]:
            raise ValueError("Pinned mod content does not match")
        temporary = cached.with_suffix(".part")
        temporary.write_bytes(data)
        temporary.replace(cached)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(cached, destination / name)
    return destination / name
