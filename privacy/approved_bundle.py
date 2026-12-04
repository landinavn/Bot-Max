"""Install exact approved consent texts from a private export, off the public tree."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat

from .documents import DocumentRegistry
from .errors import PrivacyError
from .models import Permission
from .repository import PrivacyRepository, WorkingPrivacyRepository

MAX_BODY = 256 * 1024


def _read(directory, name, maximum):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, 'rb') as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > maximum):
            raise ValueError('Unsafe approved document file')
        data = file.read(maximum + 1)
    if not data or len(data) > maximum:
        raise ValueError('Invalid approved document length')
    return data


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate manifest field')
        result[key] = value
    return result


def read_bundle(path, expected_sha256):
    path = Path(path)
    if not path.is_absolute() or path != path.resolve():
        raise ValueError('Use an absolute, canonical private directory')
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe approved document directory')
        manifest = _read(directory, 'manifest.json', 8192)
        digest = hashlib.sha256(manifest).hexdigest()
        if digest != expected_sha256:
            raise ValueError('Approved manifest digest mismatch')
        rows = json.loads(manifest, object_pairs_hook=_unique)
        if not isinstance(rows, list) or not 1 <= len(rows) <= len(Permission):
            raise ValueError('Invalid list of approved documents')
        result = []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'kind', 'version', 'language', 'sha256'}:
                raise ValueError('Invalid approved document entry')
            kind = Permission(row['kind'])
            body = _read(directory, f'{kind.value}.txt', MAX_BODY).decode('utf-8')
            result.append((kind, row['version'], row['language'], row['sha256'], body))
        if {row[0] for row in result} != set(Permission) or any(row[2] != 'ru' for row in result):
            raise ValueError('The export must contain one Russian revision per consent type')
        return result
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description='Install an owner-approved consent bundle')
    parser.add_argument('repository', type=Path)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--working', action='store_true')
    parser.add_argument('--activate', action='store_true')
    args = parser.parse_args()
    try:
        entries = read_bundle(args.bundle, args.manifest_sha256)
        repository = WorkingPrivacyRepository if args.working else PrivacyRepository
        documents = DocumentRegistry(repository(args.repository)).install_approved(entries, activate=args.activate)
    except (OSError, ValueError, UnicodeError, PrivacyError):
        parser.exit(1, 'Approved consent installation refused.\n')
    print(json.dumps([{'kind': doc.kind, 'version': doc.reference.version, 'sha256': doc.reference.sha256,
                       'status': doc.status} for doc in documents]))


if __name__ == '__main__':
    main()
