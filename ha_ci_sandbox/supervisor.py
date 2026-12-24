"""Runs the instances and relays their ports.

Without idle_minutes every instance starts with the add-on and stays up. With it, an instance starts when
somebody uses its port and is stopped cleanly after that long without use; its data stays on disk. Use means
bytes sent to the application, so a page that is only left open does not keep it awake."""
import asyncio
import datetime
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

RUN = Path('/run/sb')
STOP_SECONDS = 45
START_SECONDS = 900
PAGE = '''<!DOCTYPE html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="5"><title>Starting</title></head>
<body style="font-family:sans-serif;text-align:center;margin-top:20vh"><h2>Instance {number} is starting</h2>
<p>{seconds} seconds so far. This page reloads by itself.</p></body></html>'''


def log(text):
    print(f'[{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M:%S}] [run] {text}', flush=True)


class Instance:
    closing = False  # for all of them: the add-on is stopping, and nothing starts any more

    def __init__(self, plan, options, instances):
        self.plan, self.number, self.instances = plan, plan['instance'], instances
        self.port = 8079 + self.number
        self.idle = options.get('idle_minutes', 0) * 60
        self.options = options
        self.state, self.process, self.wanted, self.life = 'asleep', None, False, None
        self.last_used = self.began = time.monotonic()
        self.unclean = False

    # ---- use ------------------------------------------------------------------------------------
    def group(self):
        """This instance and the one it needs, which sleep and wake together."""
        needed = self.plan.get('needs')
        return [self, self.instances[needed]] if needed else [self]

    def touch(self):
        for instance in self.group():
            instance.last_used = time.monotonic()

    def wake(self):
        if Instance.closing:
            return
        self.touch()
        for instance in self.group():
            if instance.state == 'asleep':
                instance.state = 'starting'
                instance.began = time.monotonic()
                instance.life = asyncio.create_task(instance.run())
            elif instance.state == 'stopping':
                instance.wanted = True

    # ---- one life -------------------------------------------------------------------------------
    def files(self, *names):
        return [RUN / f'{name}-{self.number}' for name in names]

    async def run(self):
        code = None
        try:
            code = await self.live()
        except Exception as error:
            log(f'Instance {self.number}: could not be run ({type(error).__name__}: {error})')
        expected, again = self.state == 'stopping', self.wanted
        self.state, self.wanted, self.process = 'asleep', False, None
        if expected:
            log(f'Instance {self.number}: asleep; its data is kept')
        elif code is not None:
            log(f'Instance {self.number}: ended by itself (code {code}); its next use starts it again')
        if again:
            self.wake()

    async def live(self):
        if self.unclean:
            raise RuntimeError('processes of its last run could not be ended; restart the add-on')
        for path in [*self.files('ready', 'pid', 'selftest-ready', 'selftest-done'), RUN / f'ingress-{self.number}.sock']:
            path.unlink(missing_ok=True)
        plan = self.plan
        needs_only_an_answer = bool(plan.get('needs'))
        environment = os.environ | {
            'INSTANCE': str(self.number), 'BUNDLE_DIR': plan['bundle_dir'], 'BUNDLE_CACHE': plan['cache_dir'], 'DATA_DIR': plan['data_dir'],
            'WORK_DIR': plan['work_dir'], 'APP_JAR': plan['app_jar'], 'JAVA_OPTS': self.options.get('java_opts') or '',
            'LOG_LEVEL': self.options.get('log_level', 'info'), 'READY_PATH': '' if needs_only_an_answer else self.options.get('ready_path') or '',
            'LAN': 'yes' if self.number in self.options.get('shared_network', []) else ''}
        log(f'Instance {self.number}: starting')
        self.process = await asyncio.create_subprocess_exec('unshare', '--net', '--mount', '--fork', '--propagation', 'private', '/inner.sh',
                                                            env=environment, start_new_session=True)
        watch = asyncio.create_task(self.until_ready())
        if Instance.closing:  # asked to stop while it was being created
            self.falling_asleep = asyncio.create_task(self.stop())
        try:
            return await self.process.wait()
        finally:
            watch.cancel()
            self.end_group(self.process.pid)

    def end_group(self, leader):
        """The relays and helpers an instance leaves behind, and any process its application detached."""
        try:
            os.killpg(leader, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for _ in range(50):  # a process can start another one between two looks
            if subprocess.run(['pkill', '-KILL', '-U', f'2000{self.number}']).returncode == 1:
                return
            time.sleep(0.02)
        self.unclean = True

    async def until_ready(self):
        ready, testing, tested = self.files('ready', 'selftest-ready', 'selftest-done')
        while not ready.exists():
            if testing.exists() and not tested.exists():
                answer = await self.fetch()
                log(f'Instance {self.number} self-test ingress: ' + ('OK (HTTP 200 through its relay)' if answer == 200 else f'FAILED (got {answer})'))
                tested.touch()
            if time.monotonic() - self.began > START_SECONDS:
                path = self.options.get('ready_path')
                log(f'Instance {self.number}: not ready after {START_SECONDS} s' + (f' ({path} never answered 200)' if path else '')
                    + '; passing connections on anyway')
                break
            await asyncio.sleep(0.5)
        else:
            log(f'Instance {self.number}: ready after {time.monotonic() - self.began:.0f} s')
        if self.state == 'starting':
            self.state = 'ready'
            self.touch()

    async def fetch(self):
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(RUN / f'ingress-{self.number}.sock'), 5)
            writer.write(b'GET / HTTP/1.0\r\n\r\n')
            line = await asyncio.wait_for(reader.readline(), 10)
            writer.close()
            return int(line.split()[1])
        except (OSError, ValueError, IndexError, asyncio.TimeoutError) as error:
            return type(error).__name__

    async def stop(self):
        """The application gets time to close its database; whatever is left then is killed."""
        process = self.process
        if process is None:
            return
        if self.state == 'stopping':  # somebody else is at it; what matters is that it has ended
            await process.wait()
            return
        self.state = 'stopping'
        try:
            os.kill(int((RUN / f'pid-{self.number}').read_text()), signal.SIGTERM)
        except (OSError, ValueError):
            process.terminate()
        for _ in range(STOP_SECONDS * 5):
            if process.returncode is not None:
                return
            await asyncio.sleep(0.2)
        log(f'Instance {self.number}: did not stop within {STOP_SECONDS} s; killed')
        self.end_group(process.pid)

    # ---- connections ----------------------------------------------------------------------------
    async def connection(self, reader, writer):
        try:
            if all(instance.state == 'ready' for instance in self.group()):
                await self.relay(reader, writer)
            else:
                await self.answer_early(reader, writer)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    async def relay(self, reader, writer):
        inner_reader, inner_writer = await asyncio.open_unix_connection(RUN / f'ingress-{self.number}.sock')

        async def copy(source, target, used):
            try:
                while data := await source.read(65536):
                    if used:
                        self.touch()
                    target.write(data)
                    await target.drain()
                if target.can_write_eof():
                    target.write_eof()
            except OSError:
                inner_writer.close()
                writer.close()
        try:
            await asyncio.gather(copy(reader, inner_writer, True), copy(inner_reader, writer, False))
        finally:
            inner_writer.close()

    def waited(self):
        starting = [instance.began for instance in self.group() if instance.state != 'ready']
        return round(time.monotonic() - min(starting, default=time.monotonic()))

    async def answer_early(self, reader, writer):
        head = (await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 15)).decode('latin-1').lower()
        # A page left open tries its web socket again and again; that is nobody using the application.
        if '\r\nupgrade: websocket' not in head:
            self.wake()
        if '\r\naccept: ' in head and 'text/html' in head:
            kind, body = 'text/html; charset=utf-8', PAGE.format(number=self.number, seconds=self.waited())
        else:
            kind, body = 'application/json', json.dumps({'error': f'Instance {self.number} is starting; try again in a few seconds'})
        body = body.encode()
        writer.write(f'HTTP/1.1 503 Service Unavailable\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\nRetry-After: 5\r\n'
                     'Cache-Control: no-store\r\nConnection: close\r\n\r\n'.encode() + body)
        await writer.drain()
        writer.write_eof()
        # Closing with the request's body unread would reset the connection and lose the answer.
        await asyncio.wait_for(self.drain(reader), 3)

    @staticmethod
    async def drain(reader):
        for _ in range(1000):  # 64 MB at most
            if not await reader.read(65536):
                break

    def unused(self):
        """For long enough, and no instance that needs this one is still starting."""
        return (self.state == 'ready' and time.monotonic() - self.last_used > self.idle
                and not any(other.state == 'starting' and self in other.group() for other in self.instances.values()))

    async def doze(self):
        while self.idle:
            await asyncio.sleep(min(self.idle / 4, 15))
            if self.unused():
                log(f'Instance {self.number}: unused for {self.idle // 60} minutes; stopping it')
                self.falling_asleep = asyncio.create_task(self.stop())


async def main():
    options, plans = (json.loads(Path(path).read_text()) for path in sys.argv[1:3])
    instances = {}
    for plan in plans:
        instances[plan['instance']] = Instance(plan, options, instances)
    ended = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(name, ended.set)
    servers = []
    for instance in instances.values():
        servers.append(await asyncio.start_server(instance.connection, '0.0.0.0', instance.port))
        log(f'Instance {instance.number}: listening on container port {instance.port}')
        if instance.idle:
            instance.dozing = asyncio.create_task(instance.doze())
        else:
            instance.wake()
    if options.get('idle_minutes', 0):
        log(f'Instances start on first use and sleep after {options["idle_minutes"]} minutes without any')
    await ended.wait()
    log('Stop requested; stopping all instances')
    Instance.closing = True
    for server in servers:
        server.close()
    await asyncio.gather(*(instance.stop() for instance in instances.values()))
    await asyncio.gather(*(instance.life for instance in instances.values() if instance.life))
    log('All instances stopped')


if __name__ == '__main__':
    asyncio.run(main())
