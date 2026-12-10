import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

KEYS = {'legacy_repository', 'timezone', 'updates_url', 'bind_address', 'status_host', 'server_port', 'coolify_url',
        'updates_middleware', 'controller_user', 'credential_file', 'root_temporary',
        'whitelist', 'updates_subnet', 'updates_bridge', 'coolify_project',
        'coolify_environment', 'coolify_server_id', 'coolify_server_uuid', 'coolify_destination_uuid'}


def setting(name, default=None):
    if name not in KEYS:
        raise ValueError('Unknown installation setting')
    filename = os.environ.get('AETHERNUM_SITE_CONFIG')
    if not filename:
        return default
    path = Path(filename)
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('Installation configuration must be an absolute regular path')
    if path.stat().st_size > 16384:
        raise ValueError('Installation configuration is too large')
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or set(data) - KEYS:
        raise ValueError('Unknown installation configuration parameter')
    return data.get(name, default)


def url(value, *, private_http=False):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        raise ValueError('Invalid installation URL')
    parts = urlsplit(value)
    if not parts.hostname or not re.fullmatch('[A-Za-z0-9.-]+', parts.hostname) or not parts.path.startswith('/'):
        raise ValueError('Invalid URL host or absolute path')
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('URL credentials, queries and fragments are not allowed')
    if parts.scheme != 'https':
        try:
            address = ipaddress.ip_address(parts.hostname)
            local = address.is_private or address.is_loopback
        except ValueError:
            local = parts.hostname == 'localhost'
        if not (private_http and parts.scheme == 'http' and local):
            raise ValueError('HTTPS is required')
    return value.rstrip('/')


def updates_url():
    return url(setting('updates_url', 'https://updates.example.invalid/aethernum/')) + '/'


def coolify_url():
    return url(setting('coolify_url', 'http://127.0.0.1:8000/api/v1'), private_http=True)


def bind_address():
    return str(ipaddress.IPv4Address(setting('bind_address', '127.0.0.1')))


def server_port():
    port = setting('server_port', 25565)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Invalid game port')
    return port


def identifier(name, default=None):
    value = setting(name, default)
    if not isinstance(value, str) or not re.fullmatch('[a-zA-Z0-9_.@,-]+', value):
        raise ValueError('Explicit installation identifier required: ' + name)
    return value
