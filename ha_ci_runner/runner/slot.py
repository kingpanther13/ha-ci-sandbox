"""One request, from an empty folder to an empty folder."""
import base64
import datetime
import gzip
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time
import traceback

import envelope
import sandbox

DATA = Path('/data/slots')
MAX_REPORT = 16 * 1024 * 1024
MAX_FILES = 200
MAX_LIVE_LINES = 5000
LOGS = ('prepare.log', 'start.log', 'gate.log', 'tests.log', 'report.log')
OUTAGE_SECONDS = 3600
EGRESS = Path('/run/egress')
SLOT_DISK_MB = 256 if os.environ.get('RUNNER_TEST_GIT') else 6144
TEST = bool(os.environ.get('RUNNER_TEST_LOCAL'))  # the add-on cannot set this; only the repository's tests do
MAILBOX = re.compile(r'http://127\.0\.0\.1:\d+' if TEST else r'https://[a-z0-9-]+\.trycloudflare\.com')


class RunFailed(Exception):
    """Its text is shown to the requesting workflow, so it never carries output from inside the slot."""


class LimitReached(RunFailed):
    pass


class Cancelled(Exception):
    pass


def read_untrusted(folder, name, owner, limit=64 * 1024, start=0):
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
            stream.seek(start)
            return stream.read(limit)
    finally:
        os.close(directory)


def some_names(folder, count):
    """At most count names of a folder that the slot filled, without reading the rest."""
    with os.scandir(folder) as entries:
        return sorted(entry.name for entry in itertools.islice(entries, count))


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


class Live:
    """The tests' result lines, passed on while they run: only what the bundle's pattern matches of a line,
    without the session's values. What was not delivered is sent again with the next lines."""
    def __init__(self, folder, owner, manifest, secrets):
        self.folder, self.owner, self.secrets = folder, owner, secrets
        self.pattern = re.compile(manifest['live_pattern']) if manifest['live_pattern'] else None
        self.offsets = {name: 0 for name in manifest['live_files']}
        self.sent, self.waiting, self.next, self.full = 0, [], 0.0, False

    def collect(self):
        for name in self.offsets:
            for _ in range(20):  # 5 MB at a time at most
                data = read_untrusted(self.folder, name, self.owner, 256 * 1024, self.offsets[name]) or b''
                complete = data[:data.rfind(b'\n') + 1]
                if not complete and len(data) == 256 * 1024:
                    complete = data  # one endless line: skip it
                if not complete:
                    break
                self.offsets[name] += len(complete)
                for line in complete.decode('utf-8', 'replace').splitlines():
                    for value in self.secrets:
                        line = line.replace(value, '***')
                    found = self.pattern.match(line[:300])
                    if found and self.sent + len(self.waiting) < MAX_LIVE_LINES:
                        self.waiting.append(found.group())
                    elif found and not self.full:
                        self.full = True
                        self.waiting.append(f'(further lines are not shown here; the first {MAX_LIVE_LINES} are)')

    def send(self, tell, last=False):
        """True when lines were delivered and more are waiting."""
        if self.pattern is None or time.monotonic() < self.next and not last:
            return False
        self.next = time.monotonic() + 5
        self.collect()
        lines = self.waiting[:500]
        if lines and tell(lines=lines, first=self.sent):
            self.sent += len(lines)
            del self.waiting[:len(lines)]
            return bool(self.waiting)
        return False


class SlotRun(threading.Thread):
    def __init__(self, number, request, broker):
        super().__init__(name=f'slot-{number}', daemon=True)
        self.number, self.request, self.broker = number, request, broker
        self.folder = DATA / str(number)
        self.log = broker.logger(f'hub {number}')
        self.children = []
        self.app, self.gate, self.tests, self.reporter = sandbox.slot_uids(number)
        self.outcome = 'failed'
        self.stopping = threading.Event()

    # ---- checks that apply during every phase ---------------------------------------------------
    def check(self):
        if self.stopping.is_set() or self.broker.stopping.is_set():
            raise Cancelled('the add-on is stopping')
        if sandbox.out_of_memory(self.number):
            raise LimitReached('the hub went over its memory limit')
        # The last line of defence for the whole system, so it ends every slot.
        if free_disk_gb() < self.broker.options['min_free_disk_gb']:
            raise LimitReached('the disk is close to full')
        if time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + 20
            if self.broker.consumer_finished(self.request):
                raise Cancelled('the requesting job ended')
            if sandbox.written_mb(self.number) > SLOT_DISK_MB:
                raise LimitReached('the hub went over its disk limit')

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
    def own(self, path, uid, gid=None, mode=0o700):
        path.mkdir()
        os.chown(path, uid, uid if gid is None else gid)
        os.chmod(path, mode)

    def make_folder(self):
        if not sandbox.purge(self.number, self.folder):
            raise RunFailed('the previous run could not be cleaned up')
        sandbox.make_cgroup(self.number, self.broker.options['slot_memory_mb'])
        self.folder.mkdir(parents=True, mode=0o755)
        for name in ('job', 'work', 'tmp'):
            self.own(self.folder / name, self.app)
        # New files get the folder's group: the gate can open the application's socket, the tests the gate's.
        self.own(self.folder / 'results', self.app, self.gate, 0o2750)
        self.own(self.folder / 'gate', self.gate, self.tests, 0o2750)
        for name in ('test-work', 'test-tmp', 'out'):
            self.own(self.folder / name, self.tests)
        for name in ('report-work', 'report-tmp', 'report'):
            self.own(self.folder / name, self.reporter)
        for name in ('in', 'test-in'):
            (self.folder / name).mkdir()
            fields = ('revision', 'source_repository', 'kind', 'parameters')
            (self.folder / name / 'request.json').write_text(json.dumps({field: self.request[field] for field in fields}))

    def run_phase(self, phase, uid, argv, binds, hosts=(), loopback=()):
        etc = self.folder / f'etc-{phase}'
        sandbox.write_etc(etc, uid, self.broker.manifest['hostname'], loopback, hosts)
        egress = ' '.join(f'127.0.0.{11 + index}={EGRESS}/{name}.sock' for index, name in enumerate(hosts))
        with (self.folder / f'{phase}.log').open('wb') as log:
            process = sandbox.start(self.number, log, egress=egress, uid=uid, etc=etc, binds=binds, argv=argv,
                                    environment=self.broker.manifest['environment'], hostname=self.broker.manifest['hostname'])
        self.children.append(process)
        return process

    def mounts(self, key):
        roots = {'bundle': self.broker.bundle, 'state': self.broker.state, 'job': self.folder / 'job'}
        for target, source in self.broker.manifest[key].items():
            top, *rest = source.split('/')
            yield real_folder(roots[top], rest), target, False

    def fetch(self):
        """prepare is the one phase that needs the internet, so it is tried again: once in any case, because a short
        drop can be over by the time the fetch gives up, and twice when the internet is still down."""
        for attempt in range(3):
            try:
                return self.prepare()
            except LimitReached:
                raise
            except RunFailed as reason:
                if attempt == 2 or attempt and self.broker.online():
                    raise
                self.log(f'{reason}; trying again')
                self.wait_for(OUTAGE_SECONDS, 'waiting for the internet', self.broker.online, None)
                for process in self.children:
                    sandbox.stop(process)
                shutil.rmtree(self.folder / 'etc-prepare')
                for name in ('job', 'work', 'tmp'):
                    shutil.rmtree(self.folder / name)
                    self.own(self.folder / name, self.app)

    def deliver(self, **message):
        """The results are worth waiting for the internet."""
        deadline, told = time.monotonic() + OUTAGE_SECONDS, False
        while not self.broker.tell(self.request, **message):
            if not told:
                self.log(f'the job cannot be reached; offering it the results for up to {OUTAGE_SECONDS // 60} minutes')
                told = True
            if self.broker.consumer_finished(self.request):
                raise Cancelled('the requesting job ended')
            if time.monotonic() > deadline:
                raise Cancelled('the results could not be delivered')
            if self.broker.stopping.wait(10):
                raise Cancelled('the add-on is stopping')

    def end_processes(self):
        for process in reversed(self.children):
            sandbox.stop(process, grace=5)

    def give_up(self, reason):
        self.end_processes()
        try:
            self.deliver(state='failed', reason=reason)
        except Cancelled as error:
            self.log(f'ending: {error}')
            if self.broker.stopping.is_set():
                return
        self.broker.settle(self.request)

    def prepare(self):
        folder = self.folder
        process = self.run_phase('prepare', self.app, ['/bundle/prepare'], [
            (self.broker.bundle, '/bundle', False), (folder / 'in', '/in', False), (self.broker.state, '/state', False),
            (folder / 'job', '/job', True), (folder / 'work', '/work', True), (folder / 'tmp', '/tmp', True)],
            hosts=self.broker.manifest['prepare_hosts'])
        self.wait_for(self.broker.manifest['prepare_timeout'], 'fetching the revision', lambda: process.poll() == 0, process)
        sandbox.stop(process)

    def start_application(self):
        folder = self.folder
        process = self.run_phase('start', self.app, ['/bundle/start'], [
            (self.broker.bundle, '/bundle', False), (folder / 'in', '/in', False), (self.broker.state, '/state', False),
            (folder / 'job', '/job', False), (folder / 'work', '/work', True), (folder / 'tmp', '/tmp', True),
            (folder / 'results', '/results', True), *self.mounts('mounts')], loopback=self.broker.manifest['loopback_hosts'])
        raw = self.wait_for(self.broker.manifest['start_timeout'], 'starting the hub',
                            lambda: read_untrusted(folder / 'results', 'session.json', self.app), process)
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
        (folder / 'test-in/session.json').write_text(json.dumps(fields))
        self.live = Live(folder / 'out', self.tests, self.broker.manifest, [value for value in fields.values() if isinstance(value, str) and len(value) >= 8])
        self.open_gate(folder / 'results' / socket_name, prefix)
        return process

    def open_gate(self, application, prefix):
        """The gate runs with the slot's limits and a user of its own, in the add-on's file system."""
        listen = self.folder / 'gate/app.sock'
        join = f'echo $$ > {sandbox.CGROUPS}/slot{self.number}/cgroup.procs && exec "$@"'
        log = (self.folder / 'gate.log').open('wb')
        process = self.gatekeeper = subprocess.Popen(['sh', '-c', join, 'sh', 'setpriv', '--reuid', str(self.gate), '--regid', str(self.gate), '--clear-groups',
                                    '--no-new-privs', '--bounding-set=-all', '--inh-caps=-all', '--ambient-caps=-all', '--',
                                    'python3', '-I', str(sandbox.HERE / 'gate.py'), str(listen), str(application), prefix, str(self.app)],
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                   env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/nonexistent', 'LANG': 'C.UTF-8'})
        log.close()
        self.children.append(process)
        self.wait_for(20, 'opening the gate', listen.is_socket, process)

    def run_tests(self, application):
        """The requester's own test code, so it gets the least: no network, no bundle, no state, only the fetched
        folders the bundle names, the session and the gate's socket."""
        folder = self.folder
        process = self.run_phase('tests', self.tests, ['/runner/run'], [
            (self.broker.bundle / 'test', '/runner', False), (folder / 'test-in', '/in', False), (folder / 'gate', '/app', False),
            (folder / 'test-work', '/work', True), (folder / 'test-tmp', '/tmp', True), (folder / 'out', '/out', True), *self.mounts('test_mounts')],
            loopback=self.broker.manifest['test_hosts'])

        def tell(**progress):
            return self.broker.tell(self.request, attempts=1, timeout=10, state='testing', **progress)

        def ended():
            if application.poll() is not None:
                self.check()  # says so when a limit was the reason
                raise RunFailed('the hub stopped during the tests')
            if self.gatekeeper.poll() is not None:
                self.check()
                raise RunFailed('the gate stopped during the tests')
            self.live.send(tell)
            return process.poll() is not None
        self.wait_for(self.broker.manifest['test_timeout'], 'running the tests', ended, None)
        while self.live.send(tell, last=True):
            self.check()
        self.log(f'the tests ended with code {process.returncode}')
        (folder / 'test-in/tests.json').write_text(json.dumps({'exit_code': process.returncode}))
        sandbox.stop(process)

    def report(self):
        """The bundle's own report script turns what the tests wrote into the files that go back. It gets copies,
        because a link among the originals could make it read the bundle or the state into the report."""
        folder = self.folder
        (folder / 'collected').mkdir()
        names = some_names(folder / 'out', MAX_FILES + 1)
        if len(names) > MAX_FILES:
            raise RunFailed(f'the tests left more than {MAX_FILES} files')  # leaving some out could hide a failure
        total = 0
        for name in names:
            self.check()
            data = read_untrusted(folder / 'out', name, self.tests, MAX_REPORT + 1)
            if data is None or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,60}', name):
                self.log('one of the tests\' results is not a plain file with a plain name; left out')
                continue
            if len(data) > MAX_REPORT:
                raise RunFailed(f'a file the tests left is larger than {MAX_REPORT // 1024 ** 2} MB')
            total += len(data)
            if total > 4 * MAX_REPORT:
                raise RunFailed(f'the tests left more than {4 * MAX_REPORT // 1024 ** 2} MB')
            (folder / 'collected' / name).write_bytes(data)
        process = self.run_phase('report', self.reporter, ['/bundle/report'], [
            (self.broker.bundle, '/bundle', False), (folder / 'test-in', '/in', False), (folder / 'collected', '/out', False),
            (folder / 'report-work', '/work', True), (folder / 'report-tmp', '/tmp', True), (folder / 'report', '/report', True)])
        self.wait_for(120, 'writing the report', lambda: process.poll() is not None, None)
        files = {}
        for name in self.broker.manifest['report_files']:
            data = read_untrusted(folder / 'report', name, self.reporter, MAX_REPORT + 1)
            if data is not None and len(data) <= MAX_REPORT:
                files[name] = base64.b64encode(gzip.compress(data)).decode()
        if process.returncode not in (0, 1) or len(files) != len(self.broker.manifest['report_files']):
            missing = [name for name in self.broker.manifest['report_files'] if name not in files]
            self.log(f'report ended with code {process.returncode}; missing or too large: {missing or "nothing"}')
            raise RunFailed('the results could not be written')
        return process.returncode == 0, files

    # ---- the run --------------------------------------------------------------------------------
    def run(self):
        started = time.monotonic()
        self.next_check = 0.0
        since = lambda: f'after {time.monotonic() - started:.0f} s'
        try:
            self.broker.tell(self.request, state='starting')
            self.make_folder()
            self.fetch()
            self.log(f'revision fetched {since()}; starting the hub')
            application = self.start_application()
            self.log(f'hub ready {since()}; running the tests')
            self.broker.tell(self.request, state='testing')
            self.run_tests(application)
            self.log(f'tests ended {since()}')
            self.end_processes()  # neither the report nor its delivery needs the hub
            passed, files = self.report()
            try:
                self.deliver(state='done', passed=passed, files=files)
            except envelope.EnvelopeError:
                raise RunFailed('the results are too large') from None
            self.broker.settle(self.request)
            self.log(f'results delivered {since()}: {"passed" if passed else "not passed"}')
        except Cancelled as reason:
            self.outcome = 'done'
            self.log(f'ending: {reason}')
            # A job that cannot be told now is told at the next start.
            if not (self.stopping.is_set() or self.broker.stopping.is_set()) \
                    or self.broker.tell(self.request, attempts=1, timeout=5, state='failed', reason=str(reason)):
                self.broker.settle(self.request)
        except RunFailed as reason:
            self.log(f'failed: {reason}')
            for name in LOGS:
                self.broker.show_tail(f'hub {self.number}', self.folder / name)
            self.give_up(str(reason))
        except Exception as error:  # the slot must always reach its cleanup
            place = traceback.extract_tb(error.__traceback__)[-1]
            self.log(f'failed: internal {type(error).__name__}: {error} ({Path(place.filename).name}:{place.lineno})')
            self.give_up('internal error in the add-on')
        finally:
            self.finish(started)

    def finish(self, started):
        for process in reversed(self.children):
            sandbox.stop(process, grace=5)
        try:
            self.keep_evidence()
        except Exception as error:
            self.log(f'logs could not be kept ({type(error).__name__})')
        clean = False
        try:
            peak = sandbox.peak_memory_mb(self.number)
            clean = sandbox.purge(self.number, self.folder)
            self.log(f'{"cleaned up" if clean else "NOT CLEAN: this hub stays out of use"} after {time.monotonic() - started:.0f} s '
                     f'(peak memory {peak} MB)')
        finally:
            self.broker.finished(self, clean)

    def keep_evidence(self):
        """The slot's own logs, for the owner only. They can hold tokens of this hub, which is gone by now."""
        keep = self.broker.options['keep_evidence']
        root = self.broker.evidence
        if keep:
            target = root / f'{datetime.datetime.now():%Y%m%d-%H%M%S}-hub{self.number}-{re.sub(r"[^A-Za-z0-9]+", "_", self.request["consumer"])}'
            target.mkdir(parents=True)
            for name in LOGS:
                source = self.folder / name
                if source.is_file() and not source.is_symlink():
                    with source.open('rb') as stream:
                        stream.seek(max(0, source.stat().st_size - 5 * 1024 * 1024))  # its end says what went wrong
                        (target / name).write_bytes(stream.read(5 * 1024 * 1024))
            results = self.folder / 'results'
            for name in some_names(results, 60) if results.is_dir() else []:
                if re.fullmatch(r'[A-Za-z0-9._-]{1,80}\.(log|txt|json)', name) and name != 'session.json':
                    data = read_untrusted(results, name, self.app, 5 * 1024 * 1024)
                    if data:
                        (target / name).write_bytes(data)
        if root.is_dir():
            for old in sorted(entry for entry in root.iterdir() if entry.is_dir())[:-keep or None]:
                shutil.rmtree(old, ignore_errors=True)
