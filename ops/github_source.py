"""Read immutable public source; infrastructure credentials never reach GitHub."""
import os
import re
import subprocess
import urllib.request

REPOSITORY = 'codex-aethernum/pack'
MAX_ARCHIVE = 100 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def revision(value):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{40}', value):
        raise ValueError('An immutable GitHub commit is required')
    return value


def head():
    environment = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_NOSYSTEM': '1',
                   'GIT_CONFIG_GLOBAL': os.devnull}
    raw = subprocess.check_output(['git', '-c', 'credential.helper=', '-c', 'core.hooksPath=/dev/null',
        'ls-remote', '--exit-code', 'https://github.com/' + REPOSITORY + '.git',
        'refs/heads/main'], env=environment, timeout=60, stderr=subprocess.DEVNULL)
    match = re.fullmatch(rb'([a-f0-9]{40})\trefs/heads/main\n', raw)
    if not match:
        raise ValueError('Ambiguous GitHub main reference')
    return match[1].decode('ascii')


def archive(sha):
    request = urllib.request.Request('https://codeload.github.com/' + REPOSITORY + '/zip/' + revision(sha))
    with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
        raw = response.read(MAX_ARCHIVE + 1)
    if len(raw) > MAX_ARCHIVE:
        raise ValueError('Source archive exceeds the size limit')
    return raw


def identity(sha):
    return {'provider': 'github', 'repository': REPOSITORY, 'revision': revision(sha)}
