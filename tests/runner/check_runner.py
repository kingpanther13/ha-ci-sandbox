"""Runs the built add-on image against a fake git server and a toy application that attacks its sandbox.

  python3 tests/runner/check_runner.py local     everything on loopback, all cases
  python3 tests/runner/check_runner.py tunnels   runs through real temporary tunnels"""
import base64
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
IMAGE, NAME, KEY = 'ha-ci-runner-test', 'ha-ci-runner-test', 'test-key-' + 'k' * 40
REAL = sys.argv[1:] == ['tunnels']
PROFILE = 'ha_ci_runner'
root = Path(tempfile.mkdtemp(prefix='runner-test-'))
refs, numbers, publishing = [], iter(range(1000, 100000)), threading.Lock()


def sh(*argv, check=True, **options):
    return subprocess.run(argv, check=check, text=True, capture_output=True, **options)


def inside(*argv, check=True, env=()):
    return sh('docker', 'exec', *[part for pair in env for part in ('-e', pair)], NAME, *argv, check=check)


def publish():
    with publishing:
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
               'slots': 4, 'bundle_dir': '/share/toy', 'min_free_memory_mb': 500, 'slot_memory_mb': 600, 'min_free_disk_gb': 5, 'keep_evidence': 3, 'log_level': 'info'} | changes
    sh('sudo', 'tee', str(root / 'data/options.json'), input=json.dumps(options))
    environment = ['-e', 'RUNNER_TEST_GIT=http://127.0.0.1:9000', '-e', 'RUNNER_TEST_SSH=file:///test', '-e', 'SUPERVISOR_TOKEN=must-not-leak']
    if not REAL:
        environment += ['-e', 'RUNNER_TEST_LOCAL=1']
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
        self.results, self.env = Path(str(self.host_box) + '-results'), {'CI_RUNNER_KEY': key}
        self.client('open', '--revision', letter * 40, '--source-repository', 'o/r', '--consumer', f'run/{self.number}', *([] if REAL else ['--local']))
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

    def wait(self, *extra, minutes=3, restarts=0):
        """True when the tests passed, False when they did not, None when there are no results."""
        result = self.client('wait', '--results', self.box + '-results', '--minutes', str(minutes), '--restarts', str(restarts), *extra, check=False)
        self.output = result.stdout + result.stderr
        if result.returncode:
            return None
        self.report = json.loads(sh('sudo', 'cat', str(self.results / 'results.json')).stdout)
        return 'The tests passed.' in self.output

    def vanish(self):
        """What a cancelled job looks like: the mailbox is gone without a word."""
        inside('sh', '-c', f'kill $(cat {self.box}/server.pid)', check=False)


def left_behind(*slots):
    folders = inside('ls', '/data/slots').stdout.split()
    owned = [inside('sh', '-c', f"ps -eo uid= | grep -cE '^ *2[0134]00{slot}$' || true").stdout.strip() for slot in slots]
    groups = inside('ls', '/run/cgroups').stdout.split()
    return any(str(slot) in folders or f'slot{slot}' in groups for slot in slots) or any(count != '0' for count in owned)


def check_isolation(report, uid):
    refused = lambda name: not report[name].startswith('OK')
    assert report['uid'] in range(uid + 1, uid + 5) and report['groups'] == [], report['uid']
    assert all(int(value, 16) == 0 for value in report['caps']), report['caps']
    assert report['no_new_privs'].strip() == '1' and report['seccomp'].strip() == '2'
    assert report['interfaces'] == ['lo'] and report['oom'] == '1000'
    for name in ('gateway', 'lan', 'internet', 'dns', 'broker_gate', 'other_gate', 'options', 'share', 'write_bundle', 'write_usr',
                 'write_job', 'write_state', 'unshare_user', 'unshare_net', 'mount', 'ptrace', 'setuid', 'packet_socket', 'raw_socket', 'vsock',
                 'packet_high_bits', 'vsock_high_bits', 'cgroup', 'fallocate', 'reserve_ioctl', 'reserve_high_bits'):
        assert refused(name), f'{name}: {report[name]}'
    assert report['java'].startswith('served 200 toy'), report['java']
    assert report['bwrap_again'] != 0 and report['plain_high_bits'] == 'OK opened'
    assert report['loopback_name'] == 'OK 127.0.0.1' and report['low_port'] == 'OK 443'
    assert 'data' not in report['root'] and 'share' not in report['root'] and report['processes'] < 15
    assert not any('TOKEN' in name or 'RUNNER' in name for name in report['env']), report['env']


def check_results(request):
    seen = request.report
    print(json.dumps(seen, indent=1))
    check_isolation(seen['attacks'], 23000)
    status, body = seen['application']
    application = json.loads(body)
    assert status == 200 and application['path'] == '/app/7/x?access_token=t'
    assert 'cookie' not in application['headers'] and 'mcp-name' in application['headers']
    check_isolation(application, 20000)
    assert application['mounted'] == 'OK fetched' and application['tools'] is True and not application['write_mounted'].startswith('OK')
    assert application['prepared']['allowed'] == 200, application['prepared']
    assert 'REACHED' not in (application['prepared']['other_host'], application['prepared']['direct_ip'])
    # The tests: only the gate's prefix, only the named folder, nothing of the bundle, the state or the application.
    assert set(seen['closed'].values()) == {404}, seen['closed']
    assert set(seen['smuggled'].values()) <= {400, 501}, seen['smuggled']
    assert 'outside' not in application, application.get('outside')
    assert seen['echo'] == [200, '{"a":1}'] and seen['session'] == {'app_id': '7', 'access_token': 'tok-' + request.ref_letter * 8}
    for path in ('/bundle', '/state', '/results', '/job', '/data'):
        assert seen['folders'][path].startswith('FileNotFoundError'), (path, seen['folders'][path])
    assert 'bundle' not in seen['attacks']['root'] and 'state' not in seen['attacks']['root']
    for name in ('write_src', 'write_in', 'replace_gate'):
        assert not seen[name].startswith('OK'), (name, seen[name])


def one(letter, **options):
    request = Request(letter, **options)
    request.ref_letter = letter
    request.passed = request.wait()
    return request


def fails(letter, text):
    request = one(letter)
    assert request.passed is None and text in request.output, (request.output, logs()[-3000:])
    assert KEY not in request.output
    eventually('cleaned after a failure', lambda: not left_behind(1, 2, 3, 4))


def test_local():
    # The add-on's own network: nothing private, nothing but the needed port, no way in.
    gateway = sh('docker', 'network', 'inspect', 'bridge', '--format', '{{(index .IPAM.Config 0).Gateway}}').stdout.strip()
    code = ('import http.server as h, socketserver\nclass S(socketserver.ThreadingTCPServer): allow_reuse_address = daemon_threads = True\n'
            f'S(("{gateway}", 443), h.SimpleHTTPRequestHandler).serve_forever()')  # some runners use 443 on another address
    trace = root / 'listener.log'
    with trace.open('w') as output:
        listener = subprocess.Popen(['sudo', sys.executable, '-c', code], stdout=output, stderr=output)
    try:
        eventually('the listener on the host', lambda: sh('curl', '-s', '-o', '/dev/null', '--max-time', '5', f'http://{gateway}:443/', check=False).returncode == 0, 30)
    except AssertionError:
        print(f'listener: exit {listener.poll()}\n{trace.read_text()}\n{sh("sudo", "ss", "-ltnp").stdout}')
        raise
    assert inside('curl', '-s', '--max-time', '5', f'http://{gateway}:443/', check=False).returncode != 0, 'the add-on can reach the host'
    assert inside('curl', '-s', '--max-time', '5', 'http://example.com/', check=False).returncode != 0, 'port 80 is open'
    assert inside('curl', '-s', '-o', '/dev/null', '--max-time', '15', 'https://github.com/', check=False).returncode == 0
    sh('sudo', 'kill', str(listener.pid), check=False)
    print('PASS the add-on reaches GitHub and nothing private')

    first = one('a')
    assert first.passed is True, first.output + logs()[-4000:]
    check_results(first)
    eventually('cleaned', lambda: not left_behind(1))
    print('PASS both sandboxes hold, the gate too, and nothing is left behind')
    live = [line for line in first.output.splitlines() if line.startswith('  | ')]
    assert live == ['  |   [PASS] first ***', '  |   [PASS] : :warning: :hidden # #[error]x?[31m', '  |   [FAIL] last'], live
    print('PASS the tests\' result lines come through live, without commands, secrets or linked files')
    assert one('3').passed is False
    print('PASS failing tests come back as not passed, with their results')

    with concurrent.futures.ThreadPoolExecutor() as pool:
        began = time.monotonic()
        runs = [pool.submit(one, 'b') for _ in range(5)]
        eventually('four at once', lambda: logs().count('running the tests') == 6, 60)
        # Their results are 25 s away, their first lines are not.
        eventually('lines while they run', lambda: inside('sh', '-c', 'grep -l FAIL /test/box-*/live.json | wc -l').stdout.strip() == '6', 15)
        time.sleep(5)
        assert logs().count('running the tests') == 6 and sorted(inside('ls', '/data/slots').stdout.split()) == ['1', '2', '3', '4']
        done = [run.result(timeout=180) for run in runs]
        assert all(request.passed for request in done), logs()[-4000:]
        assert all(request.report['attacks']['processes'] < 15 for request in done)
        starts = sorted(request.report['started'] for request in done)
        assert starts[3] - starts[0] < 20 < starts[4] - starts[0], starts
        print(f'PASS four at once and the fifth after them, {time.monotonic() - began:.0f} s for all five')
    eventually('all cleaned', lambda: not left_behind(1, 2, 3, 4))

    for letter, text in (('e', 'ended early'), ('c', 'starting the hub took longer'), ('d', 'starting the hub took longer'), ('f', 'unexpected shape'),
                         ('6', 'fetching the revision ended early'), ('7', 'left more than 200 files'),
                         ('0', 'the hub stopped during the tests'), ('1', 'over its memory limit'), ('4', 'running the tests took longer')):
        fails(letter, text)
    assert logs().count('fetching the revision ended early (code 1); trying again') == 1, logs()[-3000:]
    print('PASS early exits, crashes, timeouts, planted links and unmapped memory end the run cleanly')
    linked = one('5')
    assert linked.passed is False and linked.report == {'missing': ['live.log']}, linked.output + str(getattr(linked, 'report', None))
    print('PASS links among the results are left out')

    with concurrent.futures.ThreadPoolExecutor() as pool:
        hoarder = pool.submit(one, '2')
        time.sleep(1)
        neighbour = pool.submit(one, 'b')
        assert 'over its disk limit' in hoarder.result(timeout=180).output, logs()[-3000:]
        assert neighbour.result(timeout=180).passed is True
    print('PASS a deleted but open file counts, and only that run ends')

    before = logs().count('starting the hub')
    Request('a', key='wrong-key-' + 'w' * 40)
    replay = one('a')
    replay.client('finish')
    # The same pointer under a new name and a new time, and one from yesterday.
    refs.append(f'{int(time.time())}-{replay.ref[11:]}')
    refs.append(f'{int(time.time()) - 90000}-{replay.ref[11:]}')
    refs.append('not-a-request')
    publish()
    eventually('the forged request is refused', lambda: 'was not sealed with this key' in logs())
    time.sleep(8)
    assert logs().count('starting the hub') == before + 1, logs()[-3000:]
    copied = Request('4')  # a copied pointer whose mailbox still answers is refused by its id
    eventually('running', lambda: logs().count('starting the hub') == before + 2)
    refs.append(f'{int(time.time()) + 1}-{copied.ref[11:]}')
    publish()
    eventually('the copy is refused', lambda: 'it was already used' in logs())
    copied.vanish()
    eventually('a silent mailbox ends its run', lambda: 'the requesting job ended' in logs() and not left_behind(1), 90)
    print('PASS forged, copied, stale and replayed requests start nothing, and a cancelled job ends its run')

    # The internet goes away: nothing answers, and nobody says that the mailbox is gone. SILENT_SECONDS is 30 here.
    cut = Request('b')
    eventually('its tests run', lambda: logs().rstrip().endswith('running the tests'))
    server = inside('cat', f'{cut.box}/server.pid').stdout
    inside('kill', '-STOP', server)
    eventually('its tests end meanwhile', lambda: 'tests ended' in logs()[-300:], 60)
    time.sleep(40)
    inside('kill', '-CONT', server)
    assert cut.wait() is True, cut.output + logs()[-3000:]
    print('PASS a run survives an outage longer than the silence that ends it, and delivers its results afterwards')

    # The add-on goes away: the job notices, gives up, and the run ends when the add-on is back.
    lost = Request('4')
    eventually('its tests run', lambda: logs().rstrip().endswith('running the tests'))
    broker = inside('pgrep', '-f', 'runner/main.py').stdout.split()[0]
    inside('kill', '-STOP', broker)
    assert lost.wait(minutes=0.5) is None and 'No results' in lost.output, lost.output
    lost.client('finish')
    inside('kill', '-CONT', broker)
    eventually('ended after the job gave up', lambda: not left_behind(1), 90)
    print('PASS a job whose add-on stays silent gives up in the end, and leaves nothing running')

    stopped = Request('4')
    eventually('running', lambda: left_behind(1))
    time.sleep(6)
    began = time.monotonic()
    sh('docker', 'stop', '-t', '90', NAME)
    assert time.monotonic() - began < 80
    assert sh('sudo', 'ls', str(root / 'data/slots')).stdout.split() == []
    sh('docker', 'start', NAME)
    sh('docker', 'exec', '-d', NAME, 'python3', '/test/fake_git.py')
    eventually('broker ready again', lambda: logs().count('ready: 4 hubs') == 2, 40)
    Request('4')
    eventually('running', lambda: left_behind(1))
    time.sleep(6)
    sh('docker', 'kill', NAME)
    assert sh('sudo', 'ls', str(root / 'data/slots')).stdout.split() == ['1']
    sh('docker', 'start', NAME)
    eventually('broker ready after a kill', lambda: logs().count('ready: 4 hubs') == 3, 40)
    assert inside('ls', '/data/slots').stdout.split() == []
    print('PASS a stop ends every run, and a start clears what a kill left')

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
    assert one('a').passed is True, logs()[-3000:]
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
    for number in range(4):  # a new tunnel each time, so a slow one cannot hide behind a lucky one
        began = time.monotonic()
        request = one('a')
        assert request.passed is True, request.output + logs()[-3000:]
        check_results(request)
        request.client('finish')
        eventually('cleaned', lambda: not left_behind(1))
        print(f'PASS run {number + 1} through a real tunnel, {time.monotonic() - began:.0f} s')

    # A power cut in the middle of a run: the job waits, hears that the run is lost, and asks again.
    request = Request('b')
    eventually('its tests run', lambda: logs().rstrip().endswith('running the tests'), 90)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        waiting = pool.submit(request.wait, minutes=8, restarts=1)
        sh('docker', 'kill', NAME)
        time.sleep(5)
        sh('docker', 'start', NAME)
        sh('docker', 'exec', '-d', NAME, 'python3', '/test/fake_git.py')

        def asked_again():
            name = sh('sudo', 'cat', str(request.host_box / 'ref')).stdout
            return name != request.ref and name
        refs.append(eventually('asked again', asked_again, 120))
        publish()
        assert waiting.result(timeout=400) is True, request.output + logs()[-3000:]
    assert 'the add-on was restarted' in request.output, request.output
    print('PASS a run lost to a power cut is started again on the add-on')


def main():
    for name in ('data', 'config', 'share/toy', 'test'):
        (root / name).mkdir(parents=True)
    shutil.copytree(HERE / 'bundle', root / 'share/toy', dirs_exist_ok=True)
    shutil.copy(HERE / 'fake_git.py', root / 'test')
    shutil.copytree(REPO / 'client', root / 'test/client')
    for name in ('envelope.py', 'tunnel.py'):
        shutil.copy(REPO / 'ha_ci_runner/runner' / name, root / 'test/client')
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
