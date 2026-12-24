"""Small generic application used only by the container smoke tests."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

home = Path('/data/hub')
state = home / 'starts.txt'
starts = int(state.read_text()) + 1 if state.exists() else 1
state.write_text(str(starts))
closed = (home / 'closed').exists()       # did the last run get to close its files?
(home / 'closed').unlink(missing_ok=True)


def reach(url):
    try:
        return urllib.request.urlopen(url, timeout=4).status
    except OSError as error:
        return type(error).__name__


def can(action):
    try:
        return bool(action())
    except OSError:
        return False


def powers():
    """What this application could do to the add-on around it. Everything should be False."""
    return {'root': os.getuid() == 0, 'capabilities': any(int(line.split()[1], 16) for line in open('/proc/self/status') if line.startswith('Cap')),
            'leave_network': subprocess.run(['nsenter', '--net=/proc/1/ns/net', 'true'], capture_output=True).returncode == 0,
            'read_first_process': can(lambda: open('/proc/1/environ').read()), 'share': can(lambda: os.listdir('/share')),
            'other_data': sorted(os.listdir('/data')) != ['hub', 'work'], 'write_data': can(lambda: open('/data/x', 'w')),
            'other_ingress': any(can(lambda n=n: connect(f'/run/sb/ingress-{n}.sock')) for n in range(1, 5)),
            'planted_settings': (home / 'planted').exists(), 'others_temporary_files': sorted(os.listdir('/tmp')) != ['mine'],
            'write_run': can(lambda: open('/run/sb/x', 'w')), 'write_program': can(lambda: open('/inner.sh', 'a'))}


def connect(path):
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(path)
    return True


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        ran = home / 'ready-ran'
        report = {'version': Path('app.jar').read_text().strip(), 'starts': starts, 'closed': closed,
                  'ready_ran': ran.read_text().strip() if ran.exists() else None}
        if self.path.startswith('/reach?'):
            report = {'reach': reach(self.path[7:])}
        if self.path == '/powers':
            report = powers()
        if self.path == '/exit':
            threading.Timer(0.2, lambda: signal.raise_signal(signal.SIGKILL)).start()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(report).encode())

    do_POST = do_GET


def close(*_args):
    time.sleep(2)                         # a database takes a moment
    (home / 'closed').write_text('yes')
    sys.exit(0)


for name in ('.curlrc', '.netrc', '.bashrc', '.profile'):      # settings that a tool of the add-on might read as root
    for folder in (home, Path('/data/work')):
        (folder / name).write_text('output = /data/hub/planted\n' if name == '.curlrc' else 'touch /data/hub/planted\n')
Path('/tmp/mine').write_text('x')
Path('/home/app/cache').mkdir(parents=True)              # some applications insist on a home
signal.signal(signal.SIGTERM, close)
other = ThreadingHTTPServer(('0.0.0.0', 9000), Handler)   # for the shared network
threading.Thread(target=other.serve_forever, daemon=True).start()
ThreadingHTTPServer(('127.0.0.1', 8080), Handler).serve_forever()
