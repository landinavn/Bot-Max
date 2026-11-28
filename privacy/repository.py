"""Explicit provisioning and owner-only SQLite access."""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import stat

from .errors import RegistryUnavailable, RegistryVersionError
from .schema import APPLICATION_ID, SCHEMA, SCHEMA_OBJECTS, SCHEMA_VERSION


class PrivacyRepository:
    def __init__(self, path: Path):
        self.path = Path(path).absolute()
        with self._transaction() as db:
            if (db.execute('PRAGMA quick_check').fetchall() != [('ok',)]
                    or db.execute('PRAGMA foreign_key_check').fetchone() is not None):
                raise RegistryUnavailable('Privacy registry integrity check failed.')

    @classmethod
    def initialize(cls, path: Path) -> 'PrivacyRepository':
        """Provision a new registry in an existing private directory."""
        path = Path(path).absolute()
        try:
            _check_directory(path.parent)
            _check_sidecars(path, require_absent=True)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            db = _connect(path)
            try:
                db.executescript(
                    'BEGIN IMMEDIATE;\n'
                    f'PRAGMA application_id = {APPLICATION_ID};\n'
                    f'PRAGMA user_version = {SCHEMA_VERSION};\n'
                    + SCHEMA + '\nCOMMIT;'
                )
            finally:
                db.close()
        except (OSError, sqlite3.Error):
            raise RegistryUnavailable('Could not initialize a new privacy registry.') from None
        return cls(path)

    @contextmanager
    def _transaction(self, *, write: bool = False):
        try:
            _check_directory(self.path.parent)
            _check_file(self.path)
            _check_sidecars(self.path)
            db = _connect(self.path)
            try:
                if db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
                    raise RegistryUnavailable('Unexpected privacy registry journal mode.')
                if db.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID:
                    raise RegistryUnavailable('Unrecognized privacy registry.')
                if db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
                    raise RegistryVersionError('Unsupported privacy registry schema version.')
                objects = {row[0] for row in db.execute('SELECT name FROM sqlite_schema')}
                if not SCHEMA_OBJECTS <= objects:
                    raise RegistryUnavailable('Incomplete privacy registry schema.')
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
                db.commit()
            finally:
                db.close()
        except (OSError, sqlite3.Error):
            raise RegistryUnavailable('Privacy registry is unavailable.') from None


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=5, isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys = ON')
        db.execute('PRAGMA trusted_schema = OFF')
        db.execute('PRAGMA recursive_triggers = ON')
        db.execute('PRAGMA temp_store = MEMORY')
        db.execute('PRAGMA synchronous = FULL')
    except sqlite3.Error:
        db.close()
        raise
    return db


def _check_directory(path: Path) -> None:
    attrs = path.lstat()
    if (path.resolve(strict=True) != path or not stat.S_ISDIR(attrs.st_mode)
            or attrs.st_uid != os.geteuid() or stat.S_IMODE(attrs.st_mode) != 0o700):
        raise RegistryUnavailable('Privacy registry requires an owner-only directory.')


def _check_file(path: Path) -> None:
    attrs = path.lstat()
    if (not stat.S_ISREG(attrs.st_mode) or attrs.st_uid != os.geteuid()
            or attrs.st_nlink != 1 or stat.S_IMODE(attrs.st_mode) != 0o600):
        raise RegistryUnavailable('Privacy registry requires owner-only regular files.')


def _check_sidecars(path: Path, *, require_absent: bool = False) -> None:
    for suffix in ('-journal', '-wal', '-shm'):
        sidecar = path.with_name(path.name + suffix)
        try:
            _check_file(sidecar)
        except FileNotFoundError:
            continue
        if require_absent or suffix != '-journal':
            raise RegistryUnavailable('Unexpected privacy registry sidecar.')
