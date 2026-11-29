"""Confined TEST file transfer after the established PrivateMedia owner check."""
import asyncio
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
from types import SimpleNamespace

from private_media import Access, MediaError, Owner, PREFIX, PrivateMedia, media_limit
from privacy.errors import PrivacyAccessDenied
from privacy.models import Actor
from web_api.security import APIError


MIME = {'image': 'image/webp', 'audio': 'audio/mpeg', 'video': 'video/mp4'}
CHUNK = 64 * 1024


@dataclass(frozen=True)
class Asset:
    path: Path = field(repr=False)
    kind: str
    size: int
    version: tuple = field(repr=False)


def version(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


class SyntheticMedia:
    """Metadata comes from the private registry. Bytes come from TEST files only."""
    def __init__(self, directory, registry, lifecycle):
        if not directory.is_dir() or directory.is_symlink() or registry.parent != directory.parent:
            raise ValueError('An isolated TEST media directory is required.')
        self.directory = directory.resolve()
        self.lifecycle = lifecycle
        # The detached storage client sentinel cannot perform any object operation.
        self.registry = PrivateMedia(SimpleNamespace(private_media_registry=registry,
                                                     private_media_bucket='TEST-private',
                                                     storage_bucket=None), client=object())

    def _asset(self, owner, order, work):
        access = Access(Owner('account', owner), order_id=order, entitlements=frozenset({order}))
        with self.registry._db() as db:
            row = self.registry._row(db, PREFIX + work['asset_id'], access, owner_only=True)
            if (row['order_id'] != order or row['state'] != 'ready' or
                    row['content_type'] != MIME[work['kind']] or
                    not 0 < row['size'] <= media_limit(row['content_type']) or
                    row['object_key'] != row['id']):
                raise APIError(409, 'material_unavailable')
        path = self.directory / row['id']
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != row['size']:
            raise APIError(409, 'material_unavailable')
        return Asset(path, work['kind'], info.st_size, version(info))

    async def asset(self, owner, entry):
        try:
            if (not entry['asset_id'] or entry['state'] != 'ready' or
                    not await self.lifecycle.processing_allowed(Actor.from_web(owner), entry['public_id'])):
                raise APIError(409, 'material_unavailable')
            return await asyncio.to_thread(self._asset, owner, entry['order_id'], entry)
        except (OSError, PrivacyAccessDenied, MediaError):
            raise APIError(409, 'material_unavailable') from None


def bounds(size, headers):
    values = headers.getlist('range')
    if not values:
        return 0, size - 1, 200
    match = re.fullmatch(r'bytes=([0-9]{0,12})-([0-9]{0,12})', values[0]) if len(values) == 1 else None
    if match:
        left, right = match.groups()
        if left and int(left) < size and (not right or int(right) >= int(left)):
            return int(left), min(int(right), size - 1) if right else size - 1, 206
        if not left and right and int(right) > 0:
            return max(0, size - int(right)), size - 1, 206
    return None


async def stream(asset, start, end, recheck):
    # Cancellation, short read and revocation all leave a closed file.
    try:
        fd = os.open(asset.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            if version(os.fstat(handle.fileno())) != asset.version:
                return
            handle.seek(start)
            left = end - start + 1
            while left and await recheck():
                chunk = await asyncio.to_thread(handle.read, min(left, CHUNK))
                if not chunk:
                    return
                yield chunk
                left -= len(chunk)
    except OSError:
        return
