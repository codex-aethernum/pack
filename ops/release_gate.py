"""Fail-closed release identity, idle observations and the validation protocol."""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import time
import uuid
from stage import retained_fingerprint
from nbt import FINGERPRINT_FORMAT

SHA = re.compile(r'[a-f0-9]{40}')
PRESERVATION_SHA = re.compile(r'[a-f0-9]{64}')
VALIDATION_ATTEMPTS = 3
VALIDATION_BACKOFF = (60, 300)
SKIP = {'logs', '.mixin.out', '.sable', 'dynamic-data-pack-cache', 'console.fifo', '.stop-requested'}
LINKS = {'world': '/world/world', 'libraries': '/base/libraries',
         **{n: '/world/' + n for n in ('ops.json', 'banned-players.json', 'banned-ips.json', 'usercache.json')}}


def revision(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError('Invalid release revision')
    return value


def no_symlink_path(path):
    path = Path(path).absolute()
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise RuntimeError('Symlink in trusted project path')
    return path


def atomic_json(path, value, mode=0o600):
    path = Path(path)
    temporary = path.with_name(path.name + '.new-' + uuid.uuid4().hex)
    # Never follow a stale or user-created temporary link.
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def source_ready(root, sha):
    sha = revision(sha)
    source = no_symlink_path(Path(root) / 'sources' / sha)
    if no_symlink_path(source / '.source-ready').read_text().strip() != sha:
        raise RuntimeError('Source identity is not verified')
    return source


def no_removal(root, candidate, previous):
    """The old lock is mandatory; a missing lock cannot authorize removal."""
    old = source_ready(root, previous)
    new = source_ready(root, candidate)
    def mods(source):
        lock_path = no_symlink_path(source / 'distribution/playable-mods.lock.json')
        lock = json.loads(lock_path.read_text())
        rows = [m for m in lock['mods'] if m['server']]
        names = {m['slug'] for m in rows}
        if not rows or len(names) != len(rows) or len(rows) != lock['server_count']:
            raise RuntimeError('Invalid server content lock')
        return names
    if mods(old) - mods(new):
        raise RuntimeError('Removing server content requires a separately verified migration')


def fingerprint(root, sha):
    """Hash the actual staged static tree, without following persistent links."""
    sha = revision(sha)
    source = source_ready(root, sha)
    tree = no_symlink_path(Path(root) / 'releases' / sha)
    marker = json.loads(no_symlink_path(tree / 'release-ready.json').read_text())
    if marker.get('revision') != sha:
        raise RuntimeError('Candidate release marker mismatch')
    rows = []
    def walk(directory, relative=Path()):
        for path in sorted(directory.iterdir()):
            name = relative / path.name
            if not relative.parts and path.name in SKIP:
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                if name.as_posix() not in LINKS or os.readlink(path) != LINKS[name.as_posix()]:
                    raise RuntimeError('Unexpected candidate symlink')
                rows.append([name.as_posix(), 'link', os.readlink(path)])
            elif stat.S_ISDIR(info.st_mode):
                rows.append([name.as_posix(), 'directory'])
                walk(path, name)
            elif stat.S_ISREG(info.st_mode):
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, 'rb') as stream:
                    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                rows.append([name.as_posix(), info.st_size, digest])
            else:
                raise RuntimeError('Unexpected candidate special file')
    walk(tree)
    lock = json.loads(no_symlink_path(source / 'distribution/playable-mods.lock.json').read_text())
    server_mods = [item for item in lock['mods'] if item['server']]
    actual_mods = {row[0]: row[1:] for row in rows if row[0].startswith('mods/') and len(row) == 3}
    expected_mods = {}
    for item in server_mods:
        filename = item['filename']
        if not isinstance(filename, str) or Path(filename).name != filename or '\\' in filename or not filename.endswith('.jar'):
            raise RuntimeError('Invalid pinned server mod filename')
        expected_mods['mods/' + filename] = [item['size'], item['sha256']]
    if (not server_mods or len(expected_mods) != len(server_mods) or
            len(server_mods) != lock['server_count'] or marker.get('server_mods') != len(server_mods) or
            actual_mods != expected_mods):
        raise RuntimeError('Actual staged server mods differ from their pinned lock')
    return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()


def binding(root, candidate, previous):
    return {'format': 1, 'revision': revision(candidate), 'previous': revision(previous),
            'fingerprint': fingerprint(root, candidate)}


def inherited_current(root, candidate, previous):
    marker = json.loads(no_symlink_path(Path(root) / 'releases' / revision(candidate) / 'release-ready.json').read_text())
    return (marker.get('revision') == candidate and marker.get('previous') == previous and
            marker.get('inherited_fingerprint') == retained_fingerprint(
                no_symlink_path(Path(root) / 'releases' / revision(previous))))


def receipt_for(receipt, expected):
    if not isinstance(receipt, dict) or any(receipt.get(k) != v for k, v in expected.items()):
        return 'missing'
    state = receipt.get('status')
    if state == 'running' and not 0 <= time.time() - receipt.get('started', 0) <= 1200:
        return 'invalid'
    if state == 'passed':
        check = receipt.get('verification', {})
        if not isinstance(check, dict):
            return 'invalid'
        if expected.get('mode') == 'stopped' and check.get('checkpoint_sha256') != expected['checkpoint_sha256']:
            return 'invalid'
        if (check.get('revision') != expected['revision'] or
            check.get('checkpoint_revision') != expected['previous'] or
            not all(check.get(k) is True for k in ('booted', 'minecraft_status', 'clean_stop')) or
            check.get('isolated_network') != 'none' or check.get('published_ports') != [] or
            check.get('live_world_mounted') is not False or
            check.get('preservation_format') != FINGERPRINT_FORMAT or
            not isinstance(check.get('checkpoint_preservation_sha256'), str) or
            not PRESERVATION_SHA.fullmatch(check['checkpoint_preservation_sha256'])):
            return 'invalid'
    if state == 'deferred' and receipt.get('retryable') is True:
        attempts = receipt.get('attempts')
        retry_after = receipt.get('retry_after')
        if (type(attempts) is not int or not 1 <= attempts < VALIDATION_ATTEMPTS or
                type(retry_after) not in (int, float) or not 0 <= retry_after < float('inf')):
            return 'inspect'
    return state if state in ('passed', 'failed', 'inspect', 'running', 'deferred') else 'invalid'


def live_marker(root, previous):
    log = no_symlink_path(Path(root) / 'releases' / revision(previous) / 'logs/latest.log')
    info = log.stat()
    with log.open('rb') as stream:
        prefix = stream.read(min(info.st_size, 4096))
        stream.seek(max(0, info.st_size - 4096))
        tail = stream.read(info.st_size - max(0, info.st_size - 4096))
    return {'inode': info.st_ino, 'offset': info.st_size,
            'prefix_sha256': hashlib.sha256(prefix).hexdigest(),
            'tail_sha256': hashlib.sha256(tail).hexdigest()}


def world_still_current(root, receipt, *, ttl=120):
    """No player session may have changed the world since this checkpoint."""
    if not 0 <= time.time() - receipt.get('checked_at', 0) <= ttl:
        return False
    marker = receipt.get('live_marker', {})
    try:
        log = no_symlink_path(Path(root) / 'releases' / revision(receipt['previous']) / 'logs/latest.log')
        info = log.stat()
        offset = marker['offset']
        if type(offset) is not int or offset < 0 or marker['inode'] != info.st_ino or info.st_size < offset:
            return False
        with log.open('rb') as stream:
            prefix = stream.read(min(offset, 4096))
            stream.seek(max(0, offset - 4096))
            tail = stream.read(offset - max(0, offset - 4096))
            if (hashlib.sha256(prefix).hexdigest() != marker['prefix_sha256'] or
                    hashlib.sha256(tail).hexdigest() != marker['tail_sha256']):
                return False
            stream.seek(offset)
            # A bounded scan cannot silently skip a long unobserved log.
            text = stream.read(8 * 1024 * 1024 + 1)
        return len(text) <= 8 * 1024 * 1024 and b'joined the game' not in text
    except (OSError, KeyError, ValueError, RuntimeError):
        return False


def read_receipt(directory):
    directory = no_symlink_path(directory)
    for parent in directory.parents:
        info = parent.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Validation receipt parent is not root controlled')
    for path in (directory, directory / 'receipt.json'):
        no_symlink_path(path)
        info = path.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Validation receipt is not root controlled')
    return json.loads((directory / 'receipt.json').read_text())


def request_validation(state, expected):
    path = Path(state) / 'validation-request.json'
    atomic_json(path, expected, 0o600)


def stopped_binding(root, candidate, previous, checkpoint):
    value=checkpoint.get('sha256')
    if not isinstance(value,str) or not PRESERVATION_SHA.fullmatch(value):
        raise RuntimeError('Invalid final checkpoint identity')
    return {**binding(root,candidate,previous),'mode':'stopped','checkpoint_sha256':value}


def require_stopped(root, previous):
    """Positive native clean-save evidence plus a refused game connection.

    A timeout or broken Status response does not prove a stopped process.
    The wrapper's hold marker prevents Java restart. A ready marker observed
    in the bounded tail must precede the clean save; daily log rotation can
    remove the older startup marker. Full world identity is checked separately.
    """
    release=no_symlink_path(Path(root)/'releases'/revision(previous))
    flag=no_symlink_path(release/'.stop-requested')
    if not flag.is_file():raise RuntimeError('Stopped wrapper hold is unavailable')
    log=no_symlink_path(release/'logs/latest.log')
    with log.open('rb') as stream:
        stream.seek(max(0,log.stat().st_size-4*1024*1024));text=stream.read()
    ready=text.rfind(('AETHERNUM_RELEASE_READY='+previous).encode())
    saved=text.rfind(b'ThreadedAnvilChunkStorage: All dimensions are saved')
    if saved<0 or (ready>=0 and saved<ready):raise RuntimeError('Current native clean stop is not observed')
    try:online()
    except ConnectionRefusedError:return
    raise RuntimeError('A refused game port is required for stopped validation')


def queue(current, candidate, reason):
    if current.get('phase') != 'ready' or not current.get('verified'):
        raise RuntimeError('Only a verified live release can queue a candidate')
    return {**current, 'pending_revision': revision(candidate), 'pending_reason': reason}


def _varint(value):
    result = bytearray()
    while True:
        byte = value & 127; value >>= 7
        result.append(byte | (128 if value else 0))
        if not value: return bytes(result)


def online(host=None, port=None):
    """Read the Java status protocol; an unavailable/ambiguous count is an error."""
    from deployment_settings import setting, server_port
    host = host or setting("status_host", "127.0.0.1")
    port = server_port() if port is None else port
    with socket.create_connection((host, port), timeout=3) as connection:
        connection.settimeout(3)
        def exact(count):
            raw = b''
            while len(raw) < count:
                part = connection.recv(count - len(raw))
                if not part: raise RuntimeError('Truncated Minecraft status')
                raw += part
            return raw
        def number():
            result = 0
            for index in range(5):
                byte = exact(1)[0]; result |= (byte & 127) << (7 * index)
                if not byte & 128: return result
            raise RuntimeError('Invalid Minecraft status length')
        host_bytes = host.encode('ascii')
        handshake = b'\x00' + _varint(767) + _varint(len(host_bytes)) + host_bytes + struct.pack('>H', port) + b'\x01'
        connection.sendall(_varint(len(handshake)) + handshake + b'\x01\x00')
        size = number()
        if not 3 <= size <= 1024 * 1024: raise RuntimeError('Invalid Minecraft status size')
        raw = exact(size)
        if raw[0] != 0: raise RuntimeError('Unexpected Minecraft packet')
        length = 0
        for index in range(1, min(6, len(raw))):
            byte = raw[index]; length |= (byte & 127) << (7 * (index - 1))
            if not byte & 128: break
        else: raise RuntimeError('Invalid status text length')
        if len(raw) - index - 1 != length: raise RuntimeError('Minecraft status text mismatch')
        result = json.loads(raw[index + 1:].decode('utf-8'))
        if not isinstance(result, dict) or not isinstance(result.get('players'), dict) or not isinstance(result.get('version'), dict):
            raise RuntimeError('No reliable Minecraft status structure')
        count = result['players'].get('online')
        if type(count) is not int or count < 0: raise RuntimeError('No reliable player count')
        if result.get('version', {}).get('protocol') != 767:
            raise RuntimeError('Unexpected Minecraft protocol')
        return count


def maintenance(root, accepted):
    """The client rejects this complete atomic pointer before any game stop."""
    path = Path(root) / 'client-published/current.properties'
    temporary = path.with_name(path.name + '.maintenance-' + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write('format.version=1\nstatus=maintenance\nrelease=' + revision(accepted['revision']) + '\n')
            stream.flush(); os.fsync(stream.fileno())
        temporary.replace(path)
    finally: temporary.unlink(missing_ok=True)


def guarded_stop(release, *, probe=online, timeout=180):
    """False means a positively observed deferred stop; uncertainty raises."""
    release = Path(release)
    if probe() != 0: return False
    log = release / 'logs/latest.log'
    position = log.stat().st_size
    flag = release / '.stop-requested'
    flag.touch()
    fd = None
    try:
        fd = os.open(release / 'console.fifo', os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        if not stat.S_ISFIFO(os.fstat(fd).st_mode): raise RuntimeError('Invalid native console')
        os.write(fd, b'execute unless entity @a run stop\n')
    except Exception:
        flag.unlink(missing_ok=True)
        raise
    finally:
        if fd is not None: os.close(fd)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with log.open('rb') as stream:
            stream.seek(position); text = stream.read()
        if b'ThreadedAnvilChunkStorage: All dimensions are saved' in text:
            try: probe()
            except OSError: return True
            except RuntimeError: pass
        # A guard rejection is silent in vanilla. A reliable online observation
        # after submission proves it deferred; preserve the accepted release.
        else:
            try:
                if probe() > 0:
                    flag.unlink(missing_ok=True)
                    return False
            except (OSError, RuntimeError, ValueError):
                # Status often closes before the final clean-save log line.
                pass
        time.sleep(1)
    raise RuntimeError('Conditional stop outcome is uncertain; reconcile without repeating it')
