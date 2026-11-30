"""One explicit owner for live working gates and trusted withdrawals."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
from threading import Lock, current_thread
from uuid import uuid4

from .errors import RegistryUnavailable
from .registry_executor import RegistryBusy, RegistryExecutor
from .repository import (
    WorkingPrivacyRepository, _anchor_path, _check_directory, _check_file, _sync_directory,
)
from .service import PrivacyService


_current = None
_lifecycle = Lock()


def owner_for(path):
    owner = _current
    if path is not None and owner is not None and owner.pid == os.getpid() and owner.path == Path(path):
        return owner
    return None


def lost_online_fence(channel):
    owner = _current
    if owner is not None and owner.pid == os.getpid() and channel in owner.channels:
        owner._held = True
        return True
    return False


def _open_anchor(path):
    fd = os.open(_anchor_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        _check_file(os.fstat(fd))
        return fd
    except BaseException:
        os.close(fd)
        raise


def _same_file(fd, path):
    active = os.fstat(fd)
    visible = path.lstat()
    _check_file(visible)
    return (active.st_dev, active.st_ino) == (visible.st_dev, visible.st_ino)


@contextmanager
def working_access(path):
    owner = owner_for(path)
    if owner is not None and current_thread() is owner.executor._thread:
        owner.check_lease()
        yield owner
        return
    # Offline tools can keep using SQLite's integrity and locking protocol.
    # An online owner excludes them, even in a separate process.
    with shared_anchor(path):
        yield None


@contextmanager
def shared_anchor(path):
    fd = _open_anchor(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class WorkingRegistryOwner:
    """Activate explicitly in a trusted local runner, never on module import."""

    def __init__(self, path):
        from .activation_fence import FENCE_ROOT

        self.path = Path(path).absolute()
        self.directory = FENCE_ROOT / 'registry-owner'
        self.pid = os.getpid()
        self._marker = self.directory / 'running'
        self._lease = uuid4().hex.encode('ascii') + b'\n'
        self._held = False
        self._closing = False
        self._stamp = 0
        self._stamp_lock = Lock()
        self.identity = None
        self.channels = frozenset()
        self.repository = None
        self._descriptor = None

    def __enter__(self):
        global _current

        with _lifecycle:
            if _current is not None:
                raise RegistryUnavailable('A working registry owner already exists.')
            try:
                _check_directory(self.directory.parent)
                _check_directory(self.directory)
                self._descriptor = _open_anchor(self.path)
                fcntl.flock(self._descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fd = os.open(self._marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as file:
                    file.write(self._lease)
                    file.flush()
                    os.fsync(file.fileno())
                _sync_directory(self.directory)
                self.executor = RegistryExecutor()
                _current = self
                self.repository, self.identity = self.executor.submit(self._open_repository).result()
                from .activation_fence import FenceStatus, read_fence

                self.channels = frozenset(channel for channel in ('marketing', 'analytics')
                                          if read_fence(channel) == (FenceStatus.ARMED, self.identity))
            except BaseException as error:
                if _current is self:
                    _current = None
                    self.executor.close()
                if self._descriptor is not None:
                    os.close(self._descriptor)
                    self._descriptor = None
                if isinstance(error, OSError):
                    raise RegistryUnavailable('Working registry ownership requires reconciliation.') from None
                raise
        return self

    def _open_repository(self):
        repository = WorkingPrivacyRepository(self.path)
        return repository, repository.identity()

    def check_lease(self):
        try:
            _check_directory(self.directory.parent)
            _check_directory(self.directory)
            if self._descriptor is None or not _same_file(self._descriptor, _anchor_path(self.path)):
                raise RegistryUnavailable('Working registry anchor changed.')
            with os.fdopen(os.open(self._marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
                _check_file(os.fstat(file.fileno()))
                if file.read(len(self._lease) + 1) != self._lease:
                    raise RegistryUnavailable('Working registry ownership changed.')
        except (OSError, RegistryUnavailable):
            self._held = True
            raise RegistryUnavailable('Working registry owner is held.') from None

    def available(self):
        if self._held or self._closing or self.pid != os.getpid():
            return False
        try:
            self.check_lease()
        except RegistryUnavailable:
            return False
        return True

    def dispatch_stamp(self):
        with self._stamp_lock:
            return self._stamp

    def _advance_stamp(self):
        with self._stamp_lock:
            self._stamp += 1

    def can_dispatch(self, stamp):
        return (self.available() and not self.executor.withdrawal_pending()
                and self.dispatch_stamp() == stamp)

    async def run(self, function, *args):
        def job():
            if not self.available():
                raise RegistryUnavailable('Working registry owner is held.')
            try:
                return function(*args)
            except RegistryUnavailable:
                self._held = True
                raise

        return await self.executor.run(job)

    async def withdraw(self, actor, permission, scope, document, request_id):
        """Trusted, already authenticated ingress. Success means a committed receipt."""
        if self._closing or self.pid != os.getpid() or owner_for(self.path) is not self:
            raise RegistryUnavailable('Working withdrawal owner is unavailable.')

        def job():
            try:
                return PrivacyService(self.repository).revoke(actor, permission, scope, document, request_id)
            except BaseException:
                self._held = True
                raise
            finally:
                self._advance_stamp()

        self._advance_stamp()
        try:
            return await self.executor.run(job, priority=True)
        except RegistryBusy:
            # The already synced marker survives a crash and a later orderly stop.
            self._held = True
            raise

    def __exit__(self, exc_type, exc, trace):
        global _current

        self._closing = True
        if exc_type is not None:
            self._held = True
        self.executor.close()
        with _lifecycle:
            try:
                if not self._held:
                    self.check_lease()
                    self._marker.unlink()
                    _sync_directory(self.directory)
            finally:
                _current = None
                os.close(self._descriptor)
                self._descriptor = None


def _after_fork():
    global _current, _lifecycle
    if _current is not None and _current._descriptor is not None:
        os.close(_current._descriptor)
    _current = None
    _lifecycle = Lock()


os.register_at_fork(after_in_child=_after_fork)
