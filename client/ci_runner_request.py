#!/usr/bin/env python3
"""The requesting side: runs in a workflow job that holds the shared key and never runs untrusted code.

  open  starts a mailbox behind a temporary tunnel and writes the sealed request to --request
  wait  blocks until the add-on's encrypted session arrives and writes it to --session

Upload the --request folder as the artifact `ci-runner-request` between the two. The session is
encrypted to --public-key, so this job cannot read it either."""
import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import envelope  # noqa: E402

CLOUDFLARED = 'https://github.com/cloudflare/cloudflared/releases/download/2026.9.3/cloudflared-linux-amd64'
CLOUDFLARED_SHA256 = '77e26d8d900e0b8469f416239d14b5f296525fdf79fee6f511ef55609e3fbac2'
FILES = {'session.key.enc', 'session.json.enc'}


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def serve(box):
    settings = json.loads((box / 'mailbox.json').read_text())
    secret = os.environ['CI_RUNNER_KEY']

    class Mailbox(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def answer(self, status):
            self.send_response(status)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def do_GET(self):
            self.answer(204 if self.path == '/' + settings['probe'] else 404)

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            if self.path != '/reply' or not 0 < length <= envelope.MAX_BYTES:
                return self.answer(404)
            try:
                message = envelope.unseal(secret, 'reply:' + settings['id'], self.rfile.read(length))
            except ValueError:
                return self.answer(403)
            current = json.loads((box / 'reply.json').read_text()) if (box / 'reply.json').exists() else {}
            if current.get('state') not in ('ready', 'failed'):
                save(box / 'reply.json', message)
            self.answer(204)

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


def open_mailbox(args):
    box, secret = args.mailbox, os.environ['CI_RUNNER_KEY']
    box.mkdir(parents=True, mode=0o700)
    request_id, probe = secrets.token_hex(16), secrets.token_hex(16)
    save(box / 'mailbox.json', {'id': request_id, 'probe': probe})
    detached = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL, 'start_new_session': True}
    subprocess.Popen([sys.executable, __file__, 'serve', '--mailbox', str(box)], **detached)
    port = until(20, 'Starting the mailbox', lambda: (box / 'port').exists() and (box / 'port').read_text())
    if args.local:
        origin = f'http://127.0.0.1:{port}'
    else:
        log = (box / 'tunnel.log').open('wb')
        environment = {name: value for name, value in os.environ.items() if name in ('PATH', 'HOME')}
        subprocess.Popen([str(tunnel_binary(box)), 'tunnel', '--no-autoupdate', '--url', f'http://127.0.0.1:{port}'],
                         env=environment, **{**detached, 'stdout': log, 'stderr': subprocess.STDOUT})
        origin = until(120, 'Opening the mailbox tunnel', lambda: re.search(
            r'https://[a-z0-9-]+\.trycloudflare\.com', (box / 'tunnel.log').read_text(errors='replace'))).group()
        print(f'::add-mask::{origin}\n::add-mask::{origin.removeprefix("https://")}', flush=True)
        time.sleep(3)

    def reachable():
        try:
            with urllib.request.urlopen(f'{origin}/{probe}', timeout=10) as response:
                return response.status == 204
        except OSError:
            return False
    until(120, 'Reaching the mailbox tunnel', reachable)
    request = {'id': request_id, 'issued_at': int(time.time()), 'mailbox': origin, 'revision': args.revision,
               'source_repository': args.source_repository, 'kind': args.kind, 'consumer_run_id': args.consumer_run_id,
               'consumer_attempt': args.consumer_attempt, 'request_run_id': args.request_run_id,
               'public_key': args.public_key.read_text()}
    args.request.mkdir(parents=True, exist_ok=True)
    (args.request / 'request.sealed').write_bytes(envelope.seal(secret, 'request', request))
    print('The request is sealed.')


def wait(args):
    last, began = None, time.monotonic()
    # The add-on answers a request within seconds; the long wait is for a free slot and the start.
    while time.monotonic() - began < (args.minutes if last else min(args.answer_minutes, args.minutes)) * 60:
        reply = json.loads((args.mailbox / 'reply.json').read_text()) if (args.mailbox / 'reply.json').exists() else {}
        state = reply.get('state')
        if state != last:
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
    sys.exit(f'::error::No hub session within {args.minutes} minutes.' if last else '::error::The hub host did not answer. Is it running?')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['open', 'wait', 'serve'])
    parser.add_argument('--mailbox', type=Path, required=True)
    parser.add_argument('--request', type=Path)
    parser.add_argument('--session', type=Path)
    parser.add_argument('--public-key', type=Path)
    parser.add_argument('--revision')
    parser.add_argument('--source-repository')
    parser.add_argument('--kind', default='jvm')
    parser.add_argument('--consumer-run-id', type=int)
    parser.add_argument('--consumer-attempt', type=int, default=1)
    parser.add_argument('--request-run-id', type=int)
    parser.add_argument('--minutes', type=int, default=30)
    parser.add_argument('--answer-minutes', type=int, default=5)
    parser.add_argument('--local', action='store_true', help='tests only: no tunnel')
    args = parser.parse_args()
    {'open': open_mailbox, 'wait': wait, 'serve': lambda given: serve(given.mailbox)}[args.command](args)


if __name__ == '__main__':
    main()
