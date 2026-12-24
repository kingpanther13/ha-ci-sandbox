"""Sealed messages between a workflow's trusted job and this add-on: AES-256-CBC, then HMAC-SHA256,
with keys derived from the shared secret. The same file runs on both sides; it needs openssl only."""
import hashlib
import hmac
import json
import os
import subprocess

MAGIC = b'HCR1'
MAX_BYTES = 32 * 1024 * 1024  # results travel in one message


class EnvelopeError(ValueError):
    pass


def _key(secret, use, purpose):
    if len(secret) < 32:
        raise EnvelopeError('The shared key must be at least 32 characters')
    return hmac.new(secret.encode(), f'{use}:{purpose}'.encode(), hashlib.sha256)


def _openssl(secret, purpose, data, *extra):
    result = subprocess.run(['openssl', 'enc', '-aes-256-cbc', '-pbkdf2', '-pass', 'env:ENVELOPE_KEY', *extra],
                            input=data, capture_output=True,
                            env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                                 'ENVELOPE_KEY': _key(secret, 'encrypt', purpose).hexdigest()})
    if result.returncode:
        raise EnvelopeError('openssl refused the message')
    return result.stdout


def _tag(secret, purpose, ciphertext):
    return hmac.new(_key(secret, 'sign', purpose).digest(), ciphertext, hashlib.sha256).digest()


def seal(secret, purpose, message):
    ciphertext = _openssl(secret, purpose, json.dumps(message, separators=(',', ':')).encode(), '-salt')
    if len(ciphertext) > MAX_BYTES - 64:
        raise EnvelopeError('The message is too large')
    return MAGIC + _tag(secret, purpose, ciphertext) + ciphertext


def unseal(secret, purpose, data):
    if len(data) > MAX_BYTES or not data.startswith(MAGIC) or len(data) < 52:
        raise EnvelopeError('Not a sealed message')
    tag, ciphertext = data[4:36], data[36:]
    if not hmac.compare_digest(tag, _tag(secret, purpose, ciphertext)):
        raise EnvelopeError('The message was not sealed with this key')
    message = json.loads(_openssl(secret, purpose, ciphertext, '-d'))
    if not isinstance(message, dict):
        raise EnvelopeError('The message is not an object')
    return message
