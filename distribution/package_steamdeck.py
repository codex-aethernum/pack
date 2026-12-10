#!/usr/bin/env python3
"""Package the pinned Linux launcher, Java and full mod set for SteamOS."""
import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
import shutil
import struct
import subprocess
import tarfile
import tempfile

from package_windows import SOURCE_ROOTS, RUNTIME_PARTS, checked_asset, offline_accounts
from package_windows import instance_config as windows_instance_config
from content import materialize, sha256
from updater.packaging import bundle_payload

PREFIX = 'CodexAethernum-SteamDeck'
LAUNCHER = 'PrismLauncher-Linux-x86_64.AppImage'
JAVA = 'OpenJDK21U-jdk_x64_linux_hotspot_21.0.13.1_2.tar.gz'
HEAP_MIB = 10240


def check_elf_x64(path):
    with path.open('rb') as stream:
        header = stream.read(20)
    if len(header) != 20 or header[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', header, 18)[0] != 62:
        raise ValueError('Linux runtime must be ELF x86-64: ' + path.name)


def extract_java(archive, destination):
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        temporary = Path(temporary)
        with tarfile.open(archive, 'r:gz') as package:
            members = package.getmembers()
            roots = {PurePosixPath(m.name).parts[0] for m in members}
            if len(roots) != 1 or any(PurePosixPath(m.name).is_absolute() or '..' in PurePosixPath(m.name).parts for m in members):
                raise ValueError('Unsafe Java archive path')
            package.extractall(temporary, filter='data')
        shutil.move(temporary / next(iter(roots)), destination)


def instance_config():
    return windows_instance_config(HEAP_MIB).replace('MinecraftWinHeight=720', 'MinecraftWinHeight=800')


def build_package(source, downloads, cache, output, *, nickname="Player", server="127.0.0.1:25565", java_home=None, updater_jar=None):
    source, downloads, cache, output = map(Path, (source, downloads, cache, output))
    if not re.fullmatch('[A-Za-z0-9_]{3,16}', nickname):
        raise ValueError('Invalid Minecraft nickname')
    if not re.fullmatch('[A-Za-z0-9.-]+:[0-9]{1,5}', server) or not 1 <= int(server.rsplit(':',1)[1]) <= 65535:
        raise ValueError('Invalid game server')
    distribution = source / 'distribution'
    assets = {x['filename']: x for x in json.loads((distribution / 'launcher-assets.lock.json').read_text())}
    launcher, java = (checked_asset(downloads, assets[name]) for name in (LAUNCHER, JAVA))
    manifest_path = distribution / 'playable-mods.lock.json'
    manifest = json.loads(manifest_path.read_text())
    mods = manifest['mods']
    if len(mods) != manifest['client_count'] or len({m['filename'].casefold() for m in mods}) != len(mods):
        raise ValueError('Client mod manifest count or filenames do not match')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='aethernum-deck-', dir=output.parent) as temporary:
        work = Path(temporary)
        bundle = work / PREFIX
        bundle.mkdir()
        appimage = work / 'Prism.AppImage'
        shutil.copyfile(launcher, appimage)
        appimage.chmod(0o755)
        subprocess.run([str(appimage), '--appimage-extract'], cwd=work, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)
        (work / 'squashfs-root').rename(bundle / 'Prism')
        extract_java(java, bundle / 'Java')
        for path in (bundle / 'Prism/AppRun', bundle / 'Prism/bin/prismlauncher', bundle / 'Java/bin/java'):
            check_elf_x64(path)
        instance = bundle / 'Data/instances/CodexAethernum'
        game = instance / 'minecraft'
        game.mkdir(parents=True)
        for name in SOURCE_ROOTS:
            original = source / 'minecraft' / name
            if original.is_symlink():
                raise ValueError('Pack source contains a symlink')
            if not original.exists():
                continue
            candidates = [original] if original.is_file() else original.rglob('*')
            for path in candidates:
                relative = path.relative_to(source / 'minecraft')
                if path.is_symlink():
                    raise ValueError('Pack source contains a symlink')
                if not path.is_file() or RUNTIME_PARTS.intersection(relative.parts) or path.name.endswith(('.disabled', '.log', '.lock')):
                    continue
                target = game / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        for number, mod in enumerate(mods, 1):
            materialize(mod, game / 'mods', cache)
            if number % 20 == 0 or number == len(mods):
                print(f'Verified Steam Deck mod {number}/{len(mods)}', flush=True)
        updater_hashes = bundle_payload(source, downloads, game, java_home=java_home, updater_jar=updater_jar)
        shutil.copyfile(distribution / 'mmc-pack.json', instance / 'mmc-pack.json')
        (instance / 'instance.cfg').write_text(instance_config())
        (bundle / 'Data/accounts.json').write_text(json.dumps(offline_accounts(nickname), indent=2))
        (bundle / 'Data/prismlauncher.cfg').write_text(
            '[General]\nLanguage=ru\nIgnoreJavaWizard=true\nAutomaticJavaDownload=false\n'
            'AutomaticJavaSwitch=false\nUserAskedAboutAutomaticJavaDownload=true\n')
        (game / 'options.txt').write_text(
            'version:3955\nlang:ru_ru\nfullscreen:true\ngraphicsMode:0\nguiScale:2\n'
            'maxFps:40\nrenderDistance:6\nsimulationDistance:4\nparticles:2\n'
            'renderClouds:false\nmipmapLevels:2\nautoJump:false\nonboardAccessibility:false\n')
        for script in ('Start-SteamDeck.sh', 'Install-SteamDeck.sh'):
            (bundle / script).write_text((distribution / script).read_text().replace('@NICKNAME@', nickname).replace('@SERVER@', server))
            (bundle / script).chmod(0o755)
        shutil.copyfile(distribution / 'SteamDeck-README.txt', bundle / 'ПРОЧИТАЙ.txt')
        shutil.copyfile(manifest_path, bundle / 'playable-mods.lock.json')
        built = work / 'bundle.tar.gz'
        with tarfile.open(built, 'w:gz', compresslevel=1) as archive:
            archive.add(bundle, arcname=PREFIX)
        expected = {(game / 'mods' / mod['filename']).relative_to(work).as_posix(): mod['sha256'] for mod in mods}
        expected.update({(game / '.aethernum' / name).relative_to(work).as_posix(): digest
                         for name, digest in updater_hashes.items()})
        executables = {PREFIX + '/' + name for name in ('Start-SteamDeck.sh', 'Install-SteamDeck.sh', 'Prism/AppRun', 'Java/bin/java')}
        file_count = 0
        # A streaming pass avoids restarting gzip decompression for every mod.
        with tarfile.open(built, 'r|gz') as archive:
            for member in archive:
                file_count += member.isfile()
                if member.name in expected:
                    with archive.extractfile(member) as stream:
                        if hashlib.file_digest(stream, 'sha256').hexdigest() != expected.pop(member.name):
                            raise ValueError('Steam Deck archive content hash mismatch')
                if member.name in executables:
                    if not member.mode & 0o111:
                        raise ValueError('Executable permission lost')
                    executables.remove(member.name)
        if expected or executables:
            raise ValueError('Steam Deck archive is missing required files')
        receipt = {'format': 1, 'filename': output.name, 'sha256': sha256(built),
                   'size': built.stat().st_size, 'file_count': file_count,
                   'mod_count': len(mods), 'mod_hashes_verified': True,
                   'manifest_sha256': sha256(manifest_path), 'linux_architecture': 'ELF x86-64',
                   'heap_mib': HEAP_MIB, 'server': server, 'nickname': nickname,
                   'steam_deck_runtime_tested': False, 'first_launch_requires_internet': True,
                   'updater_files': updater_hashes, 'updater_hashes_verified': True,
                   'assets': [{'filename': name, 'sha256': assets[name]['hash']} for name in (LAUNCHER, JAVA)]}
        built.replace(output)
        output.with_suffix(output.suffix + '.json').write_text(json.dumps(receipt, indent=2) + '\n')
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--downloads', type=Path, required=True)
    parser.add_argument('--mod-cache', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--nickname', required=True)
    parser.add_argument('--server', required=True)
    parser.add_argument('--java-home', type=Path, help='Build JDK 21 or newer')
    args = parser.parse_args()
    result = build_package(Path(__file__).resolve().parents[1], args.downloads, args.mod_cache, args.output,
                           nickname=args.nickname, server=args.server, java_home=args.java_home)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
