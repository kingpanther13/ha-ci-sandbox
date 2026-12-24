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
REQUEST_MINUTES = 30  # a request older than this has no job left waiting for it
SILENT_SECONDS = 30 if os.environ.get('RUNNER_TEST_GIT') else 180  # a mailbox gone this long has no job behind it
HOST = re.compile(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+')
NAME = re.compile(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?')
FILE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}')
REPOSITORY = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')


def say(who, text):
    print(f'[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] [{who}] {text}', flush=True)


def load_manifest(bundle):
    raw = json.loads((bundle / 'runner.json').read_text())
    manifest = {'hostname': raw.get('hostname', 'runner'), 'loopback_hosts': raw.get('loopback_hosts', []),
                'prepare_hosts': raw.get('prepare_hosts', []), 'refresh_hosts': raw.get('refresh_hosts', []),
                'refresh_hours': int(raw.get('refresh_hours', 0)), 'prepare_timeout': int(raw.get('prepare_timeout', 180)),
                'start_timeout': int(raw.get('start_timeout', 600)), 'url_field': raw.get('url_field', 'url'),
                'mounts': raw.get('mounts', {}), 'environment': raw.get('environment', {})}
    for key in ('loopback_hosts', 'prepare_hosts', 'refresh_hosts'):
        if len(manifest[key]) > 20 or not all(HOST.fullmatch(name) for name in manifest[key]):
            raise ValueError(f'runner.json: {key} must hold plain host names')
    if not NAME.fullmatch(manifest['hostname']) or not re.fullmatch(r'[a-z_]{1,40}', manifest['url_field']):
        raise ValueError('runner.json: hostname or url_field is not valid')
    if not all(re.fullmatch(r'[A-Z][A-Z0-9_]*', key) and isinstance(value, str) for key, value in manifest['environment'].items()):
        raise ValueError('runner.json: environment must map upper-case names to text')
    # Extra names for folders of the bundle, the state or the fetched job, for an application with fixed paths.
    if not all(re.fullmatch(r'/[a-z0-9-]{1,40}', target) and target.strip('/') not in sandbox.OWN_FOLDERS
               and re.fullmatch(r'(bundle|state|job)(/[A-Za-z0-9_-]{1,60}){0,3}', source) for target, source in manifest['mounts'].items()):
        raise ValueError('runner.json: a mount is not valid')
    for name in ('prepare', 'start'):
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
        self.key = options['shared_key']
        if self.key.startswith('sealed:'):
            self.key = self.identity.unseal(base64.b64decode(self.key.removeprefix('sealed:'))).strip()
        if len(self.key) < 32:
            raise ValueError('set the shared_key option (at least 32 characters)')
        self.stopping, self.lock = threading.Event(), threading.Lock()
        self.queue, self.active, self.broken, self.warned = collections.deque(), {}, set(), -1000.0
        self.state, self.evidence = DATA / 'state', Path('/config/logs')
        self.bundle, self.manifest = self.install_bundle()
        self.seen_file = DATA / 'seen.json'
        self.seen = json.loads(self.seen_file.read_text()) if self.seen_file.is_file() else {}

    @staticmethod
    def logger(who):
        return lambda text: say(who, text)

    def install_bundle(self):
        """A private copy, readable by the slots, so editing the share never changes a running hub."""
        source, target = Path(self.options['bundle_dir']), DATA / 'bundle'
        if self.options.get('bundle_repository'):
            self.fetch_bundle(target, *self.options['bundle_repository'].partition('@')[::2])
        elif (source / 'runner.json').is_file():
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(source, target, symlinks=True)
        else:
            raise ValueError(f'no bundle at {source} (it needs runner.json, prepare and start)')
        for root, folders, files in os.walk(target):
            os.chmod(root, 0o755)
            for name in [*folders, *files]:
                kind = os.lstat(os.path.join(root, name)).st_mode
                if not (stat.S_ISREG(kind) or stat.S_ISDIR(kind)):
                    raise ValueError(f'the bundle holds something other than files and folders: {name}')
            for name in files:
                path = Path(root) / name
                os.chmod(path, 0o755 if path.parent == target and name in ('prepare', 'start', 'refresh') else 0o644)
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
            except (OSError, subprocess.TimeoutExpired):
                if (store / 'refs/heads/bundle').is_file() or (store / 'packed-refs').is_file():
                    say('broker', 'the bundle repository could not be reached; using the last bundle')
                    break
                time.sleep(10 if attempt < 5 else 0)
        else:
            raise ValueError('the bundle repository could not be reached')
        shutil.rmtree(target, ignore_errors=True)
        say('broker', f'bundle {repository.export(store, target)} from {branch}')

    # ---- egress for the two trusted phases --------------------------------------------------------
    def open_egress(self):
        """One relay per allowed host. TLS runs end to end between the slot and the real host."""
        slot.EGRESS.mkdir(mode=0o755, parents=True, exist_ok=True)
        for name in sorted({*self.manifest['prepare_hosts'], *self.manifest['refresh_hosts']}):
            subprocess.Popen(['socat', f'UNIX-LISTEN:{slot.EGRESS}/{name}.sock,fork,unlink-early,mode=666', f'TCP:{name}:443'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ---- talking to the requesting job ------------------------------------------------------------
    def tell(self, request, **message):
        """Deliver one sealed message to the request's mailbox. False when it could not be delivered."""
        data = envelope.seal(self.key, 'reply:' + request['id'], {'id': request['id'], **message})
        for attempt in range(6 if message.get('state') == 'ready' else 2):
            try:
                if tunnel.call(request['mailbox'] + '/reply', data=data)[0] == 204:
                    return True
            except OSError:
                pass
            if self.stopping.wait(3):
                break
        return False

    def ask(self, address, name, purpose):
        """A sealed message fetched from a request's mailbox. ValueError when it is not one."""
        status, _headers, body = tunnel.call(f'{address}/{name}')
        if status != 200:
            raise OSError(f'the mailbox answered {status}')
        return envelope.unseal(self.key, purpose, body)

    def consumer_finished(self, request):
        """True once the requesting job says the hub is no longer needed, or has been silent for too long."""
        try:
            finished = self.ask(request['mailbox'], 'state', 'state:' + request['id']).get('finished') is True
            request['heard'] = time.monotonic()
            return finished
        except (OSError, ValueError):
            return time.monotonic() - request['heard'] > SILENT_SECONDS

    # ---- requests ---------------------------------------------------------------------------------
    def accept(self, name):
        """Everything a request must prove before it is queued. Raises ValueError with the reason, or OSError
        when its mailbox does not answer yet."""
        sealed = name.partition('-')[2]
        pointer = envelope.unseal(self.key, 'pointer', base64.urlsafe_b64decode(sealed + '=' * (-len(sealed) % 4)))
        identity, address = pointer.get('i'), pointer.get('t')
        if not (isinstance(identity, str) and re.fullmatch(r'[0-9a-f]{16}', identity) and isinstance(address, str)):
            raise ValueError('its pointer has an unexpected shape')
        address = address if slot.TEST else f'https://{address}.trycloudflare.com'
        if not slot.MAILBOX.fullmatch(address):
            raise ValueError('its mailbox is not a temporary tunnel')
        request = self.ask(address, 'request', 'request:' + identity)
        if abs(time.time() - request['issued_at']) > REQUEST_MINUTES * 60:
            raise ValueError('it is too old')
        shapes = {'revision': r'[0-9a-f]{40}', 'source_repository': REPOSITORY.pattern, 'kind': r'[a-z0-9]{1,20}', 'consumer': r'[A-Za-z0-9./_-]{1,60}'}
        if request.get('id') != identity or not all(isinstance(request.get(field), str) and re.fullmatch(shape, request[field]) for field, shape in shapes.items()):
            raise ValueError('a field has an unexpected shape')
        if not re.fullmatch(r'-----BEGIN PUBLIC KEY-----\n[A-Za-z0-9+/=\n]{300,1200}-----END PUBLIC KEY-----\n?', request.get('public_key') or ''):
            raise ValueError('the public key is not valid')
        request.update(mailbox=address, heard=time.monotonic(), parameters=request.get('parameters') or {})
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
            except OSError:  # a new tunnel can need a moment: the next poll asks again, for a few minutes
                if time.time() - int(name[:10]) > 300:
                    self.remember(name)
                    say('broker', f'request {name[:10]} dropped: its mailbox never answered')
                continue
            self.remember(name)
            if request['id'] in self.seen:
                say('broker', f'request {name[:10]} refused: it was already used')
                continue
            self.remember(request['id'])
            say('broker', f'request for {request["revision"][:9]} ({request["consumer"]}) queued')
            with self.lock:
                self.queue.append(request)
            self.tell(request, state='queued')

    def remember(self, key):
        self.seen[key] = int(time.time())
        cutoff = time.time() - 2 * 24 * 3600
        self.seen = {name: when for name, when in self.seen.items() if when > cutoff}
        temporary = self.seen_file.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.seen))
        temporary.replace(self.seen_file)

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
        with self.lock:
            while self.queue:
                request = self.queue[0]
                if time.time() - request['issued_at'] > REQUEST_MINUTES * 60 or self.consumer_finished(request):
                    self.queue.popleft()
                    say('broker', f'request {request["consumer"]} dropped: nothing waits for it any more')
                    continue
                free = [number for number in range(1, self.options['slots'] + 1)
                        if number not in self.active and number not in self.broken]
                if not free:
                    return
                # Hubs that are still starting have not taken their memory yet, so theirs is set aside too.
                young = sum(1 for run in self.active.values() if time.monotonic() - run.born < 300)
                needed = self.options['min_free_memory_mb'] + (young + 1) * min(900, self.options['slot_memory_mb'])
                if slot.free_disk_gb() < self.options['min_free_disk_gb']:
                    return self.warn('waiting: the disk is close to full')
                if self.free_memory_mb() < needed:
                    return self.warn(f'waiting: {self.free_memory_mb()} MB of memory is free and {needed} MB is needed')
                self.queue.popleft()
                run = slot.SlotRun(free[0], request, self)
                run.born = time.monotonic()
                self.active[free[0]] = run
                run.start()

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
                sandbox.write_etc(folder / 'etc', number, self.manifest['hostname'], [], hosts)
                with (folder / 'refresh.log').open('wb') as output:
                    process = sandbox.start(number, output, etc=folder / 'etc', argv=['/bundle/refresh'], hostname=self.manifest['hostname'],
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
    except (ValueError, KeyError, OSError) as error:
        say('broker', f'not started: {error}. Fix it and restart the add-on.')
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        while True:
            time.sleep(3600)


if __name__ == '__main__':
    main()
