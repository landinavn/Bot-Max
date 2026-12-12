#!/usr/bin/env python3
"""Move the existing Web privacy registry within its filesystem, in an offline window."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path

from privacy.errors import RegistryUnavailable
from privacy.repository import (WorkingPrivacyRepository, _check_directory, _check_file,
                                _check_sidecars, _sync_directory)

PARTS = ('privacy.sqlite3', 'privacy.sqlite3.required', 'privacy.sqlite3.journals-checkpoint')
MARKER = '.privacy-registry-move'


def present(path):
    return os.path.lexists(path)


def hashes(locations):
    result = {}
    for path in locations:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
            _check_file(os.fstat(stream.fileno()))
            result[path.name] = file_digest(stream, 'sha256').hexdigest()
    return result


def move(root, backup=None, *, apply=False):
    """Only resume a partial move if the journal and the byte-exact backup agree."""
    _check_directory(root)
    destination = root / 'privacy'
    marker = root / MARKER
    if present(destination):
        _check_directory(destination)
        if destination.stat().st_dev != root.stat().st_dev:
            raise ValueError('The destination must be on the same filesystem.')
    _check_sidecars(root / PARTS[0], require_absent=True)
    if present(destination):
        _check_sidecars(destination / PARTS[0], require_absent=True)
    old = [root / name for name in PARTS if present(root / name)]
    new = [destination / name for name in PARTS if present(destination / name)]
    if not present(marker) and not old and len(new) == len(PARTS):
        WorkingPrivacyRepository(destination / PARTS[0])
        return 'already_moved'

    if sorted(path.name for path in old + new) != sorted(PARTS):
        raise ValueError('Missing or duplicated registry components.')
    current = hashes(old + new)
    resume = present(marker)
    if resume:
        with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
            _check_file(os.fstat(stream.fileno()))
            if json.loads(stream.read(2048)) != current:
                raise ValueError('Incomplete move does not match the recorded hashes.')
    elif len(old) != len(PARTS):
        raise ValueError('Partial move has no trusted journal.')
    else:
        WorkingPrivacyRepository(root / PARTS[0])
    if not apply:
        return 'resume_required' if resume else 'ready'
    if backup is None:
        raise ValueError('A verified offline backup is required.')
    _check_directory(backup)
    if backup in (root, destination) or backup.is_relative_to(root):
        raise ValueError('Use a backup outside the owner data directory.')
    _check_sidecars(backup / PARTS[0], require_absent=True)
    if hashes(backup / name for name in PARTS) != current:
        raise ValueError('The backup does not match the complete current registry.')
    WorkingPrivacyRepository(backup / PARTS[0])
    if not resume:
        if not present(destination):
            destination.mkdir(mode=0o700)
            _sync_directory(root)
        fd = os.open(marker, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(current, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(root)
    for path in old:
        path.rename(destination / path.name)
        _sync_directory(destination)
        _sync_directory(root)
    if hashes(destination / name for name in PARTS) != current:
        raise ValueError('Registry changed during the offline move.')
    WorkingPrivacyRepository(destination / PARTS[0])
    marker.unlink()
    _sync_directory(root)
    return 'moved'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--backup', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--offline-confirmed', action='store_true')
    args = parser.parse_args()
    if args.apply and not args.offline_confirmed:
        parser.error('Confirm the agreed offline window before applying.')
    try:
        print(move(args.root, args.backup, apply=args.apply))
    except (ValueError, RegistryUnavailable, OSError):
        parser.exit(1, 'Privacy registry move refused. Verify layout, backup and journal offline.\n')


if __name__ == '__main__':
    main()
