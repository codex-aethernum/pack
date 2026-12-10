#!/usr/bin/python3
"""Recreate Java and NeoForge server libraries on a replacement Linux host."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import urllib.request

SOURCE = Path(__file__).resolve().parents[1]
INSTALLER = 'neoforge-21.1.251-installer.jar'
INSTALLER_URL = 'https://maven.neoforged.net/releases/net/neoforged/neoforge/21.1.251/' + INSTALLER
INSTALLER_SHA = 'f63d9011b89aa5db0f5cbe437bb21b2f8c2182ff0c6ac329b7bbf6c9b19bc741'


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def download(url, path, digest):
    if path.exists() and sha(path) == digest:
        return
    temporary = path.with_suffix('.part')
    with urllib.request.urlopen(url, timeout=120) as reply, temporary.open('wb') as output:
        while chunk := reply.read(1024 * 1024):
            output.write(chunk)
    if sha(temporary) != digest:
        raise ValueError('Downloaded runtime does not match its pin')
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    downloads = root / 'downloads'
    downloads.mkdir(parents=True, exist_ok=True)
    assets = json.loads((SOURCE / 'distribution/launcher-assets.lock.json').read_text())
    java = next(a for a in assets if 'jdk_x64_linux' in a['filename'])
    archive = downloads / java['filename']
    download(java['url'], archive, java['hash'])
    jdk = root / 'runtime/java-linux/jdk-21.0.13.1+2'
    if not jdk.is_dir():
        jdk.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, 'r:gz') as package:
            package.extractall(jdk.parent, filter='data')
    installer = downloads / INSTALLER
    download(INSTALLER_URL, installer, INSTALLER_SHA)
    server = root / 'runtime/server-lab'
    server.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(jdk / 'bin/java'), '-Xmx1024m', '-XX:ActiveProcessorCount=4',
                    '-jar', str(installer), '--installServer', str(server)], cwd=server, check=True)
    lock = json.loads((SOURCE / 'distribution/server-libraries.lock.json').read_text())
    for item in lock['files']:
        path = server / item['path']
        assert path.stat().st_size == item['size'] and sha(path) == item['sha256']
    print('Recreated and verified ' + str(len(lock['files'])) + ' server library files')


if __name__ == '__main__':
    main()
