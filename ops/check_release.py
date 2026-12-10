"""Check release locks and launcher metadata without resolving newer versions."""
import json
from pathlib import Path
import re
from urllib.parse import urlsplit


def check(source):
    source = Path(source)
    release = json.loads((source / 'release.json').read_text())
    lock = json.loads((source / 'distribution/playable-mods.lock.json').read_text())
    mods = lock['mods']
    if not mods or len(mods) != lock['client_count'] or sum(m['server'] for m in mods) != lock['server_count']:
        raise ValueError('Declared client/server counts differ from the lock')
    for key in ('slug', 'filename'):
        if len({m[key].casefold() for m in mods}) != len(mods):
            raise ValueError('Duplicate locked mod ' + key)
    for mod in mods:
        if (Path(mod['filename']).name != mod['filename'] or '\\' in mod['filename']
                or not mod['filename'].endswith('.jar') or type(mod['size']) is not int or mod['size'] <= 0
                or not re.fullmatch('[a-f0-9]{64}', mod['sha256']) or type(mod['server']) is not bool):
            raise ValueError('Invalid locked mod metadata')
        url = urlsplit(mod['source_url'])
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query:
            raise ValueError('Locked public HTTPS mod source required')
    for name in ('distribution/mmc-pack.json', 'mmc-pack.json'):
        components = {c['uid']: c['version'] for c in json.loads((source / name).read_text())['components']}
        if components.get('net.minecraft') != release['minecraft'] or components.get('net.neoforged') != release['neoforge']:
            raise ValueError('Prism component versions differ from the server release')
    return {'minecraft': release['minecraft'], 'neoforge': release['neoforge'],
            'client_mods': len(mods), 'server_mods': lock['server_count']}


if __name__ == '__main__':
    print(json.dumps(check(Path(__file__).resolve().parents[1])))
