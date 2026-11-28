"""Explicit provisioning and owner-only SQLite access."""

from contextlib import closing, contextmanager
from functools import cache
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat
from uuid import UUID, uuid4

from .errors import RegistryUnavailable, RegistryVersionError
from .schema import APPLICATION_ID, DISPATCH_SCHEMA, SCHEMA, SCHEMA_VERSION


_PROTECTED_ROOTS = (
    Path(__file__).resolve().parents[1],
    Path('/var/www'), Path('/srv/www'), Path('/srv/http'),
    Path('/usr/share/nginx/html'), Path('/usr/local/apache2/htdocs'),
)
_ANCHOR_PREFIX = b'privacy-registry-v1 '


class PrivacyRepository:
    application_id = APPLICATION_ID
    schema = SCHEMA
    schema_version = SCHEMA_VERSION

    def __init__(self, path: Path, *, web_roots: tuple[Path, ...] = ()):
        self.path = _registry_path(path, web_roots)
        with self._transaction() as db:
            self._check_integrity(db)

    def _check_integrity(self, db):
        if (db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                or db.execute('PRAGMA foreign_key_check').fetchone() is not None):
            raise RegistryUnavailable('Privacy registry integrity check failed.')
        self._check_contents(db)

    def _check_contents(self, db):
        for body, digest in db.execute('SELECT body, sha256 FROM documents'):
            if sha256(body.encode('utf-8')).hexdigest() != digest:
                raise RegistryUnavailable('Privacy document integrity check failed.')

    @classmethod
    def initialize(cls, path: Path, *, web_roots: tuple[Path, ...] = ()) -> 'PrivacyRepository':
        """Provision once in a dedicated, existing private directory."""
        path = _registry_path(path, web_roots)
        try:
            _check_directory(path.parent)
            _check_sidecars(path, require_absent=True)
            if _file_present(_anchor_path(path)) or _file_present(path):
                raise RegistryUnavailable('Privacy registry or anchor already exists.')
            identity = str(uuid4())
            _create_anchor(path, identity)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            with closing(_connect(path)) as db:
                db.executescript(
                    'BEGIN IMMEDIATE;\n'
                    f'PRAGMA application_id = {cls.application_id};\n'
                    f'PRAGMA user_version = {cls.schema_version};\n' + cls.schema
                )
                db.execute('INSERT INTO registry_identity VALUES (1, ?)', (identity,))
                cls._provision(db, path)
                db.commit()
            _sync_directory(path.parent)
        except (OSError, sqlite3.Error):
            raise RegistryUnavailable('Could not initialize a new privacy registry.') from None
        return cls(path, web_roots=web_roots)

    @classmethod
    def _provision(cls, db, path):
        pass

    def identity(self) -> str:
        with self._transaction() as db:
            return db.execute('SELECT registry_id FROM registry_identity').fetchone()[0]

    @contextmanager
    def _transaction(self, *, write: bool = False):
        try:
            _check_directory(self.path.parent)
            identity = _read_anchor(self.path)
            if not _file_present(self.path):
                raise RegistryUnavailable('Required privacy registry is missing. Restore it from backup.')
            _check_sidecars(self.path)
            with closing(_connect(self.path)) as db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                if db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
                    raise RegistryUnavailable('Unexpected privacy registry journal mode.')
                if db.execute('PRAGMA application_id').fetchone()[0] != self.application_id:
                    raise RegistryUnavailable('Unrecognized or partially initialized privacy registry.')
                if db.execute('PRAGMA user_version').fetchone()[0] != self.schema_version:
                    raise RegistryVersionError('Unsupported privacy registry schema version.')
                if _schema_catalog(db) != _expected_catalog(self.schema):
                    raise RegistryUnavailable('Unexpected privacy registry schema.')
                if db.execute('SELECT singleton, registry_id FROM registry_identity').fetchall() != [(1, identity)]:
                    raise RegistryUnavailable('Privacy registry does not match its anchor.')
                yield db
                db.commit()
        except (OSError, sqlite3.Error, UnicodeError):
            raise RegistryUnavailable('Privacy registry is unavailable.') from None


class DispatchRepository(PrivacyRepository):
    """A separately provisioned authority for consent and dispatch decisions."""

    schema = SCHEMA + DISPATCH_SCHEMA
    schema_version = 3

    @classmethod
    def _provision(cls, db, path):
        from .journal_checkpoint import create_checkpoint
        create_checkpoint(db, path)

    @contextmanager
    def _transaction(self, *, write=False):
        from .journal_checkpoint import journal_guard
        # The journal checkpoint advances before SQLite commit. A RESERVED lock
        # serializes validation with writes across processes.
        with super()._transaction(write=True) as db, journal_guard(db, self.path, write=write):
            yield db


class WorkingPrivacyRepository(DispatchRepository):
    """Working consents are isolated from every synthetic registry."""

    application_id = 0x50525731

    @contextmanager
    def _transaction(self, *, write=False):
        from .working_owner import working_access

        try:
            with working_access(self.path) as owner, super()._transaction(write=write) as db:
                if owner is not None and owner.identity is not None:
                    if db.execute('SELECT registry_id FROM registry_identity').fetchone() != (owner.identity,):
                        raise RegistryUnavailable('Working registry identity changed.')
                    self._check_integrity(db)
                yield db
        except OSError:
            raise RegistryUnavailable('Working registry is unavailable to this process.') from None


class PostcardPilotRepository(DispatchRepository):
    """This authority is deliberately unusable by working gates."""

    application_id = 0x50525031


def _schema_catalog(db):
    return tuple(db.execute(
        """SELECT type, name, tbl_name, sql FROM sqlite_schema
           WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name"""
    ))


@cache
def _expected_catalog(schema):
    # Let the same SQLite runtime normalize the shipped DDL and the on-disk schema.
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(schema)
        return _schema_catalog(db)


def _registry_path(path: Path, web_roots: tuple[Path, ...]) -> Path:
    path = Path(path).absolute()
    try:
        resolved = path.resolve()
        protected = any(resolved.is_relative_to(root.resolve())
                        for root in (*_PROTECTED_ROOTS, *map(Path, web_roots)))
    except (OSError, RuntimeError):
        raise RegistryUnavailable('Invalid privacy registry location.') from None
    if protected or path.name in {'database.sqlite3', 'private_media.sqlite3'}:
        raise RegistryUnavailable('Privacy registry must be separate from application and public data.')
    return path


def _anchor_path(path: Path) -> Path:
    return path.with_name(path.name + '.required')


def _create_anchor(path: Path, identity: str) -> None:
    fd = os.open(_anchor_path(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as file:
        file.write(_ANCHOR_PREFIX + identity.encode('ascii') + b'\n')
        file.flush()
        os.fsync(file.fileno())
    _sync_directory(path.parent)


def _read_anchor(path: Path) -> str:
    anchor = _anchor_path(path)
    if not _file_present(anchor):
        raise RegistryUnavailable('Privacy registry anchor is missing.')
    with os.fdopen(os.open(anchor, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        _check_file(os.fstat(file.fileno()))
        contents = file.read(len(_ANCHOR_PREFIX) + 38)
    try:
        identity = contents[len(_ANCHOR_PREFIX):-1].decode('ascii')
        if (contents != _ANCHOR_PREFIX + identity.encode('ascii') + b'\n'
                or str(UUID(identity)) != identity):
            raise ValueError
    except ValueError:
        raise RegistryUnavailable('Invalid or partial privacy registry anchor.') from None
    return identity


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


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


def _check_file(attrs: os.stat_result) -> None:
    if (not stat.S_ISREG(attrs.st_mode) or attrs.st_uid != os.geteuid()
            or attrs.st_nlink != 1 or stat.S_IMODE(attrs.st_mode) != 0o600):
        raise RegistryUnavailable('Privacy registry requires owner-only regular files.')


def _file_present(path: Path) -> bool:
    try:
        _check_file(path.lstat())
    except FileNotFoundError:
        return False
    return True


def _check_sidecars(path: Path, *, require_absent: bool = False) -> None:
    for suffix in ('-journal', '-wal', '-shm'):
        if _file_present(path.with_name(path.name + suffix)) and (require_absent or suffix != '-journal'):
            raise RegistryUnavailable('Unexpected privacy registry sidecar.')
