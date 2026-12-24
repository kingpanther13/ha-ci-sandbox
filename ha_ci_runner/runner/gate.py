"""The only way in from a run's tunnel: one URL prefix, relayed to that run's application socket.

Runs as its own user with an empty environment. It can open its own slot's results folder and nothing
else of the add-on, so a slot that replaces its socket with a link gains nothing."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sys
import threading

HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer',
       'transfer-encoding', 'upgrade', 'host', 'cookie', 'set-cookie'}
MAX_BODY = 8 * 1024 * 1024


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__('localhost', timeout=180)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Gate(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 200

    def log_message(self, *_args):
        pass  # Paths carry the application's token.

    def refuse(self, status):
        self.send_response(status)
        self.send_header('X-Runner-Gate', self.server.nonce)
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True

    def target(self):
        """(socket, prefix) once the application is ready. The add-on writes the file; until then nothing passes."""
        if self.server.target is None:
            try:
                with open(self.server.target_file, encoding='ascii') as stream:
                    self.server.target = tuple(json.load(stream))
            except OSError:
                return None, None
        return self.server.target

    def relay(self):
        path = self.path
        socket_path, prefix = self.target()
        if prefix is None or not path.startswith(prefix) or '/..' in path or '/.' in path or '%2e' in path.lower() \
                or '%2f' in path.lower() or '\\' in path or '//' in path.split('?', 1)[0]:
            return self.refuse(404)
        if self.headers.get('Upgrade') or self.headers.get('Transfer-Encoding'):
            return self.refuse(501)
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return self.refuse(400)
        if not 0 <= length <= MAX_BODY:
            return self.refuse(413)
        if not self.server.places.acquire(timeout=30):
            return self.refuse(503)
        upstream = UnixConnection(socket_path)
        started = False
        try:
            headers = {name: value for name, value in self.headers.items()
                       if name.lower() not in HOP and not name.lower().startswith(('cf-', 'x-forwarded-', 'cdn-'))}
            upstream.request(self.command, path, body=self.rfile.read(length) if length else None, headers=headers)
            response = upstream.getresponse()
            body = response.read(64 * 1024 * 1024)
            self.send_response(response.status)
            started = True
            for name, value in response.getheaders():
                if name.lower() not in HOP | {'content-length'}:
                    self.send_header(name, value)
            self.send_header('Content-Length', response.getheader('Content-Length', str(len(body)))
                             if self.command == 'HEAD' else str(len(body)))
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)
        except (OSError, http.client.HTTPException):
            if not started:
                self.refuse(502)
            self.close_connection = True
        finally:
            upstream.close()
            self.server.places.release()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = relay


def main():
    port, target_file, nonce = sys.argv[1:4]
    server = ThreadingHTTPServer(('127.0.0.1', int(port)), Gate)
    server.daemon_threads = True
    server.target_file, server.target, server.nonce = target_file, None, nonce
    server.places = threading.BoundedSemaphore(24)
    server.serve_forever()


if __name__ == '__main__':
    main()
