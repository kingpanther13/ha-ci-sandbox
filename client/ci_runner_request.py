#!/usr/bin/env python3
"""The requesting side: runs in a workflow job that holds the shared key and never runs untrusted code.

  open    starts a mailbox behind a temporary tunnel and publishes a sealed pointer to it as a git ref
  wait    blocks until the add-on's encrypted session arrives and writes it to --session
  finish  tells the add-on that the hub is no longer needed, then ends the mailbox

The add-on finds the ref over anonymous git, reads the sealed request from the mailbox and answers there.
The session is encrypted to --public-key, so this job cannot read it either. The job has to stay alive
while the hub is in use: a mailbox that stays silent for three minutes ends the hub."""
import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import envelope  # noqa: E402
import tunnel  # noqa: E402

CLOUDFLARED = 'https://github.com/cloudflare/cloudflared/releases/download/2026.9.3/cloudflared-linux-amd64'
CLOUDFLARED_SHA256 = '77e26d8d900e0b8469f416239d14b5f296525fdf79fee6f511ef55609e3fbac2'
FILES = {'session.key.enc', 'session.json.enc'}
REFS = 'refs/ci-runner/'


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def load(path):
    return json.loads(path.read_text()) if path.exists() else {}


def serve(box):
    settings, secret = load(box / 'mailbox.json'), os.environ['CI_RUNNER_KEY']

    class Mailbox(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def answer(self, status, body=b''):
            self.send_response(status)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == '/' + settings['probe']:
                return self.answer(204)
            if self.path == '/request' and (box / 'request.json').exists():
                return self.answer(200, envelope.seal(secret, 'request:' + settings['id'], load(box / 'request.json')))
            if self.path == '/state':
                finished = (box / 'finished').exists()
                self.answer(200, envelope.seal(secret, 'state:' + settings['id'], {'finished': finished}))
                if finished:
                    (box / 'told').touch()
                return None
            return self.answer(404)

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            if self.path != '/reply' or not 0 < length <= envelope.MAX_BYTES:
                return self.answer(404)
            try:
                message = envelope.unseal(secret, 'reply:' + settings['id'], self.rfile.read(length))
            except ValueError:
                return self.answer(403)
            if load(box / 'reply.json').get('state') not in ('ready', 'failed'):
                save(box / 'reply.json', message)
            return self.answer(204)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Mailbox)
    (box / 'port').write_text(str(server.server_address[1]))
    server.serve_forever()


def until(seconds, what, check):
    deadline = time.monotonic() + seconds
    while not (value := check()):
        if time.monotonic() >= deadline:
            sys.exit(f'::error::{what} took longer than {seconds} seconds.')
        time.sleep(1)
    return value


def tunnel_binary(box):
    binary = box / 'cloudflared'
    with urllib.request.urlopen(CLOUDFLARED, timeout=120) as response:
        binary.write_bytes(response.read())
    if hashlib.sha256(binary.read_bytes()).hexdigest() != CLOUDFLARED_SHA256:
        sys.exit('::error::The tunnel program does not match its pinned checksum.')
    binary.chmod(0o700)
    return binary


def github(method, path, body=None):
    call = urllib.request.Request(f'https://api.github.com/repos/{os.environ["GITHUB_REPOSITORY"]}/git/{path}', method=method,
                                  data=json.dumps(body).encode() if body else None,
                                  headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN'], 'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(call, timeout=30) as response:
        return json.loads(response.read() or b'null')


def withdraw(box):
    """Delete this request's ref, and any that a killed job left behind more than two hours ago."""
    if os.environ.get('GH_TOKEN'):
        try:
            names = [row['ref'].removeprefix(REFS) for row in github('GET', 'matching-refs/ci-runner/')]
            mine = (box / 'ref').read_text() if (box / 'ref').exists() else ''
            for name in names:
                if name == mine or not name[:10].isdigit() or int(name[:10]) < time.time() - 7200:
                    github('DELETE', 'refs/ci-runner/' + name)
        except (OSError, ValueError) as error:
            print(f'::warning::A request ref could not be deleted ({type(error).__name__}).')


def open_tunnel(box, port, probe, detached):
    """A temporary tunnel's name, once it leads here. One that does not come up is replaced, twice at most."""
    binary = tunnel_binary(box)
    environment = {name: value for name, value in os.environ.items() if name in ('PATH', 'HOME')}
    for _ in range(3):
        with (box / 'tunnel.log').open('wb') as log:
            process = subprocess.Popen([str(binary), 'tunnel', '--no-autoupdate', '--url', f'http://127.0.0.1:{port}'],
                                       env=environment, **{**detached, 'stdout': log, 'stderr': subprocess.STDOUT})
        (box / 'tunnel.pid').write_text(str(process.pid))
        label, began = None, time.monotonic()
        while process.poll() is None and time.monotonic() - began < (150 if label else 45):
            if not label:
                found = re.search(r'https://([a-z0-9-]+)\.trycloudflare\.com', (box / 'tunnel.log').read_text(errors='replace'))
                if found:
                    label = found.group(1)
                    print(f'::add-mask::{label}', flush=True)
            else:
                try:
                    if tunnel.call(f'https://{label}.trycloudflare.com/{probe}', timeout=10)[0] == 204:
                        return label
                except OSError:
                    pass
            time.sleep(1)
        print('The mailbox tunnel did not come up; opening another one.', flush=True)
        process.kill()
        process.wait()
    sys.exit('::error::No temporary tunnel could be opened for the mailbox.')


def open_mailbox(args):
    box, secret = args.mailbox, os.environ['CI_RUNNER_KEY']
    box.mkdir(parents=True, mode=0o700)
    request_id, probe = secrets.token_hex(8), secrets.token_hex(16)
    save(box / 'mailbox.json', {'id': request_id, 'probe': probe})
    detached = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL, 'start_new_session': True}
    server = subprocess.Popen([sys.executable, __file__, 'serve', '--mailbox', str(box)], **detached)
    (box / 'server.pid').write_text(str(server.pid))
    port = until(20, 'Starting the mailbox', lambda: (box / 'port').exists() and (box / 'port').read_text())
    label = f'http://127.0.0.1:{port}' if args.local else open_tunnel(box, port, probe, detached)
    now = int(time.time())
    save(box / 'request.json', {'id': request_id, 'issued_at': now, 'revision': args.revision, 'source_repository': args.source_repository,
                                'kind': args.kind, 'consumer': args.consumer, 'public_key': args.public_key.read_text()})
    pointer = envelope.seal(secret, 'pointer', {'i': request_id, 't': label})
    name = f'{now}-{base64.urlsafe_b64encode(pointer).decode().rstrip("=")}'
    (box / 'ref').write_text(name)
    if os.environ.get('GH_TOKEN'):
        github('POST', 'refs', {'ref': REFS + name, 'sha': os.environ['GITHUB_SHA']})
    print('The request is published.')


def wait(args):
    last, began = None, time.monotonic()
    # The add-on answers a request within seconds; the long wait is for a free slot and the start.
    while time.monotonic() - began < (args.minutes if last else min(args.answer_minutes, args.minutes)) * 60:
        reply = load(args.mailbox / 'reply.json')
        state = reply.get('state')
        if state != last:
            if last is None:
                withdraw(args.mailbox)
            last = state
            print(f'Hub: {state if state in ("queued", "starting", "ready", "failed") else "unknown state"}.', flush=True)
        if state == 'failed':
            reason = re.sub(r'[^A-Za-z0-9 (),.-]', '', str(reply.get('reason')))[:200]
            sys.exit(f'::error::The hub was not started: {reason}.')
        if state == 'ready':
            files = reply.get('files') or {}
            if set(files) != FILES:
                sys.exit('::error::The hub session is incomplete.')
            args.session.mkdir(parents=True, exist_ok=True)
            for name in FILES:
                (args.session / name).write_bytes(base64.b64decode(files[name], validate=True))
            return
        time.sleep(3)
    withdraw(args.mailbox)
    sys.exit(f'::error::No hub session within {args.minutes} minutes.' if last else '::error::The hub host did not answer. Is it running?')


def finish(args):
    if load(args.mailbox / 'reply.json').get('state') in ('queued', 'starting', 'ready'):
        (args.mailbox / 'finished').touch()
        deadline = time.monotonic() + 60
        while not (args.mailbox / 'told').exists() and time.monotonic() < deadline:
            time.sleep(1)
        time.sleep(1)
    withdraw(args.mailbox)
    for name in ('server.pid', 'tunnel.pid'):
        try:
            os.kill(int((args.mailbox / name).read_text()), signal.SIGTERM)
        except (OSError, ValueError):
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['open', 'wait', 'finish', 'serve'])
    parser.add_argument('--mailbox', type=Path, required=True)
    parser.add_argument('--session', type=Path)
    parser.add_argument('--public-key', type=Path)
    parser.add_argument('--revision')
    parser.add_argument('--source-repository')
    parser.add_argument('--kind', default='jvm')
    parser.add_argument('--consumer', help='what will use the hub, for the logs')
    parser.add_argument('--minutes', type=int, default=30)
    parser.add_argument('--answer-minutes', type=int, default=7)
    parser.add_argument('--local', action='store_true', help='tests only: no tunnel')
    args = parser.parse_args()
    {'open': open_mailbox, 'wait': wait, 'finish': finish, 'serve': lambda given: serve(given.mailbox)}[args.command](args)


if __name__ == '__main__':
    main()
