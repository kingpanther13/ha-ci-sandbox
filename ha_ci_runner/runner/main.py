"""The broker: finds sealed requests in the watched repository, runs each in a free slot, and answers
through the requesting job's own tunnel. It only ever connects outwards."""
import base64
import collections
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import envelope  # noqa: E402
import repository  # noqa: E402
import sandbox  # noqa: E402
import slot  # noqa: E402
import tunnel  # noqa: E402

DATA = Path('/data')
POLL_SECONDS = 2 if os.environ.get('RUNNER_TEST_GIT') else 10
REQUEST_MINUTES = 60  # a request older than this has no job left waiting for it
SILENT_SECONDS = 30 if os.environ.get('RUNNER_TEST_GIT') else 180  # a mailbox gone this long has no job behind it
HOST = re.compile(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+')
NAME = re.compile(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?')
FILE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}')
EXECUTABLES = ('prepare', 'start', 'test/run', 'report')
REPOSITORY = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')


class MailboxGone(OSError):
    """The tunnel's service answered for a mailbox that did not."""


def say(who, text):
    print(f'[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] [{who}] {text}', flush=True)


def load_manifest(bundle):
    raw = json.loads((bundle / 'runner.json').read_text())
    manifest = {'hostname': raw.get('hostname', 'runner'), 'loopback_hosts': raw.get('loopback_hosts', []),
                'prepare_hosts': raw.get('prepare_hosts', []), 'refresh_hosts': raw.get('refresh_hosts', []),
                'test_hosts': raw.get('test_hosts', []), 'test_mounts': raw.get('test_mounts', {}),
                'test_timeout': int(raw.get('test_timeout', 1800)), 'report_files': raw.get('report_files', ['results.json']),
                'live_files': raw.get('live_files', []), 'live_pattern': raw.get('live_pattern', ''),
                'refresh_hours': int(raw.get('refresh_hours', 0)), 'prepare_timeout': int(raw.get('prepare_timeout', 180)),
                'start_timeout': int(raw.get('start_timeout', 600)),
                'mounts': raw.get('mounts', {}), 'environment': raw.get('environment', {})}
    for key in ('loopback_hosts', 'prepare_hosts', 'refresh_hosts', 'test_hosts'):
        if len(manifest[key]) > 20 or not all(HOST.fullmatch(name) for name in manifest[key]):
            raise ValueError(f'runner.json: {key} must hold plain host names')
    if not NAME.fullmatch(manifest['hostname']) or not 1 <= len(manifest['report_files']) <= 10 or not all(FILE.fullmatch(name) for name in manifest['report_files']):
        raise ValueError('runner.json: hostname or report_files is not valid')
    if not isinstance(manifest['live_pattern'], str) or not all(FILE.fullmatch(name) for name in manifest['live_files']):
        raise ValueError('runner.json: live_pattern or live_files is not valid')
    try:
        re.compile(manifest['live_pattern'])
    except re.error as error:
        raise ValueError(f'runner.json: live_pattern: {error}') from None
    if not all(re.fullmatch(r'[A-Z][A-Z0-9_]*', key) and isinstance(value, str) for key, value in manifest['environment'].items()):
        raise ValueError('runner.json: environment must map upper-case names to text')
    # Extra names for folders of the bundle, the state or the fetched job, for an application with fixed paths.
    if not all(re.fullmatch(r'/[a-z0-9-]{1,40}', target) and target.strip('/') not in sandbox.OWN_FOLDERS
               and re.fullmatch(r'(bundle|state|job)(/[A-Za-z0-9_-]{1,60}){0,3}', source) for target, source in manifest['mounts'].items()):
        raise ValueError('runner.json: a mount is not valid')
    # The tests are the requester's code: they may be shown fetched folders, never the bundle or the state.
    if not all(re.fullmatch(r'/[a-z0-9-]{1,40}', target) and target.strip('/') not in sandbox.OWN_FOLDERS
               and re.fullmatch(r'job(/[A-Za-z0-9_-]{1,60}){1,3}', source) for target, source in manifest['test_mounts'].items()):
        raise ValueError('runner.json: a test mount is not valid')
    for name in EXECUTABLES:
        if not os.access(bundle / name, os.X_OK):
            raise ValueError(f'the bundle has no executable {name}')
    return manifest


class Broker:
    def __init__(self, options):
        self.options = options
        if not REPOSITORY.fullmatch(options['repository']):
            raise ValueError('set the repository option to owner/name')
        self.identity = repository.Identity(DATA / 'identity.pem')
        say('broker', f'this add-on\'s public key: {self.identity.public()}')
        self.key = self.secret('shared_key')
        if len(self.key) < 32:
            raise ValueError('set the shared_key option (at least 32 characters)')
        if options.get('tunnel_access'):
            tunnel.configure(**json.loads(self.secret('tunnel_access')))
        elif not slot.TEST:
            raise ValueError('set the tunnel_access option')
        self.stopping, self.lock, self.owing = threading.Event(), threading.Lock(), threading.Lock()
        self.queue, self.active, self.broken, self.warned = collections.deque(), {}, set(), -1000.0
        self.state, self.evidence = DATA / 'state', Path('/config/logs')
        self.bundle, self.manifest = self.install_bundle()
        self.seen_file, self.unreachable = DATA / 'seen.json', set()
        self.seen = json.loads(self.seen_file.read_text()) if self.seen_file.is_file() else {}
        # The jobs that wait for an answer: {id: mailbox}. What is in it at a start was lost by a crash or a power cut.
        self.owed_file = DATA / 'owed.json'
        self.owed = json.loads(self.owed_file.read_text()) if self.owed_file.is_file() else {}

    def secret(self, name):
        """An option's value, decrypted when it was sealed to this add-on's key."""
        value = self.options[name]
        return self.identity.unseal(base64.b64decode(value.removeprefix('sealed:'))).strip() if value.startswith('sealed:') else value

    @staticmethod
    def logger(who):
        return lambda text: say(who, text)

    def show_tail(self, who, path):
        """With log_level debug, the end of a failed step's own output. It never reaches the requesting job."""
        if self.options.get('log_level') == 'debug' and path.is_file():
            with path.open('rb') as stream:
                stream.seek(max(0, path.stat().st_size - 6000))
                tail = stream.read(6000)
            for line in tail.decode('utf-8', 'replace').splitlines()[-25:]:
                say(who, '| ' + ''.join(character if character.isprintable() else '?' for character in line)[:300])

    def install_bundle(self):
        """A private copy, readable by the slots, so editing the share never changes a running hub."""
        source, target = Path(self.options['bundle_dir']), DATA / 'bundle'
        if self.options.get('bundle_repository'):
            self.fetch_bundle(target, *self.options['bundle_repository'].partition('@')[::2])
        elif (source / 'runner.json').is_file():
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(source, target, symlinks=True)
        else:
            raise ValueError(f'no bundle at {source} (it needs runner.json, prepare, start, test/run and report)')
        for root, folders, files in os.walk(target):
            os.chmod(root, 0o755)
            for name in [*folders, *files]:
                kind = os.lstat(os.path.join(root, name)).st_mode
                if not (stat.S_ISREG(kind) or stat.S_ISDIR(kind)):
                    raise ValueError(f'the bundle holds something other than files and folders: {name}')
            for name in files:
                path = Path(root) / name
                os.chmod(path, 0o755 if str(path.relative_to(target)) in (*EXECUTABLES, 'refresh') else 0o644)
        self.state.mkdir(mode=0o755, exist_ok=True)
        return target, load_manifest(target)

    def fetch_bundle(self, target, name, branch):
        """The newest commit of `owner/name@branch`. When GitHub cannot be reached, the last commit fetched
        from that same branch is used; when GitHub refuses, nothing starts."""
        if not REPOSITORY.fullmatch(name) or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', branch):
            raise ValueError('bundle_repository must be owner/name@branch')
        store = DATA / f'bundle-{hashlib.sha256(f"{name}@{branch}".encode()).hexdigest()[:16]}.git'
        for other in DATA.glob('bundle-*.git'):
            if other != store:
                shutil.rmtree(other)
        for attempt in range(6):  # the network can come up after the add-on does
            try:
                repository.fetch_branch(name, branch, store, self.identity)
                break
            except (OSError, subprocess.TimeoutExpired) as error:
                say('broker', str(error) if isinstance(error, OSError) else 'fetching the bundle took longer than 300 seconds')
                if (store / 'refs/heads/bundle').is_file() or (store / 'packed-refs').is_file():
                    say('broker', 'using the last bundle')
                    break
                time.sleep(10 if attempt < 5 else 0)
        else:
            raise ValueError('the bundle repository could not be reached')
        shutil.rmtree(target, ignore_errors=True)
        say('broker', f'bundle {repository.export(store, target)} from {branch}')

    # ---- egress for the two trusted phases --------------------------------------------------------
    def open_egress(self):
        """One relay per allowed host. TLS runs end to end between the slot and the real host."""
        slot.EGRESS.mkdir(parents=True, exist_ok=True)
        os.chown(slot.EGRESS, 0, 65534)  # for namespace.sh's relays, and nobody else
        os.chmod(slot.EGRESS, 0o750)
        for name in sorted({*self.manifest['prepare_hosts'], *self.manifest['refresh_hosts']}):
            subprocess.Popen(['socat', f'UNIX-LISTEN:{slot.EGRESS}/{name}.sock,fork,unlink-early,mode=666', f'TCP:{name}:443'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ---- talking to the requesting job ------------------------------------------------------------
    def tell(self, request, attempts=2, timeout=60, **message):
        """Deliver one sealed message to the request's mailbox. False when it could not be delivered."""
        data = envelope.seal(self.key, 'reply:' + request['id'], {'id': request['id'], **message})
        for attempt in range(attempts):
            try:
                if tunnel.call(request['mailbox'] + '/reply', data=data, timeout=timeout)[0] == 204:
                    return True
            except OSError:
                pass
            if attempt + 1 < attempts and self.stopping.wait(3):
                break
        return False

    def ask(self, address, name, purpose):
        """A sealed message fetched from a request's mailbox. ValueError when it is not one."""
        status, _headers, body = tunnel.call(f'{address}/{name}')
        if status != 200:
            raise MailboxGone(f'the mailbox answered {status}')
        return envelope.unseal(self.key, purpose, body)

    def consumer_finished(self, request):
        """True once the requesting job says the hub is no longer needed, or its mailbox has been gone for too long.
        Only time in which the tunnel's own service says so counts: when this side's internet is down, the job may
        be waiting all the same."""
        now = time.monotonic()
        request['next_ask'] = now + 20
        try:
            finished = self.ask(request['mailbox'], 'state', 'state:' + request['id']).get('finished') is True
            request['gone'] = None
            return finished
        except (MailboxGone, ValueError):
            request['gone'] = request.get('gone') or now
            return now - request['gone'] > SILENT_SECONDS
        except OSError:
            request['gone'] = None
            return False

    def online(self):
        """Whether GitHub can be reached from here."""
        try:
            repository.request_names(self.options['repository'])
            return True
        except (OSError, ValueError):
            return False

    # ---- requests ---------------------------------------------------------------------------------
    def accept(self, name):
        """Everything a request must prove before it is queued. Raises ValueError with the reason, or OSError
        when its mailbox does not answer yet."""
        sealed = name.partition('-')[2]
        pointer = envelope.unseal(self.key, 'pointer', base64.urlsafe_b64decode(sealed + '=' * (-len(sealed) % 4)))
        identity, address = pointer.get('i'), pointer.get('t')
        if not (isinstance(identity, str) and re.fullmatch(r'[0-9a-f]{16}', identity) and isinstance(address, str)):
            raise ValueError('its pointer has an unexpected shape')
        if tunnel.known(address):
            address = f'https://{address}'
        elif not (slot.TEST and re.fullmatch(r'http://127\.0\.0\.1:\d+', address)):
            raise ValueError('its mailbox is not behind one of the tunnels in tunnel_access')
        request = self.ask(address, 'request', 'request:' + identity)
        if abs(time.time() - request['issued_at']) > REQUEST_MINUTES * 60:
            raise ValueError('it is too old')
        shapes = {'revision': r'[0-9a-f]{40}', 'source_repository': REPOSITORY.pattern, 'kind': r'[a-z0-9]{1,20}', 'consumer': r'[A-Za-z0-9./_-]{1,60}'}
        if request.get('id') != identity or not all(isinstance(request.get(field), str) and re.fullmatch(shape, request[field]) for field, shape in shapes.items()):
            raise ValueError('a field has an unexpected shape')
        request.update(mailbox=address, parameters=request.get('parameters') or {})
        return request

    def poll(self):
        for name in sorted(repository.request_names(self.options['repository']))[-50:]:
            if name in self.seen or not re.fullmatch(r'\d{10}-[A-Za-z0-9_-]{60,240}', name):
                continue
            if time.time() - int(name[:10]) > REQUEST_MINUTES * 60:
                self.remember(name)
                continue
            try:
                request = self.accept(name)
            except (ValueError, KeyError, TypeError) as error:
                self.remember(name)
                say('broker', f'request {name[:10]} refused: {error}')
                continue
            except MailboxGone:  # a new tunnel can need a moment: the next poll asks again, for a few minutes
                if time.time() - int(name[:10]) > 300:
                    self.remember(name)
                    say('broker', f'request {name[:10]} dropped: its mailbox never answered')
                continue
            except OSError as error:
                if name not in self.unreachable:
                    self.unreachable.add(name)
                    say('broker', f'request {name[:10]}: its mailbox cannot be reached ({type(error).__name__}); asking again')
                continue
            self.remember(name)
            if request['id'] in self.seen:
                say('broker', f'request {name[:10]} refused: it was already used')
                continue
            self.remember(request['id'])
            say('broker', f'request for {request["revision"][:9]} ({request["consumer"]}) queued')
            with self.lock:
                self.queue.append(request)
            self.owe(request)
            request['told'] = self.tell(request, state='queued')

    def remember(self, key):
        cutoff = time.time() - 2 * 24 * 3600
        seen = {name: when for name, when in self.seen.items() if when > cutoff} | {key: int(time.time())}
        temporary = self.seen_file.with_suffix('.tmp')
        temporary.write_text(json.dumps(seen))
        temporary.replace(self.seen_file)
        self.seen = seen  # last: a request that could not be written down is seen again

    # ---- slots ------------------------------------------------------------------------------------
    @staticmethod
    def free_memory_mb():
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) // 1024
        return 0

    def warn(self, text):
        if time.monotonic() - self.warned > 300:
            self.warned = time.monotonic()
            say('broker', text)

    def dispatch(self):
        for request in list(self.queue):  # each is asked now and then, which also tells its job that we are here
            if time.time() - request['issued_at'] > REQUEST_MINUTES * 60:
                self.drop(request, f'no hub was free for {REQUEST_MINUTES} minutes', tell=True, again=False)
            elif time.monotonic() >= request.get('next_ask', 0):
                if self.consumer_finished(request):
                    self.drop(request, 'nothing waits for it any more')
                elif not request['told']:
                    request['told'] = self.tell(request, attempts=1, state='queued')
        with self.lock:
            while self.queue:
                request = self.queue[0]
                free = [number for number in range(1, self.options['slots'] + 1)
                        if number not in self.active and number not in self.broken]
                if not free:
                    return
                # Hubs that are still starting have not taken their memory yet, so theirs is set aside too.
                young = sum(1 for run in self.active.values() if time.monotonic() - run.born < 300)
                needed = self.options['min_free_memory_mb'] + (young + 1) * min(1100, self.options['slot_memory_mb'])
                if slot.free_disk_gb() < self.options['min_free_disk_gb']:
                    return self.warn('waiting: the disk is close to full')
                if self.free_memory_mb() < needed:
                    return self.warn(f'waiting: {self.free_memory_mb()} MB of memory is free and {needed} MB is needed')
                self.queue.popleft()
                run = slot.SlotRun(free[0], request, self)
                run.born = time.monotonic()
                self.active[free[0]] = run
                run.start()

    def drop(self, request, reason, tell=False, again=True):
        with self.lock:
            self.queue.remove(request)
        say('broker', f'request {request["consumer"]} dropped: {reason}')
        if not tell or self.tell(request, attempts=1, timeout=5, state='failed', reason=reason, again=again):
            self.settle(request)

    def owe(self, request):
        with self.owing:
            self.write_owed(self.owed | {request['id']: request['mailbox']})

    def settle(self, request):
        """Its job has its answer, or is gone."""
        with self.owing:
            self.write_owed({name: mailbox for name, mailbox in self.owed.items() if name != request['id']})

    def write_owed(self, owed):
        temporary = self.owed_file.with_suffix('.tmp')
        temporary.write_text(json.dumps(owed))
        temporary.replace(self.owed_file)
        self.owed = owed

    def answer_lost(self, lost):
        """Tell the jobs whose runs did not survive, so that they ask again instead of waiting."""
        deadline = time.monotonic() + slot.OUTAGE_SECONDS
        while lost and not self.stopping.is_set():
            for name, mailbox in list(lost.items()):
                request = {'id': name, 'mailbox': mailbox}
                if self.tell(request, attempts=1, timeout=15, state='failed', reason='the add-on was restarted') \
                        or self.consumer_finished(request) or time.monotonic() > deadline:
                    self.settle(request)
                    del lost[name]
            self.stopping.wait(10)

    def finished(self, run, clean):
        with self.lock:
            self.active.pop(run.number, None)
            if not clean:
                self.broken.add(run.number)

    # ---- the bundle's own upkeep ------------------------------------------------------------------
    def refresh(self):
        """Run the bundle's refresh script with its own hosts and a writable copy of /state."""
        if not self.manifest['refresh_hours'] or not (self.bundle / 'refresh').is_file():
            return
        number, log = 0, self.logger('refresh')
        folder = slot.DATA / 'refresh'
        while not self.stopping.is_set():
            stamp = DATA / 'refreshed'
            due = not stamp.is_file() or time.time() - stamp.stat().st_mtime > self.manifest['refresh_hours'] * 3600
            if due:
                sandbox.purge(number, folder)
                sandbox.make_cgroup(number, 2048)
                folder.mkdir(parents=True)
                uid = sandbox.app_uid(number)
                for name in ('work', 'tmp', 'new'):
                    (folder / name).mkdir(mode=0o700)
                    os.chown(folder / name, uid, uid)
                hosts = self.manifest['refresh_hosts']
                sandbox.write_etc(folder / 'etc', uid, self.manifest['hostname'], [], hosts)
                with (folder / 'refresh.log').open('wb') as output:
                    process = sandbox.start(number, output, uid=uid, etc=folder / 'etc', argv=['/bundle/refresh'], hostname=self.manifest['hostname'],
                                            environment=self.manifest['environment'],
                                            egress=' '.join(f'127.0.0.{11 + i}={slot.EGRESS}/{name}.sock' for i, name in enumerate(hosts)),
                                            binds=[(self.bundle, '/bundle', False), (folder / 'work', '/work', True), (folder / 'tmp', '/tmp', True),
                                                   (self.state, '/state', False), (folder / 'new', '/new', True)])
                    deadline = time.monotonic() + 1800
                    while process.poll() is None and time.monotonic() < deadline and not self.stopping.wait(1):
                        pass
                    code = process.poll()
                    sandbox.stop(process)
                if code == 0:
                    self.adopt(folder / 'new', uid)
                    stamp.touch()
                    log('done')
                else:
                    log(f'failed (code {code}); the current files stay in use and it is tried again in an hour')
                    shutil.copyfile(folder / 'refresh.log', self.evidence / 'refresh-failed.log')
                    self.show_tail('refresh', folder / 'refresh.log')
                sandbox.purge(number, folder)
            self.stopping.wait(3600)

    def adopt(self, new, uid):
        """Move the files a refresh produced into /state, then delete the ones its remove.txt names.
        A file a running hub has open stays valid for that hub."""
        remove = (slot.read_untrusted(new, 'remove.txt', uid) or b'').decode('ascii', 'ignore').split()
        for name in sorted(os.listdir(new)):
            path = new / name
            if name == 'remove.txt' or not FILE.fullmatch(name) or path.is_symlink() or not path.is_file() or path.stat().st_uid != uid:
                continue
            os.chown(path, 0, 0)
            os.chmod(path, 0o644)
            shutil.move(path, self.state / name)
        for name in remove:
            if FILE.fullmatch(name):
                (self.state / name).unlink(missing_ok=True)

    # ---- main loop --------------------------------------------------------------------------------
    def serve(self):
        slot.DATA.mkdir(mode=0o755, parents=True, exist_ok=True)
        self.evidence.mkdir(parents=True, exist_ok=True)
        try:
            sandbox.open_cgroups()
            sandbox.prove_write_count(slot.DATA)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError(f'this system does not let the add-on limit its hubs ({error})') from None
        for number in range(0, 5):  # whatever a crash or a power cut left behind
            if not sandbox.purge(number, slot.DATA / (str(number) if number else 'refresh')):
                self.broken.add(number)
        self.open_egress()
        threading.Thread(target=self.refresh, name='refresh', daemon=True).start()
        threading.Thread(target=self.answer_lost, args=(dict(self.owed),), name='lost', daemon=True).start()
        say('broker', f'ready: {self.options["slots"]} hubs, watching {self.options["repository"]}')
        failures = 0
        while not self.stopping.is_set():
            try:
                self.poll()
                failures = 0
            except (OSError, ValueError, KeyError) as error:
                failures += 1
                if failures in (1, 5) or failures % 40 == 0:
                    say('broker', f'the repository could not be read ({type(error).__name__} {getattr(error, "code", "")}); trying again')
            self.dispatch()
            self.stopping.wait(min(300, POLL_SECONDS * (1 + failures)))
        say('broker', 'stopping: ending every hub')
        for request in list(self.queue):
            self.drop(request, 'the add-on is stopping', tell=True)
        for run in list(self.active.values()):
            run.stopping.set()
        for run in list(self.active.values()):
            run.join(timeout=60)


def main():
    os.umask(0o022)
    # The slots' helpers can pass through /data to their own folder but read nothing else in it.
    os.chmod(DATA, 0o711)
    os.chmod(DATA / 'options.json', 0o600)
    try:
        broker = Broker(json.loads((DATA / 'options.json').read_text()))
        for sent in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sent, lambda *_: broker.stopping.set())
        broker.serve()
    except (ValueError, KeyError, TypeError, OSError) as error:
        say('broker', f'not started: {error}. Fix it and restart the add-on.')
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        while True:
            time.sleep(3600)


if __name__ == '__main__':
    main()
