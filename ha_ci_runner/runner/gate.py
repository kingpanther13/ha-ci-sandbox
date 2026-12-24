"""The only way from a run's tests to its application: one URL prefix, relayed from one socket to another.

Runs as its own user with an empty environment. It can open its own slot's results folder and nothing
else of the add-on, so an application that replaces its socket with a link gains nothing."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import socket
import struct
import sys
import threading

HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer',
       'transfer-encoding', 'upgrade', 'host', 'cookie', 'set-cookie'}
HEADER = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
MAX_BODY = 8 * 1024 * 1024
MAX_RESPONSE = 64 * 1024 * 1024


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, owner):
        super().__init__('localhost', timeout=180)
        self.path, self.owner = path, owner

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)
        # The application could have replaced its socket with a link to one of the add-on's own.
        _pid, uid, _gid = struct.unpack('3i', self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != self.owner:
            raise ConnectionRefusedError('not the application')


class Gate(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 200

    def log_message(self, *_args):
        pass  # Paths carry the application's token.

    def refuse(self, status):
        self.send_response(status)
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True

    def relay(self):
        path = self.path
        if not path.startswith(self.server.prefix) or '/..' in path or '/.' in path or '%2e' in path.lower() \
                or '%2f' in path.lower() or '\\' in path or '//' in path.split('?', 1)[0]:
            return self.refuse(404)
        if self.headers.get('Upgrade') or self.headers.get('Transfer-Encoding'):
            return self.refuse(501)
        # Nothing the application could read differently goes through: a second request hidden behind an
        # unclear length or header would skip the check above.
        lengths = self.headers.get_all('Content-Length', ['0'])
        if self.headers.defects or len(lengths) != 1 or not re.fullmatch('[0-9]{1,9}', lengths[0]) \
                or not all(HEADER.fullmatch(name) and not re.search('[\r\n\0]', value) for name, value in self.headers.items()):
            return self.refuse(400)
        length = int(lengths[0])
        if length > MAX_BODY:
            return self.refuse(413)
        if not self.server.places.acquire(timeout=30):
            return self.refuse(503)
        upstream = UnixConnection(self.server.application, self.server.owner)
        started = False
        try:
            headers = {name: value for name, value in self.headers.items()
                       if name.lower() not in HOP | {'content-length'}}
            body = self.rfile.read(length)
            if len(body) != length:
                return self.refuse(400)
            # http.client states the length of what was read; one request per connection.
            upstream.request(self.command, path, body=body or None, headers=headers | {'Connection': 'close'})
            response = upstream.getresponse()
            body = response.read(MAX_RESPONSE + 1)
            # http.client does not mind a short body; the tests must not take one for a complete answer.
            announced = response.getheader('Content-Length')
            if self.command != 'HEAD' and (len(body) > MAX_RESPONSE or announced and response.status not in (204, 304) and int(announced) != len(body)):
                return self.refuse(502)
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
        except (OSError, ValueError, http.client.HTTPException):
            if not started:
                self.refuse(502)
            self.close_connection = True
        finally:
            upstream.close()
            self.server.places.release()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = relay


class UnixServer(ThreadingHTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True
    request_queue_size = 64

    def server_bind(self):
        self.socket.bind(self.server_address)
        os.chmod(self.server_address, 0o660)
        self.server_name, self.server_port = 'gate', 0


def main():
    listen, application, prefix, owner = sys.argv[1:5]
    server = UnixServer(listen, Gate)
    server.application, server.prefix, server.owner, server.places = application, prefix, int(owner), threading.BoundedSemaphore(24)
    server.serve_forever()


if __name__ == '__main__':
    main()
