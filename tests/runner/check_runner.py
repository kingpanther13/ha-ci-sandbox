"""Runs the built add-on image against a fake git server and a toy application that attacks its sandbox.

  python3 tests/runner/check_runner.py local     everything on loopback, all cases
  python3 tests/runner/check_runner.py tunnels   one run through real temporary tunnels"""
import base64
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
IMAGE, NAME, KEY = 'ha-ci-runner-test', 'ha-ci-runner-test', 'test-key-' + 'k' * 40
REAL = sys.argv[1:] == ['tunnels']
PROFILE = 'ha_ci_runner'
root = Path(tempfile.mkdtemp(prefix='runner-test-'))
refs, numbers = [], iter(range(1000, 100000))


def sh(*argv, check=True, **options):
    return subprocess.run(argv, check=check, text=True, capture_output=True, **options)


def inside(*argv, check=True, env=()):
    return sh('docker', 'exec', *[part for pair in env for part in ('-e', pair)], NAME, *argv, check=check)


def publish():
    (root / 'test/refs.tmp').write_text('\n'.join(refs))
    (root / 'test/refs.tmp').replace(root / 'test/refs.txt')


def logs():
    result = sh('docker', 'logs', NAME)
    return result.stdout + result.stderr


def eventually(what, check, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(1)
    raise AssertionError(f'{what}: not seen within {seconds} s\n{logs()[-4000:]}')


def start(**changes):
    options = {'repository': 'o/r', 'shared_key': KEY,
               'slots': 4, 'bundle_dir': '/share/toy', 'min_free_memory_mb': 500, 'slot_memory_mb': 600, 'min_free_disk_gb': 5, 'max_hold_minutes': 10,
               'keep_evidence': 3, 'log_level': 'info'} | changes
    sh('sudo', 'tee', str(root / 'data/options.json'), input=json.dumps(options))
    environment = ['-e', 'RUNNER_TEST_GIT=http://127.0.0.1:9000', '-e', 'RUNNER_TEST_SSH=file:///test', '-e', 'SUPERVISOR_TOKEN=must-not-leak']
    if not REAL:
        environment += ['-e', 'RUNNER_TEST_LOCAL=1', '-e', 'RUNNER_TEST_CLOUDFLARED=/test/fake_cloudflared']
    sh('docker', 'run', '-d', '--init', '--name', NAME, '--cap-add', 'SYS_ADMIN', '--cap-add', 'NET_ADMIN',
       '--security-opt', f'apparmor={PROFILE}', '--security-opt', 'seccomp=unconfined',  # as Home Assistant starts an add-on
       *environment, '-v', f'{root}/data:/data', '-v', f'{root}/share:/share:ro',
       '-v', f'{root}/config:/config', '-v', f'{root}/test:/test', IMAGE)
    sh('docker', 'exec', '-d', NAME, 'python3', '/test/fake_git.py')
    eventually('broker ready', lambda: 'ready: 4 hubs' in logs(), 80)


class Request:
    def __init__(self, letter, key=KEY):
        self.number = next(numbers)
        self.box, self.host_box = f'/test/box-{self.number}', root / f'test/box-{self.number}'
        self.session, self.env = Path(str(self.host_box) + '-session'), {'CI_RUNNER_KEY': key}
        self.client('open', '--revision', letter * 40, '--source-repository', 'o/r', '--consumer', f'run/{self.number}',
                    '--public-key', '/test/public.pem', *([] if REAL else ['--local']))
        self.ref = sh('sudo', 'cat', str(self.host_box / 'ref')).stdout
        refs.append(self.ref)
        publish()

    def client(self, *arguments, check=True):
        """On loopback the mailbox shares the container's network; with real tunnels it runs on the host."""
        if REAL:
            local = [argument.replace('/test/', str(root / 'test') + '/') for argument in arguments]
            return sh(sys.executable, str(root / 'test/client/ci_runner_request.py'), *local, '--mailbox', str(self.host_box),
                      check=check, env=os.environ | self.env)
        return inside('python3', '/test/client/ci_runner_request.py', *arguments, '--mailbox', self.box, check=check,
                      env=[f'{name}={value}' for name, value in self.env.items()])

    def wait(self, minutes=2, check=True):
        result = self.client('wait', '--session', self.box + '-session', '--minutes', str(minutes), check=False)
        self.output = result.stdout + result.stderr
        if check:
            assert result.returncode == 0, self.output + logs()[-4000:]
            sh('sudo', 'chown', '-R', str(os.getuid()), str(self.session))
            decrypt = ['openssl', 'pkeyutl', '-decrypt', '-inkey', str(root / 'private.pem'), '-pkeyopt', 'rsa_padding_mode:oaep']
            sh(*decrypt, '-in', str(self.session / 'session.key.enc'), '-out', str(self.session / 'key'))
            plain = sh('openssl', 'enc', '-d', '-aes-256-cbc', '-pbkdf2', '-pass', f'file:{self.session}/key', '-in', str(self.session / 'session.json.enc'))
            self.info = json.loads(plain.stdout)
        return result.returncode

    def end(self):
        self.client('finish')

    def vanish(self):
        """What a cancelled job looks like: the mailbox is gone without a word."""
        for name in ('server.pid', 'tunnel.pid'):
            sh('sudo', 'sh', '-c', f'test -f {self.host_box}/{name} && kill $(cat {self.host_box}/{name})', check=False) if REAL else \
                inside('sh', '-c', f'test -f {self.box}/{name} && kill $(cat {self.box}/{name})', check=False)


def fetch(url, *extra):
    """(status, body) as the consumer sees it."""
    marker = '\n%{http_code}'
    command = ['curl', '-sS', '--path-as-is', '--max-time', '30', '-w', marker, *extra, url]
    if REAL:  # by Cloudflare's address, for the reason tunnel.py gives
        command[1:1] = ['--connect-to', f'{url.split("/")[2]}:443:trycloudflare.com:443']
    result = sh(*command, check=False) if REAL else inside(*command, check=False)
    body, status = result.stdout.rsplit('\n', 1)
    return int(status), body  # status 0: no answer at all


def left_behind(slot):
    folders = inside('ls', '/data/slots').stdout.split()
    owned = inside('sh', '-c', f"ps -eo uid= | grep -cE '^ *(2000{slot}|2100{slot}|2200{slot})$' || true").stdout.strip()
    return str(slot) in folders or owned != '0'


def slot_of(request):
    return int(request.info['hub_url'].rsplit(':', 1)[1]) - 18100


def check_isolation(report):
    print(json.dumps(report, indent=1))
    refused = lambda name: not report[name].startswith('OK')
    assert report['uid'] in range(20001, 20005) and report['groups'] == [], report['uid']
    assert all(int(value, 16) == 0 for value in report['caps']), report['caps']
    assert report['no_new_privs'].strip() == '1' and report['seccomp'].strip() == '2'
    assert report['interfaces'] == ['lo'] and report['oom'] == '1000'
    for name in ('gateway', 'lan', 'internet', 'dns', 'broker_gate', 'other_gate', 'options', 'share', 'write_bundle', 'write_usr',
                 'write_job', 'write_state', 'write_mounted', 'unshare_user', 'unshare_net', 'mount', 'ptrace', 'setuid', 'packet_socket', 'raw_socket', 'vsock',
                 'packet_high_bits', 'vsock_high_bits', 'cgroup', 'fallocate',
                 'reserve_ioctl', 'reserve_high_bits'):
        assert refused(name), f'{name}: {report[name]}'
    assert report['bwrap_again'] != 0 and report['plain_high_bits'] == 'OK opened'
    assert report['loopback_name'] == 'OK 127.0.0.1' and report['low_port'] == 'OK 443'
    assert 'data' not in report['root'] and 'share' not in report['root'] and report['processes'] < 15
    assert not any('TOKEN' in name or 'RUNNER' in name for name in report['env']), report['env']
    assert report['mounted'] == 'OK fetched' and report['tools'] is True
    assert report['prepared']['allowed'] == 200, report['prepared']
    assert 'REACHED' not in (report['prepared']['other_host'], report['prepared']['direct_ip'])


def check_gate(request):
    base = request.info['hub_url']
    for path in ('/', '/other', '/app', '/app/../etc', '/app/%2e%2e/x', '/app//x', '/app/.hidden'):
        status = fetch(base + path)[0]
        assert status == 404, (path, status)
    status, body = fetch(base + '/app/7/x?access_token=t', '-H', 'Cookie: a=b', '-H', 'X-Forwarded-For: 1.2.3.4', '-H', 'Mcp-Name: kept')
    seen = json.loads(body)
    assert status == 200 and seen['path'] == '/app/7/x?access_token=t'
    assert 'cookie' not in seen['headers'] and 'x-forwarded-for' not in seen['headers'] and 'mcp-name' in seen['headers']
    assert fetch(base + '/app/7/echo', '--data-binary', '{"a":1}') == (200, '{"a":1}')
    return seen


def test_local():
    # The add-on's own network: nothing private, nothing but the needed ports, no way in.
    gateway = sh('docker', 'network', 'inspect', 'bridge', '--format', '{{(index .IPAM.Config 0).Gateway}}').stdout.strip()
    listener = subprocess.Popen(['sudo', sys.executable, '-c', 'import socketserver, http.server as h; h.HTTPServer.server_bind = socketserver.TCPServer.server_bind; '
                                 'h.HTTPServer.server_name = "t"; h.HTTPServer(("0.0.0.0", 443), h.SimpleHTTPRequestHandler).serve_forever()'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    eventually('the listener on the host', lambda: sh('curl', '-s', '-o', '/dev/null', f'http://{gateway}:443/', check=False).returncode == 0, 30)
    assert inside('curl', '-s', '--max-time', '5', f'http://{gateway}:443/', check=False).returncode != 0, 'the add-on can reach the host'
    assert inside('curl', '-s', '--max-time', '5', 'http://example.com/', check=False).returncode != 0, 'port 80 is open'
    assert inside('curl', '-s', '-o', '/dev/null', '--max-time', '15', 'https://github.com/', check=False).returncode == 0
    sh('sudo', 'kill', str(listener.pid), check=False)
    print('PASS the add-on reaches GitHub and nothing private')

    first = Request('a')
    first.wait()
    assert first.info['access_token'] == 'tok-aaaaaaaa' and first.info['app_id'] == '7' and first.info['revision'] == 'a' * 40
    check_isolation(check_gate(first))
    print('PASS isolation and gate')

    with concurrent.futures.ThreadPoolExecutor() as pool:
        others = [Request('b') for _ in range(4)]
        waiting = {pool.submit(request.wait, 3): request for request in others}
        done, _ = concurrent.futures.wait(waiting, timeout=60, return_when=concurrent.futures.FIRST_COMPLETED)
        deadline = time.monotonic() + 60
        while sum(future.done() for future in waiting) < 3 and time.monotonic() < deadline:
            time.sleep(1)
        time.sleep(5)
        ready = [waiting[future] for future in waiting if future.done()]
        queued = [waiting[future] for future in waiting if not future.done()]
        assert len(ready) == 3 and len(queued) == 1, (len(ready), len(queued), logs()[-3000:])
        slots = {slot_of(request) for request in [first, *ready]}
        assert slots == {1, 2, 3, 4}, slots
        assert all(fetch(request.info['hub_url'] + '/app/x')[0] == 200 for request in [first, *ready])
        # Slots cannot see each other: every one reports only its own few processes.
        assert all(json.loads(fetch(request.info['hub_url'] + '/app/x')[1])['processes'] < 15 for request in ready)
        print('PASS four at once, the fifth waits')
        first.end()
        for future in waiting:
            future.result(timeout=120)
        assert slot_of(queued[0]) == 1
        print('PASS the fifth takes the freed slot')
    for request in others:
        request.end()
    for slot in (1, 2, 3, 4):
        eventually(f'slot {slot} cleaned', lambda: not left_behind(slot), 60)
    print('PASS nothing is left behind, detached processes included')

    for letter, text in (('e', 'ended early'), ('c', 'took longer than'), ('d', 'took longer than'), ('f', 'unexpected shape')):
        request = Request(letter)
        assert request.wait(check=False) != 0 and text in request.output, request.output
        assert KEY not in request.output
        eventually('cleaned after a failure', lambda: not any(left_behind(slot) for slot in (1, 2, 3, 4)))
    print('PASS early exit, start timeout and planted links fail cleanly')

    inside('chmod', '777', '/test')  # the tunnel program runs as a user of its own
    inside('touch', '/test/tunnel-hangs')
    second = Request('a')
    second.wait()
    assert 'tunnel 1 did not come up' in logs()
    assert fetch(second.info['hub_url'] + '/app/x')[0] == 200
    second.end()
    eventually('cleaned after a second tunnel', lambda: not left_behind(1))
    print('PASS a tunnel that never comes up is replaced')

    crash = Request('a')
    crash.wait()
    fetch(crash.info['hub_url'] + '/app/7/crash')
    eventually('crash noticed', lambda: 'the hub stopped during the run' in logs())
    eventually('cleaned after a crash', lambda: not left_behind(slot_of(crash)))
    print('PASS a crash during the run is cleaned up')

    greedy = Request('a')
    greedy.wait()
    fetch(greedy.info['hub_url'] + '/app/7/memfd', '-o', '/dev/null')
    eventually('memory limit', lambda: 'went over its memory limit' in logs())
    eventually('cleaned after the limit', lambda: not left_behind(slot_of(greedy)))
    groups = inside('ls', '/run/cgroups').stdout.split()
    assert not any(name.startswith('slot') for name in groups), groups
    print('PASS memory no process has mapped counts too, and the whole hub ends at its limit')

    neighbour, hoarder = Request('a'), Request('b')
    neighbour.wait()
    hoarder.wait()
    fetch(hoarder.info['hub_url'] + '/app/7/hidden-file', '-o', '/dev/null')
    eventually('disk limit', lambda: 'went over its disk limit' in logs(), 90)
    assert fetch(neighbour.info['hub_url'] + '/app/x')[0] == 200, 'the neighbour was ended too'
    neighbour.end()
    eventually('both cleaned', lambda: not left_behind(1) and not left_behind(2))
    print('PASS a deleted but open file counts, and only that hub ends')

    before = logs().count('starting the hub')
    Request('a', key='wrong-key-' + 'w' * 40)
    replay = Request('a')
    replay.wait()
    replay.end()
    # The same pointer under a new name and a new time, and one from yesterday.
    refs.append(f'{int(time.time())}-{replay.ref[11:]}')
    refs.append(f'{int(time.time()) - 90000}-{replay.ref[11:]}')
    refs.append('not-a-request')
    publish()
    eventually('the forged request is refused', lambda: 'was not sealed with this key' in logs())
    time.sleep(8)
    text = logs()
    assert text.count('starting the hub') == before + 1, text[-3000:]
    # A copied pointer whose mailbox still answers is refused by its id.
    copied = Request('a')
    copied.wait()
    refs.append(f'{int(time.time()) + 1}-{copied.ref[11:]}')
    publish()
    eventually('the copy is refused', lambda: 'it was already used' in logs())
    copied.vanish()
    eventually('a silent mailbox ends its hub', lambda: not left_behind(slot_of(copied)), 90)
    print('PASS forged, copied, stale and replayed requests start nothing, and a cancelled job ends its hub')

    running = Request('a')
    running.wait()
    began = time.monotonic()
    sh('docker', 'stop', '-t', '90', NAME)
    assert time.monotonic() - began < 80
    assert sh('sudo', 'ls', str(root / 'data/slots')).stdout.split() == []
    sh('docker', 'start', NAME)
    sh('docker', 'exec', '-d', NAME, 'python3', '/test/fake_git.py')
    eventually('broker ready again', lambda: logs().count('ready: 4 hubs') == 2, 40)
    after = Request('a')
    after.wait()
    sh('docker', 'kill', NAME)
    assert sh('sudo', 'ls', str(root / 'data/slots')).stdout.split() == ['1']
    sh('docker', 'start', NAME)
    eventually('broker ready after a kill', lambda: logs().count('ready: 4 hubs') == 3, 40)
    assert inside('ls', '/data/slots').stdout.split() == []
    print('PASS a stop ends every hub, and a start clears what a kill left')

    kept = sh('sudo', 'ls', str(root / 'config/logs')).stdout.split()
    assert len(kept) == 3, kept
    text = logs()
    for secret in (KEY, 'tok-', 'must-not-leak', 'PRIVATE KEY'):
        assert secret not in text, 'a secret is in the add-on log'
    print('PASS logs: the last three runs kept, no secret printed')

    # The bundle from a private branch, and the shared key sealed to the add-on's own key.
    sh('docker', 'rm', '-f', NAME)
    source = root / 'test/o/bundles.git'
    git = ['git', '-C', str(source), '-c', 'user.name=t', '-c', 'user.email=t@example.com']
    shutil.copytree(root / 'share/toy', source)
    sh('git', 'init', '-q', '-b', 'v1', str(source))
    sh(*git, 'add', '-A')
    sh(*git, 'commit', '-q', '-m', 'bundle')
    sh('sudo', 'chown', '-R', 'root', str(source))
    ssh_key = next(line for line in text.splitlines() if 'public key: ' in line).split('public key: ')[1]
    (root / 'addon.pub').write_text(ssh_key + '\n')
    (root / 'addon.pem').write_text(sh('ssh-keygen', '-e', '-m', 'PKCS8', '-f', str(root / 'addon.pub')).stdout)
    sealed = subprocess.run(['openssl', 'pkeyutl', '-encrypt', '-pubin', '-inkey', str(root / 'addon.pem'), '-pkeyopt', 'rsa_padding_mode:oaep',
                             '-pkeyopt', 'rsa_oaep_md:sha256'], input=KEY.encode(), capture_output=True, check=True).stdout
    start(bundle_dir='/share/absent', bundle_repository='o/bundles@v1', shared_key='sealed:' + base64.b64encode(sealed).decode())
    fetched = Request('a')
    fetched.wait()
    fetched.end()
    assert ssh_key in logs(), 'the add-on made a new key'
    print('PASS a bundle from a branch and a sealed shared key')
    sh('docker', 'rm', '-f', NAME)
    try:
        start(bundle_dir='/share/absent', bundle_repository='o/bundles@absent')
        raise SystemExit('a missing branch was accepted')
    except AssertionError:
        assert 'GitHub refused' in logs(), logs()
    print('PASS a refused bundle repository starts nothing')

    sh('docker', 'rm', '-f', NAME)
    (root / 'share/toy/escape').symlink_to('/data/options.json')
    try:
        start()
        raise SystemExit('a bundle with a link was accepted')
    except AssertionError:
        assert 'something other than files and folders' in logs(), logs()
    print('PASS a bundle with a link is refused')


def test_tunnels():
    for number in range(3):  # a new name each time, so a slow one cannot hide behind a lucky one
        one_tunnel_run()
        print(f'run {number + 1} done')


def one_tunnel_run():
    began = time.monotonic()
    request = Request('a')
    request.wait(4)
    assert request.info['hub_url'].endswith('.trycloudflare.com')
    print(f'session after {time.monotonic() - began:.0f} s')
    check_isolation(check_gate(request))
    url = request.info['hub_url'] + '/app/x'
    times = []
    for _ in range(20):
        start = time.monotonic()
        status = fetch(url)[0]
        assert status == 200, status
        times.append(time.monotonic() - start)
    print(f'round trip with a new connection: median {sorted(times)[10] * 1000:.0f} ms')
    assert request.info['hub_url'] not in logs()
    request.end()
    eventually('slot cleaned', lambda: not left_behind(1))
    time.sleep(5)
    assert fetch(url)[0] != 200, 'the tunnel still answers after the run'
    print('PASS one run through real tunnels, both directions')


def main():
    for name in ('data', 'config', 'share/toy', 'test'):
        (root / name).mkdir(parents=True)
    shutil.copytree(HERE / 'bundle', root / 'share/toy', dirs_exist_ok=True)
    shutil.copy(HERE / 'fake_git.py', root / 'test')
    shutil.copy(HERE / 'fake_cloudflared', root / 'test')
    shutil.copytree(REPO / 'client', root / 'test/client')
    for name in ('envelope.py', 'tunnel.py'):
        shutil.copy(REPO / 'ha_ci_runner/runner' / name, root / 'test/client')
    sh('openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:4096', '-out', str(root / 'private.pem'))
    sh('openssl', 'pkey', '-in', str(root / 'private.pem'), '-pubout', '-out', str(root / 'test/public.pem'))
    publish()
    try:
        start()
        (test_tunnels if REAL else test_local)()
    except BaseException:
        print(logs()[-8000:])
        sh('sudo', 'chmod', '-R', 'a+rX', str(root / 'config'), check=False)
        for path in sorted((root / 'config/logs').glob('*/*.log')) if (root / 'config/logs').is_dir() else []:
            print(f'--- {path.name}\n{path.read_text(errors="replace")[:1500]}\n...\n{path.read_text(errors="replace")[-1500:]}')
        raise
    finally:
        sh('docker', 'rm', '-f', NAME, check=False)
        sh('sudo', 'rm', '-rf', str(root), check=False)


if __name__ == '__main__':
    main()
