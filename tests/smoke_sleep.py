"""Instances that sleep and wake, one that needs another, and the shared network. Run as the add-on runs on
Home Assistant: with its own AppArmor profile. Takes about four minutes, most of it waiting for sleep."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

NAME = 'sandbox-sleep-test'
root = Path(tempfile.mkdtemp())
OPTIONS = {'instances': 4, 'allowed_hosts': [], 'bundle_dir': '/share/main', 'idle_minutes': 1, 'ready_path': '/ready', 'shared_network': [1, 2],
           'instance_profiles': [{'instance': 3, 'profile': 'front', 'needs': 4}]}


def sh(*argv, check=True):
    return subprocess.run(argv, check=check, text=True, capture_output=True).stdout


def ask(number, path='/', data=None, headers={}):
    """(status, body); 0 when there was no HTTP answer."""
    try:
        with urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{18079 + number}{path}', data=data, headers=headers), timeout=20) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()
    except OSError as error:
        return 0, repr(error)


def running():
    """Which instances' applications run now, by their port's own network namespace."""
    out = sh('docker', 'exec', NAME, 'sh', '-c', 'for p in $(pgrep -f launcher/server.py); do tr "\\0" "\\n" < /proc/$p/environ | grep ^INSTANCE=; done; true')
    return sorted({int(line.split('=')[1]) for line in out.split()})


def up(number, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        status, body = ask(number)
        if status == 200:
            return json.loads(body)
        assert status == 503, (number, status, body)
        time.sleep(1)
    raise AssertionError(f'instance {number} did not come up')


def eventually(what, check, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(1)
    raise AssertionError(what + ': not seen')


def test():
    eventually('listening', lambda: 'sleep after 1 minutes' in sh('docker', 'logs', NAME), 30)
    assert running() == []
    status, _ = ask(1, headers={'Upgrade': 'websocket', 'Connection': 'Upgrade'})
    time.sleep(2)
    assert status == 503 and running() == [], 'a web socket retry woke an instance'
    status, body = ask(1, headers={'Accept': 'text/html,*/*'})
    assert status == 503 and 'http-equiv="refresh"' in body, body
    status, body = ask(2, data=b'x' * 200000, headers={'Content-Type': 'application/json'})
    assert status == 503 and 'try again' in json.loads(body)['error'], body
    began = time.monotonic()
    first, second = up(1), up(2)
    assert first['starts'] == second['starts'] == 1 and running() == [1, 2]
    print(f'PASS nothing runs until it is used; up after {time.monotonic() - began:.0f} s')

    eventually('ready.sh', lambda: json.loads(ask(1)[1])['ready_ran'] == 'start 1', 10)
    assert json.loads(ask(1, '/reach?http://10.99.0.12:9000/')[1])['reach'] == 200
    assert json.loads(ask(2, '/reach?http://10.99.0.11:9000/')[1])['reach'] == 200
    powers = json.loads(ask(1, '/powers')[1])
    assert not any(powers.values()), powers
    print('PASS the application has its own user and no way into the add-on, the share or another instance')
    host = sh('docker', 'inspect', '-f', '{{.NetworkSettings.Networks.bridge.IPAddress}} {{.NetworkSettings.Networks.bridge.Gateway}}', NAME).split()
    for address in (f'http://{host[0]}:8080/', f'http://{host[1]}:18080/', 'http://1.1.1.1/', 'http://10.99.0.254/'):
        assert json.loads(ask(1, '/reach?' + address)[1])['reach'] != 200, address
    print('PASS the shared network joins its instances and leads nowhere else')

    ask(3)
    up(3)
    assert running() == [1, 2, 3, 4]
    assert json.loads(ask(4, '/reach?http://10.99.0.11:9000/')[1])['reach'] != 200, 'an instance outside the shared network reached it'
    print('PASS an instance wakes the one it needs')

    ask(4, '/exit')
    eventually('gone', lambda: 4 not in running(), 10)
    again = up(4)
    assert again['starts'] == 2 and again['closed'] is False, again
    print('PASS an application that ends by itself is started by its next use')

    stop = threading.Event()

    def use():
        while not stop.wait(10):
            ask(2)
    threading.Thread(target=use, daemon=True).start()
    eventually('the unused ones asleep', lambda: running() == [2], 150)
    time.sleep(3)
    leftovers = sh('docker', 'exec', NAME, 'sh', '-c', 'pgrep -fc "ingress-1.sock|ingress-3.sock|ingress-4.sock"; true').strip()
    assert leftovers == '0' or leftovers == '1', leftovers       # pgrep's own shell matches
    woken = up(1)
    assert woken['starts'] == 2 and woken['closed'] is True, woken
    eventually('ready.sh again', lambda: json.loads(ask(1)[1])['ready_ran'] == 'start 2', 10)
    assert json.loads(ask(1, '/reach?http://10.99.0.12:9000/')[1])['reach'] == 200
    assert json.loads(ask(2, '/reach?http://10.99.0.11:9000/')[1])['reach'] == 200
    stop.set()
    print('PASS unused instances close their files and sleep, a used one stays, and the shared network is back after waking')

    status, _ = ask(3, headers={'Upgrade': 'h2c', 'Connection': 'Upgrade, HTTP2-Settings'})
    assert status == 503
    up(3)
    print('PASS a client that offers HTTP/2 wakes an instance too')

    # Stopped while one instance is closing its files, with a client that keeps asking.
    for marker in sh('sudo', 'find', str(root / 'data'), '-name', 'closed').split():
        sh('sudo', 'rm', marker)
    first = sh('docker', 'exec', NAME, 'cat', '/run/sb/pid-1').strip()
    pressing = threading.Event()

    def press():
        while not pressing.wait(0.2):
            ask(1)
    threading.Thread(target=press, daemon=True).start()
    sh('docker', 'exec', NAME, 'kill', '-TERM', first)
    began = time.monotonic()
    sh('docker', 'stop', '-t', '60', NAME)
    pressing.set()
    took, text = time.monotonic() - began, sh('docker', 'logs', NAME)
    closed = sh('sudo', 'find', str(root / 'data'), '-name', 'closed').split()
    assert took < 30 and 'All instances stopped' in text and len(closed) == 4, (took, closed, text[-1500:])
    print('PASS a stop lets every instance close its files')


def main():
    (root / 'share/main').mkdir(parents=True)
    (root / 'data').mkdir()
    shutil.copytree('tests/fixtures/launcher', root / 'share/main/launcher')
    (root / 'share/main/app.jar').write_text('one')
    (root / 'data/options.json').write_text(json.dumps(OPTIONS))
    ports = [part for number in range(1, 5) for part in ('-p', f'127.0.0.1:{18079 + number}:{8079 + number}')]
    sh('docker', 'run', '-d', '--init', '--name', NAME, '--cap-add', 'SYS_ADMIN', '--cap-add', 'NET_ADMIN', '--security-opt', 'apparmor=ha_ci_sandbox',
       '--security-opt', 'seccomp=unconfined', '-v', f'{root}/data:/data', '-v', f'{root}/share:/share:ro', *ports, 'sandbox-profile-test')
    try:
        test()
    except BaseException:
        print(subprocess.run(['docker', 'logs', NAME], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout[-6000:])
        raise
    finally:
        sh('docker', 'rm', '-f', NAME, check=False)
        sh('sudo', 'rm', '-rf', str(root), check=False)


if __name__ == '__main__':
    main()
