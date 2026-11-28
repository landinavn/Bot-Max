"""Explicit, durable channel activation independent of environment variables."""

from enum import StrEnum
import os
from pathlib import Path
from uuid import UUID

from .errors import RegistryUnavailable
from .repository import WorkingPrivacyRepository, _check_directory, _check_file, _sync_directory


FENCE_ROOT = Path('/var/lib/bot-max/privacy-activation')
_CHANNELS = frozenset({'marketing', 'analytics'})


class FenceStatus(StrEnum):
    NEVER = 'never'
    ARMED = 'armed'
    HOLD = 'hold'


def read_fence(channel):
    if channel not in _CHANNELS:
        return FenceStatus.HOLD, None
    directory = FENCE_ROOT / channel
    path = directory / 'activation.required'
    try:
        _check_directory(FENCE_ROOT)
        _check_directory(directory)
        try:
            _check_file(path.lstat())
        except FileNotFoundError:
            return FenceStatus.HOLD, None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
            _check_file(os.fstat(file.fileno()))
            payload = file.read(96)
        value = payload.decode('ascii').split(' ')
        if len(value) != 3 or value[:2] != ['privacy-activation-v1', channel]:
            return FenceStatus.HOLD, None
        identity = value[2].removesuffix('\n')
        if str(UUID(identity)) != identity or value[2] != identity + '\n':
            return FenceStatus.HOLD, None
        return FenceStatus.ARMED, identity
    except FileNotFoundError:
        return FenceStatus.NEVER, None
    except (OSError, ValueError, RegistryUnavailable):
        return FenceStatus.HOLD, None


def arm(channel: str, repository: WorkingPrivacyRepository) -> None:
    """An operator-only action. Runtime gates never arm or clear a fence."""
    if channel not in _CHANNELS or not isinstance(repository, WorkingPrivacyRepository):
        raise RegistryUnavailable('Invalid activation authority.')
    identity = repository.identity()
    try:
        _check_directory(FENCE_ROOT)
        directory = FENCE_ROOT / channel
        directory.mkdir(mode=0o700)
        _sync_directory(FENCE_ROOT)
        root_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open('activation.required', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root_fd)
            with os.fdopen(fd, 'w', encoding='ascii') as file:
                file.write(f'privacy-activation-v1 {channel} {identity}\n')
                file.flush()
                os.fsync(file.fileno())
            _sync_directory(directory)
        finally:
            os.close(root_fd)
    except OSError:
        raise RegistryUnavailable('Could not arm privacy activation fence.') from None
