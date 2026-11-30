"""Rollback detection for v3 consent and dispatch journals."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os

from .errors import RegistryUnavailable
from .pilot_repository import _persist, _replace_checkpoint
from .repository import _check_file, _sync_directory


_TABLES = ('consent_events', 'dispatch_events')
_EMPTY = (0, 0, bytes(32))


def _extend(db, table, head=_EMPTY):
    last, count, digest = head
    rows = (db.execute(f'SELECT * FROM {table} ORDER BY id') if not count
            else db.execute(f'SELECT * FROM {table} WHERE id > ? ORDER BY id', (last,)))
    for row in rows:
        if row[0] <= last:
            raise RegistryUnavailable('Journal order is invalid.')
        encoded = json.dumps(row, ensure_ascii=True, separators=(',', ':')).encode('ascii')
        digest = sha256(digest + encoded).digest()
        last = row[0]
        count += 1
    return last, count, digest


def _record(db, heads):
    identity = db.execute('SELECT registry_id FROM registry_identity').fetchone()[0]
    values = [[last, count, digest.hex()] for last, count, digest in heads]
    return (json.dumps(['privacy-v3-journals', identity, *values], separators=(',', ':')) + '\n').encode('ascii')


def _path(path):
    return path.with_name(path.name + '.journals-checkpoint')


def create_checkpoint(db, path):
    guard = _path(path)
    fd = os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as file:
        _persist(file, _record(db, tuple(_extend(db, table) for table in _TABLES)))
    _sync_directory(guard.parent)


@contextmanager
def journal_guard(db, path, *, write):
    guard = _path(path)
    _check_file(guard.lstat())
    heads = tuple(_extend(db, table) for table in _TABLES)
    before = _record(db, heads)
    with os.fdopen(os.open(guard, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        _check_file(os.fstat(file.fileno()))
        if file.read(len(before) + 1) != before:
            raise RegistryUnavailable('Working journals require reconciliation.')
    yield
    if write:
        after = _record(db, tuple(_extend(db, table, head) for table, head in zip(_TABLES, heads, strict=True)))
        if after != before:
            _replace_checkpoint(guard, after)
