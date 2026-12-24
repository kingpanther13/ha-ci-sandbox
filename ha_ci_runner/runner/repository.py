"""What the add-on needs from GitHub, without an account token.

Requests are git refs of the watched public repository, listed over anonymous git. The bundle comes from a
branch of a private one, with a read-only deploy key this add-on makes for itself on its first start."""
import os
from pathlib import Path
import subprocess
import urllib.request

import sandbox

GIT = os.environ.get('RUNNER_TEST_GIT', 'https://github.com')
SSH = os.environ.get('RUNNER_TEST_SSH', 'ssh://git@ssh.github.com:443')
PREFIX = 'refs/ci-runner/'


def _packet(text):
    return f'{len(text) + 4:04x}{text}'.encode()


def request_names(repository):
    """The names below refs/ci-runner/, from one small protocol-v2 ls-refs call."""
    body = _packet('command=ls-refs\n') + b'0001' + _packet(f'ref-prefix {PREFIX}\n') + b'0000'
    call = urllib.request.Request(f'{GIT}/{repository}.git/git-upload-pack', data=body, headers={
        'Content-Type': 'application/x-git-upload-pack-request', 'Accept': 'application/x-git-upload-pack-result',
        'Git-Protocol': 'version=2', 'User-Agent': 'ha-ci-runner'})
    with urllib.request.urlopen(call, timeout=20) as response:
        data = response.read(1024 * 1024)
    names, position = [], 0
    while position + 4 <= len(data):
        length = int(data[position:position + 4], 16)
        if length < 4:
            break
        _commit, _, name = data[position + 4:position + length].decode('ascii', 'replace').strip().partition(' ')
        if name.startswith(PREFIX):
            names.append(name[len(PREFIX):])
        position += length
    return names


class Identity:
    """An RSA key that never leaves /data. Its public half is a deploy key, and seals the shared key."""
    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_file():
            temporary = self.path.with_suffix('.tmp')
            temporary.touch(mode=0o600)
            subprocess.run(['openssl', 'genrsa', '-traditional', '-out', str(temporary), '3072'], check=True, capture_output=True)
            temporary.replace(self.path)
        self.path.chmod(0o600)

    def public(self):
        return ' '.join(subprocess.run(['ssh-keygen', '-y', '-f', str(self.path)], check=True, capture_output=True, text=True).stdout.split()[:2])

    def unseal(self, data):
        result = subprocess.run(['openssl', 'pkeyutl', '-decrypt', '-inkey', str(self.path), '-pkeyopt', 'rsa_padding_mode:oaep',
                                 '-pkeyopt', 'rsa_oaep_md:sha256'], input=data, capture_output=True)
        if result.returncode:
            raise ValueError('shared_key was not sealed for this add-on')
        return result.stdout.decode('ascii')


class Refused(ValueError):
    """GitHub answered, and said no."""


def fetch_branch(repository, branch, store, identity):
    """The newest commit of a private repository's branch, fetched into the bare repository store."""
    if not (store / 'HEAD').is_file():
        subprocess.run(['git', 'init', '--quiet', '--bare', str(store)], check=True, capture_output=True)
    environment = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': '/nonexistent', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
                   'GIT_SSH_COMMAND': f'ssh -F /dev/null -i {identity.path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes '
                                      f'-o UserKnownHostsFile={sandbox.HERE}/known_hosts -o ConnectTimeout=20'}
    result = subprocess.run(['git', '-C', str(store), 'fetch', '--quiet', '--depth', '1', f'{SSH}/{repository}.git',
                             f'+refs/heads/{branch}:refs/heads/bundle'], env=environment, capture_output=True, text=True, timeout=300)
    if result.returncode:
        if any(text in result.stderr for text in ('Permission denied', 'Repository not found', "couldn't find remote ref", 'Host key verification')):
            raise Refused(f'GitHub refused {repository} ({branch}); is this add-on\'s key a deploy key there?')
        said = (result.stderr.strip().splitlines() or ['no message'])[0]
        raise OSError(f'the bundle repository could not be reached: {said[:200]}')


def export(store, target):
    """Write the fetched commit's files to target and return its short name."""
    target.mkdir()
    archive = subprocess.Popen(['git', '-C', str(store), 'archive', 'refs/heads/bundle'], stdout=subprocess.PIPE)
    subprocess.run(['tar', '-x', '--no-same-owner', '-C', str(target)], stdin=archive.stdout, check=True)
    if archive.wait():
        raise ValueError('the bundle commit could not be read')
    return subprocess.run(['git', '-C', str(store), 'rev-parse', '--short', 'refs/heads/bundle'], check=True, capture_output=True, text=True).stdout.strip()
