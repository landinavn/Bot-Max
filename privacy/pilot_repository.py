"""External journal checkpoint for the isolated MAX pilot."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .errors import RegistryUnavailable
from .repository import PrivacyRepository, _check_file, _sync_directory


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
                    _persist(file, _checkpoint(db))
                _sync_directory(repository.path.parent)
        except OSError:
            raise RegistryUnavailable('Could not prepare MAX pilot checkpoint.') from None
        return cls(path, web_roots=web_roots)

    @contextmanager
    def _transaction(self, *, write: bool = False):
        with super()._transaction(write=write) as db:
            guard = _guard_path(self.path)
            before = _checkpoint(db)
            try:
                _check_file(guard.lstat())
                with os.fdopen(os.open(guard, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
                    _check_file(os.fstat(file.fileno()))
                    if file.read(len(before) + 1) != before:
                        raise RegistryUnavailable('MAX pilot journal requires reconciliation.')
                yield db
                if write:
                    after = _checkpoint(db)
                    if after != before:
                        _replace_checkpoint(guard, after)
            except OSError:
                raise RegistryUnavailable('MAX pilot checkpoint is unavailable.') from None


def _guard_path(path: Path) -> Path:
    return path.with_name(path.name + '.max-checkpoint')


def _checkpoint(db) -> bytes:
    identity = db.execute('SELECT registry_id FROM registry_identity').fetchone()[0]
    event = db.execute('SELECT * FROM consent_events ORDER BY id DESC LIMIT 1').fetchone()
    digest = sha256(json.dumps(event, ensure_ascii=True, separators=(',', ':')).encode('ascii')).hexdigest()
    event_id = event[0] if event else 0
    return f'privacy-max-v1 {identity} {event_id} {digest}\n'.encode('ascii')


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
