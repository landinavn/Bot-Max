"""External journal checkpoint for the isolated MAX pilot."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .errors import RegistryUnavailable
from .repository import PrivacyRepository, _check_file, _sync_directory


MAX_PILOT_EVENTS = 10_000


class PilotRepository(PrivacyRepository):
    """Reject snapshots older than the last acknowledged pilot journal write."""

    @classmethod
    def prepare_empty(cls, path: Path, *, web_roots: tuple[Path, ...] = ()) -> 'PilotRepository':
        repository = PrivacyRepository(path, web_roots=web_roots)
        try:
            with repository._transaction(write=True) as db:
                if db.execute('SELECT 1 FROM consent_events LIMIT 1').fetchone():
                    raise RegistryUnavailable('Cannot prepare a checkpoint for an existing consent journal.')
                guard = _guard_path(repository.path)
                fd = os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as file:
                    _persist(file, _checkpoint(db, _extend_chain(db)))
                _sync_directory(repository.path.parent)
        except OSError:
            raise RegistryUnavailable('Could not prepare MAX pilot checkpoint.') from None
        return cls(path, web_roots=web_roots)

    @contextmanager
    def _transaction(self, *, write: bool = False):
        with super()._transaction(write=write) as db:
            guard = _guard_path(self.path)
            head = _extend_chain(db)
            before = _checkpoint(db, head)
            try:
                _check_file(guard.lstat())
                with os.fdopen(os.open(guard, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
                    _check_file(os.fstat(file.fileno()))
                    if file.read(len(before) + 1) != before:
                        raise RegistryUnavailable('MAX pilot journal requires reconciliation.')
                yield db
                if write:
                    after = _checkpoint(db, _extend_chain(db, head))
                    if after != before:
                        _replace_checkpoint(guard, after)
            except OSError:
                raise RegistryUnavailable('MAX pilot checkpoint is unavailable.') from None


def _guard_path(path: Path) -> Path:
    return path.with_name(path.name + '.max-checkpoint')


@dataclass(frozen=True)
class JournalHead:
    event_id: int = 0
    count: int = 0
    digest: bytes = bytes(32)


def _extend_chain(db, head: JournalHead = JournalHead()) -> JournalHead:
    event_id, count, digest = head.event_id, head.count, head.digest
    rows = (db.execute('SELECT * FROM consent_events ORDER BY id') if not count
            else db.execute('SELECT * FROM consent_events WHERE id > ? ORDER BY id', (event_id,)))
    for row in rows:
        if row[0] <= event_id:
            raise RegistryUnavailable('Invalid MAX pilot journal order.')
        count += 1
        if count > MAX_PILOT_EVENTS:
            raise RegistryUnavailable('MAX pilot journal capacity reached.')
        encoded = json.dumps(row, ensure_ascii=True, separators=(',', ':')).encode('ascii')
        digest = sha256(digest + encoded).digest()
        event_id = row[0]
    return JournalHead(event_id, count, digest)


def _checkpoint(db, head: JournalHead) -> bytes:
    identity = db.execute('SELECT registry_id FROM registry_identity').fetchone()[0]
    return f'privacy-max-v2 {identity} {head.event_id} {head.count} {head.digest.hex()}\n'.encode('ascii')


def _persist(file, data):
    file.write(data)
    file.flush()
    os.fsync(file.fileno())


def _replace_checkpoint(path, data):
    # Advance before the outer SQLite commit. A crash can block the pilot safely.
    with NamedTemporaryFile(dir=path.parent, prefix='.max-checkpoint-', delete=False) as file:
        candidate = Path(file.name)
        try:
            _persist(file, data)
            os.replace(candidate, path)
            _sync_directory(path.parent)
        finally:
            candidate.unlink(missing_ok=True)
