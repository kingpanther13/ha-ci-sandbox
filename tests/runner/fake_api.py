"""GitHub's read endpoints, answered from /test/api (artifacts.json, runs.json, <id>.zip)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re

ROOT = Path('/test/api')


class Api(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send(self, status, body=b'', **headers):
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if match := re.fullmatch(r'/blob/(\d+)', path):
            # Blob storage refuses a request that still carries the API token.
            return self.send(400) if self.headers.get('Authorization') else self.send(200, (ROOT / f'{match[1]}.zip').read_bytes())
        if self.headers.get('Authorization') != 'Bearer read-only-token':
            return self.send(401)
        if path == '/repos/o/bundles/releases/tags/v1' and (ROOT / 'release.json').exists():
            return self.send(200, (ROOT / 'release.json').read_bytes())
        if path == '/repos/o/bundles/releases/assets/77':
            return self.send(302, Location='http://127.0.0.1:9000/blob/77')
        if path == '/repos/o/r/actions/artifacts':
            return self.send(200, (ROOT / 'artifacts.json').read_bytes())
        if match := re.fullmatch(r'/repos/o/r/actions/artifacts/(\d+)/zip', path):
            return self.send(302, Location=f'http://127.0.0.1:9000/blob/{match[1]}')
        if match := re.fullmatch(r'/repos/o/r/actions/runs/(\d+)', path):
            run = json.loads((ROOT / 'runs.json').read_text()).get(match[1])
            return self.send(200, json.dumps(run).encode()) if run else self.send(404)
        self.send(404)


ThreadingHTTPServer(('127.0.0.1', 9000), Api).serve_forever()
