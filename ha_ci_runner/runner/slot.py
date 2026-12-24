"""One request, from an empty folder to an empty folder."""
import base64
import datetime
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time

import sandbox
from tunnel import call

DATA = Path('/data/slots')
EGRESS = Path('/run/egress')
SLOT_DISK_MB = 256 if os.environ.get('RUNNER_TEST_GIT') else 6144
STEADY = 20
TEST = bool(os.environ.get('RUNNER_TEST_LOCAL'))  # the add-on cannot set this; only the repository's tests do
ORIGIN = re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com')
MAILBOX = re.compile(r'http://127\.0\.0\.1:\d+' if TEST else ORIGIN.pattern)
CLOUDFLARED = os.environ.get('RUNNER_TEST_CLOUDFLARED', '/usr/local/bin/cloudflared') if TEST else '/usr/local/bin/cloudflared'


class RunFailed(Exception):
    """Its text is shown to the requesting workflow, so it never carries output from inside the slot."""


class Cancelled(Exception):
    pass


def read_untrusted(folder, name, owner, limit=64 * 1024):
    """A regular file the slot wrote, without following a link it may have left there. None when absent."""
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except OSError:
            return None
        with os.fdopen(handle, 'rb') as stream:
            status = os.fstat(stream.fileno())
            if not stat.S_ISREG(status.st_mode) or status.st_uid != owner or status.st_nlink != 1:
                return None
            return stream.read(limit)
    finally:
        os.close(directory)


def real_folder(root, names):
    """root/names..., refusing links: the fetched job is not trusted, and a mount would follow them."""
    path = Path(root)
    for name in names:
        path = path / name
        if not path.exists() or not stat.S_ISDIR(os.lstat(path).st_mode):
            raise RunFailed('the fetched revision has an unexpected shape')
    return path


def free_disk_gb():
    """Free space where the slots write. It also notices files that were deleted but are still open."""
    status = os.statvfs(DATA)
    if status.f_files and status.f_favail < 200000:  # out of inodes is out of space
        return 0
    return status.f_bavail * status.f_frsize // 1024 ** 3


def encrypt_for(public_key, payload):
    """RSA-OAEP wraps a fresh key; the session JSON is AES-256-CBC (openssl enc -pbkdf2) under it."""
    with tempfile.TemporaryDirectory(prefix='session-', dir='/run') as directory:
        host = Path(directory)
        (host / 'key.pem').write_bytes(public_key)
        (host / 'session.key').write_text(secrets.token_hex(32))
        (host / 'session.json').write_text(json.dumps(payload, separators=(',', ':')))
        run = lambda *argv: subprocess.run(['openssl', *argv], check=True, capture_output=True, cwd=host, timeout=30).stdout
        return {'session.key.enc': base64.b64encode(run('pkeyutl', '-encrypt', '-pubin', '-inkey', 'key.pem', '-pkeyopt',
                                                       'rsa_padding_mode:oaep', '-in', 'session.key')).decode(),
                'session.json.enc': base64.b64encode(run('enc', '-aes-256-cbc', '-pbkdf2', '-pass', 'file:session.key',
                                                        '-in', 'session.json')).decode()}


class SlotRun(threading.Thread):
    def __init__(self, number, request, broker):
        super().__init__(name=f'slot-{number}', daemon=True)
        self.number, self.request, self.broker = number, request, broker
        self.folder = DATA / str(number)
        self.log = broker.logger(f'hub {number}')
        self.children, self.origin, self.tunnel_lost, self.over = [], None, False, threading.Event()
        self.outcome = 'failed'
        self.stopping = threading.Event()

    # ---- checks that apply during every phase ---------------------------------------------------
    def check(self):
        if self.stopping.is_set() or self.broker.stopping.is_set():
            raise Cancelled('the add-on is stopping')
        if sandbox.out_of_memory(self.number):
            raise RunFailed('the hub went over its memory limit')
        # The last line of defence for the whole system, so it ends every slot.
        if free_disk_gb() < self.broker.options['min_free_disk_gb']:
            raise RunFailed('the disk is close to full')
        if time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + 20
            if self.broker.consumer_finished(self.request):
                raise Cancelled('the workflow run ended')
            if sandbox.written_mb(self.number) > SLOT_DISK_MB:
                raise RunFailed('the hub went over its disk limit')

    def wait_for(self, seconds, what, ready, process):
        deadline = time.monotonic() + seconds
        while True:
            self.check()
            result = ready()
            if result:
                return result
            if process is not None and process.poll() is not None:
                raise RunFailed(f'{what} ended early (code {process.returncode})')
            if time.monotonic() >= deadline:
                raise RunFailed(f'{what} took longer than {seconds} seconds')
            time.sleep(1)

    # ---- phases ---------------------------------------------------------------------------------
    def make_folder(self):
        if not sandbox.purge(self.number, self.folder):
            raise RunFailed('the previous run could not be cleaned up')
        sandbox.make_cgroup(self.number, self.broker.options['slot_memory_mb'])
        self.folder.mkdir(parents=True, mode=0o755)
        uid, gate = sandbox.app_uid(self.number), sandbox.gate_uid(self.number)
        for name in ('job', 'work', 'tmp'):
            (self.folder / name).mkdir(mode=0o700)
            os.chown(self.folder / name, uid, uid)
        # New files get the gate's group, so the gate can reach a socket the application opens to its group.
        results = self.folder / 'results'
        results.mkdir()
        os.chown(results, uid, gate)
        os.chmod(results, 0o2750)
        (self.folder / 'in').mkdir(mode=0o755)
        fields = ('revision', 'source_repository', 'kind', 'parameters')
        (self.folder / 'in/request.json').write_text(json.dumps({name: self.request[name] for name in fields}))
        os.chmod(self.folder / 'in/request.json', 0o444)

    def run_phase(self, phase, hosts, writable_job):
        manifest, folder = self.broker.manifest, self.folder
        etc = folder / f'etc-{phase}'
        sandbox.write_etc(etc, self.number, manifest['hostname'], [] if hosts else manifest['loopback_hosts'], hosts)
        binds = [(self.broker.bundle, '/bundle', False), (folder / 'in', '/in', False), (folder / 'job', '/job', writable_job),
                 (folder / 'work', '/work', True), (folder / 'tmp', '/tmp', True), (folder / 'results', '/results', True),
                 (self.broker.state, '/state', False)]
        if phase == 'start':
            roots = {'bundle': self.broker.bundle, 'state': self.broker.state, 'job': folder / 'job'}
            for target, source in manifest['mounts'].items():
                top, *rest = source.split('/')
                binds.append((real_folder(roots[top], rest), target, False))
        egress = ' '.join(f'127.0.0.{11 + index}={EGRESS}/{name}.sock' for index, name in enumerate(hosts))
        log = (folder / f'{phase}.log').open('wb')
        process = sandbox.start(self.number, log, egress=egress, etc=etc, binds=binds, environment=manifest['environment'],
                                hostname=manifest['hostname'], argv=[f'/bundle/{phase}'])
        log.close()
        self.children.append(process)
        return process

    def prepare(self):
        process = self.run_phase('prepare', self.broker.manifest['prepare_hosts'], True)
        self.wait_for(self.broker.manifest['prepare_timeout'], 'fetching the revision',
                      lambda: process.poll() == 0, process)
        sandbox.stop(process)

    def start_application(self):
        process = self.run_phase('start', [], False)
        uid = sandbox.app_uid(self.number)
        raw = self.wait_for(self.broker.manifest['start_timeout'], 'starting the hub',
                            lambda: read_untrusted(self.folder / 'results', 'session.json', uid), process)
        try:
            session = json.loads(raw)
            socket_name, prefix, fields = session['socket'], session['prefix'], session['session']
            valid = (re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,60}', socket_name) and re.fullmatch(r'/([A-Za-z0-9_-]{1,40}/){1,6}', prefix)
                     and isinstance(fields, dict) and len(fields) <= 20
                     and all(re.fullmatch(r'[a-z_]{1,40}', key) and (value is None or isinstance(value, (str, int)) and len(str(value)) <= 1000)
                             for key, value in fields.items()))
        except (ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            raise RunFailed('the hub reported an unusable session')
        return process, socket_name, prefix, fields

    def helper(self, uid, argv, output):
        """A process of the add-on that belongs to this run: its own user, and the slot's limits."""
        join = f'echo $$ > {sandbox.CGROUPS}/slot{self.number}/cgroup.procs && exec "$@"'
        process = subprocess.Popen(['sh', '-c', join, 'sh', 'setpriv', '--reuid', str(uid), '--regid', str(uid), '--clear-groups', '--no-new-privs',
                                    '--bounding-set=-all', '--inh-caps=-all', '--ambient-caps=-all', '--', *argv], stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
                                   env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/nonexistent', 'LANG': 'C.UTF-8'})
        self.children.append(process)
        return process

    def open_gate(self):
        """The gate passes nothing until the application is ready, so the tunnel can be opened first."""
        self.nonce = secrets.token_hex(12)
        self.helper(sandbox.gate_uid(self.number), ['python3', '-I', str(sandbox.HERE / 'gate.py'), str(18100 + self.number),
                                                    str(self.folder / 'gate.json'), self.nonce], subprocess.DEVNULL)

    def open_tunnel(self, attempt):
        log = self.folder / f'tunnel{attempt}.log'
        with log.open('wb') as output:
            return log, self.helper(sandbox.TUNNEL_UID + self.number, [CLOUDFLARED, 'tunnel', '--no-autoupdate', '--config', '/dev/null',
                                                                       '--url', f'http://127.0.0.1:{18100 + self.number}'], output)

    def answered(self, origin):
        try:
            return call(origin + '/', timeout=10)[1].get('X-Runner-Gate') == self.nonce
        except OSError:
            return False

    def watch_tunnel(self):
        """Runs beside the start of the application, because a new tunnel needs a while: it can take minutes to
        come up, and then some of Cloudflare's servers know it and others do not. It counts as up after
        STEADY good answers in a row. One that does not come up is replaced, twice at most."""
        for attempt in (1, 2, 3):
            log, process = self.open_tunnel(attempt)
            origin, good, began = None, 0, time.monotonic()
            while not self.over.wait(1) and process.poll() is None and time.monotonic() - began < (240 if origin else 45):
                if origin is None:
                    found = (MAILBOX if TEST else ORIGIN).search(log.read_text(errors='replace'))
                    if found:
                        origin = found.group()
                        began = time.monotonic()
                    continue
                good = good + 1 if self.answered(origin) else 0
                if good >= STEADY:
                    self.origin = origin
                    while not self.over.wait(1):
                        if process.poll() is not None:
                            self.tunnel_lost = True
                            return
                    return
            if self.over.is_set():
                return
            self.log(f'tunnel {attempt} did not come up')
            sandbox.stop(process, grace=5)
        self.tunnel_lost = True

    def settled_tunnel(self, process):
        def ready():
            if self.tunnel_lost:
                raise RunFailed('no temporary tunnel could be opened')
            return self.origin
        return self.wait_for(900, 'opening the tunnel', ready, process)

    # ---- the run --------------------------------------------------------------------------------
    def run(self):
        started = time.monotonic()
        self.next_check = 0.0
        try:
            self.broker.tell(self.request, state='starting')
            self.make_folder()
            self.open_gate()
            threading.Thread(target=self.watch_tunnel, name=f'tunnel-{self.number}', daemon=True).start()
            self.prepare()
            self.log(f'revision fetched after {time.monotonic() - started:.0f} s; starting the hub')
            application, socket_name, prefix, fields = self.start_application()
            self.log(f'hub ready after {time.monotonic() - started:.0f} s')
            (self.folder / 'gate.tmp').write_text(json.dumps([str(self.folder / 'results' / socket_name), prefix]))
            (self.folder / 'gate.tmp').replace(self.folder / 'gate.json')
            origin = self.settled_tunnel(application)
            hold = self.broker.options['max_hold_minutes'] * 60
            expires = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=hold)
            session = {**fields, self.broker.manifest['url_field']: origin, 'schema_version': 2, 'kind': self.request['kind'],
                       'password': secrets.token_urlsafe(24), 'revision': self.request['revision'],
                       'expires_at': expires.isoformat(timespec='seconds')}
            files = encrypt_for(self.request['public_key'].encode(), session)
            if not self.broker.tell(self.request, state='ready', files=files):
                raise RunFailed('the session could not be delivered')
            self.log(f'session delivered after {time.monotonic() - started:.0f} s')
            deadline = time.monotonic() + hold
            while time.monotonic() < deadline:
                self.check()
                if application.poll() is not None:
                    raise RunFailed('the hub stopped during the run')
                if self.tunnel_lost:
                    raise RunFailed('the tunnel stopped during the run')
                time.sleep(2)
            self.log('the longest hold time was reached')
        except Cancelled as reason:
            self.outcome = 'done'
            self.log(f'ending: {reason}')
        except RunFailed as reason:
            self.log(f'failed: {reason}')
            self.broker.tell(self.request, state='failed', reason=str(reason))
        except Exception as error:  # the slot must always reach its cleanup
            self.log(f'failed: internal {type(error).__name__}')
            self.broker.tell(self.request, state='failed', reason='internal error in the add-on')
        finally:
            self.finish(started)

    def finish(self, started):
        self.over.set()
        time.sleep(1.5)  # the tunnel's watcher starts nothing after this
        for process in reversed(self.children):
            sandbox.stop(process, grace=5)
        try:
            self.keep_evidence()
        except Exception as error:
            self.log(f'logs could not be kept ({type(error).__name__})')
        peak = sandbox.peak_memory_mb(self.number)
        clean = sandbox.purge(self.number, self.folder)
        self.log(f'{"cleaned up" if clean else "NOT CLEAN: this hub stays out of use"} after {time.monotonic() - started:.0f} s '
                 f'(peak memory {peak} MB)')
        self.broker.finished(self, clean)

    def keep_evidence(self):
        """The slot's own logs, for the owner only. They can hold tokens of this hub, which is gone by now."""
        keep = self.broker.options['keep_evidence']
        root = self.broker.evidence
        if keep:
            target = root / f'{datetime.datetime.now():%Y%m%d-%H%M%S}-hub{self.number}-{re.sub(r"[^A-Za-z0-9]+", "_", self.request["consumer"])}'
            target.mkdir(parents=True)
            for name in ('prepare.log', 'start.log', 'tunnel1.log', 'tunnel2.log', 'tunnel3.log'):
                source = self.folder / name
                if source.is_file() and not source.is_symlink():
                    with source.open('rb') as stream:
                        (target / name).write_bytes(stream.read(5 * 1024 * 1024))
            results = self.folder / 'results'
            for name in sorted(os.listdir(results) if results.is_dir() else [])[:60]:
                if re.fullmatch(r'[A-Za-z0-9._-]{1,80}\.(log|txt|json)', name) and name != 'session.json':
                    data = read_untrusted(results, name, sandbox.app_uid(self.number), 5 * 1024 * 1024)
                    if data:
                        (target / name).write_bytes(data)
        if root.is_dir():
            for old in sorted(entry for entry in root.iterdir() if entry.is_dir())[:-keep or None]:
                shutil.rmtree(old, ignore_errors=True)
