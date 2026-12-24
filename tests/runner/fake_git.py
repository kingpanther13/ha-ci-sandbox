"""Anonymous git's ls-refs for o/r, answered from /test/refs.txt."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Git(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        asked = self.rfile.read(int(self.headers['Content-Length'])).decode()
        good = (self.path == '/o/r.git/git-upload-pack' and self.headers.get('Git-Protocol') == 'version=2'
                and not self.headers.get('Authorization') and asked.endswith('ref-prefix refs/ci-runner/\n0000'))
        body = b''
        for name in Path('/test/refs.txt').read_text().split():
            line = f'{"a" * 40} refs/ci-runner/{name}\n'
            body += f'{len(line) + 4:04x}{line}'.encode()
        self.send_response(200 if good else 400)
        self.end_headers()
        self.wfile.write(body + b'0000')


ThreadingHTTPServer(('127.0.0.1', 9000), Git).serve_forever()
