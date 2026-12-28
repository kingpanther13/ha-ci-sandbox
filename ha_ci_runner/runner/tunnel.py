"""Requests to a mailbox through its permanent Cloudflare tunnel, which Cloudflare Access guards."""
import http.client
import re
import urllib.parse

allowed = {}  # 'hosts': what the tunnels' names look like, 'headers': what Access asks for


def configure(hosts, client_id, client_secret):
    """hosts is one name, whose first part may end in a *. The credentials go to matching names only."""
    if not re.fullmatch(r'[a-z0-9-]+\*?(\.[a-z0-9-]+){2,}', hosts):
        raise ValueError('the tunnels need one host name such as name-*.example.com')
    allowed.update(hosts=re.compile(re.escape(hosts).replace(r'\*', '[a-z0-9-]+')),
                   headers={'CF-Access-Client-Id': client_id, 'CF-Access-Client-Secret': client_secret})


def known(host):
    return bool(allowed and allowed['hosts'].fullmatch(host))


def call(url, data=None, timeout=20):
    """(status, headers, body). Raises OSError when there is no answer: the network is down somewhere between here
    and Cloudflare. For a tunnel that is gone Cloudflare does answer, with status 502 or 530."""
    parts = urllib.parse.urlsplit(url)
    local = parts.hostname == '127.0.0.1'
    if not local and not (parts.scheme == 'https' and known(parts.netloc)):
        raise OSError('not a tunnel address')
    connection = (http.client.HTTPConnection if local else http.client.HTTPSConnection)(parts.netloc, timeout=timeout)
    try:
        connection.request('GET' if data is None else 'POST', parts.path or '/', body=data,
                           headers={'User-Agent': 'ha-ci-runner', 'Content-Type': 'application/octet-stream'} | ({} if local else allowed['headers']))
        response = connection.getresponse()
        body = response.read(64 * 1024)
        return response.status, response.headers, body
    except ConnectionRefusedError:
        if not local:
            raise
        return 530, {}, b''  # what Cloudflare says about a tunnel that is gone
    except http.client.HTTPException as error:
        raise OSError(type(error).__name__) from None
    finally:
        connection.close()
