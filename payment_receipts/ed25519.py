"""Domain-separated Ed25519 permits using the Linux OpenSSL runtime."""

from contextlib import contextmanager
import hashlib
import hmac
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryFile

from .guard import PaymentAuthorizationError, encode


PREFIX = 'ed25519:'
SIGNATURE = re.compile(r'ed25519:[0-9a-f]{128}')
OPENSSL = '/usr/bin/openssl'


@contextmanager
def _buffer(data):
    with TemporaryFile() as file:
        file.write(data)
        file.flush()
        file.seek(0)
        yield file.fileno()


@contextmanager
def _key(path, *, private):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as file:
            info = os.fstat(fd)
            denied = 0o077 if private else 0o022
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & denied
                    or (private and info.st_uid != os.geteuid()) or not 1 <= info.st_size <= 1024):
                raise PaymentAuthorizationError('Invalid permit key permissions')
            yield file
    except OSError as exc:
        raise PaymentAuthorizationError('Permit key unavailable') from exc


def _pin(file):
    pin = PREFIX + hashlib.sha256(file.read(1025)).hexdigest()
    file.seek(0)
    return pin


def public_pin(path):
    with _key(path, private=False) as file:
        return _pin(file)


def _run(arguments, descriptors):
    try:
        return subprocess.run([OPENSSL, *arguments], pass_fds=descriptors, timeout=3,
                              stdin=subprocess.DEVNULL, capture_output=True, check=False,
                              env={'OPENSSL_CONF': '/dev/null'})
    except (OSError, subprocess.SubprocessError) as exc:
        raise PaymentAuthorizationError('Ed25519 provider unavailable') from exc


def message(claims):
    return b'Bot-Max\0Payment Core\0ed25519-permit-v1\0' + encode(claims)


def sign(private_path: Path, claims):
    with _key(private_path, private=True) as file, _buffer(message(claims)) as body:
        key = file.fileno()
        result = _run(['pkeyutl', '-sign', '-rawin', '-inkey', f'/proc/self/fd/{key}',
                       '-in', f'/proc/self/fd/{body}'], (key, body))
    if result.returncode or len(result.stdout) != 64:
        raise PaymentAuthorizationError('Ed25519 signing failed')
    return PREFIX + result.stdout.hex()


def verify(public_path: Path, pin, claims, permit):
    if not SIGNATURE.fullmatch(permit):
        return False
    signature = bytes.fromhex(permit[len(PREFIX):])
    with _key(public_path, private=False) as file:
        if not hmac.compare_digest(_pin(file), pin):
            raise PaymentAuthorizationError('Wrong permit verification key')
        key = file.fileno()
        with _buffer(message(claims)) as body, _buffer(signature) as proof:
            result = _run(['pkeyutl', '-verify', '-pubin', '-rawin', '-inkey', f'/proc/self/fd/{key}',
                           '-in', f'/proc/self/fd/{body}', '-sigfile', f'/proc/self/fd/{proof}'], (key, body, proof))
    return result.returncode == 0
