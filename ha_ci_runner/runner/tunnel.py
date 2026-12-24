"""Requests to a temporary tunnel's address that do not wait for its name.

A tunnel answers before its new name is known everywhere, and a resolver that is asked too early keeps
"no such name" for a while. Every tunnel name is served by the same Cloudflare addresses, so this
connects to those and names the tunnel in the TLS handshake. The certificate is checked as usual."""
import http.client
import socket
import ssl
import urllib.parse

EDGE = 'trycloudflare.com'


class EdgeConnection(http.client.HTTPSConnection):
    def connect(self):
        plain = socket.create_connection((EDGE, 443), self.timeout)
        self.sock = ssl.create_default_context().wrap_socket(plain, server_hostname=self.host)


def call(url, data=None, timeout=20):
    """(status, headers, body). Raises OSError when there is no answer: the network is down somewhere between here
    and the edge. A tunnel that is gone does answer, with status 530."""
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != '127.0.0.1' and not (parts.scheme == 'https' and parts.hostname.endswith('.' + EDGE)):
        raise OSError('not a tunnel address')
    connection = (http.client.HTTPConnection if parts.hostname == '127.0.0.1' else EdgeConnection)(parts.netloc, timeout=timeout)
    try:
        connection.request('GET' if data is None else 'POST', parts.path or '/', body=data,
                           headers={'User-Agent': 'ha-ci-runner', 'Content-Type': 'application/octet-stream'})
        response = connection.getresponse()
        body = response.read(64 * 1024)
        return response.status, response.headers, body
    except ConnectionRefusedError:
        if parts.hostname != '127.0.0.1':
            raise
        return 530, {}, b''  # what the edge says about a tunnel that is gone
    except http.client.HTTPException as error:
        raise OSError(type(error).__name__) from None
    finally:
        connection.close()
