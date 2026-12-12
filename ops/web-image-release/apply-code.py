"""Install or roll back only the checked code files of the limited Web release."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

PACKAGE = Path(__file__).resolve().parent
PRODUCTION = Path('/opt/botmax-linked-20261210')
ROLES = {'app-subject', 'web-subject', 'admin-subject'}


def read(path):
    if path.is_symlink() or path.parent.resolve(strict=True) != path.parent:
        raise ValueError(f'Unexpected path: {path}')
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o022:
        raise ValueError(f'Unsafe file: {path}')
    return path.read_bytes(), info


def digest(body):
    return sha256(body).hexdigest() if body is not None else None


def write(path, body, info):
    if body is None:
        path.unlink()
    else:
        with NamedTemporaryFile(dir=path.parent, prefix='.web-images-', delete=False) as handle:
            staged = Path(handle.name)
            try:
                handle.write(body)
                os.fchown(handle.fileno(), 0, info.st_gid if info else path.parent.stat().st_gid)
                os.fchmod(handle.fileno(), stat.S_IMODE(info.st_mode) if info else 0o644)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(staged, path)
            finally:
                staged.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def process(root, mode):
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError('Specify a canonical release path')
    manifest = json.loads((PACKAGE/'manifest.json').read_text(encoding='utf-8'))
    plan = []
    for item in manifest['overlay']:
        role, name = item['role'], Path(item['path'])
        if role not in ROLES or name.is_absolute() or not name.parts or '..' in name.parts:
            raise ValueError('Unsafe target in manifest')
        path = root/role/name
        current, info = read(path)
        before, after = item['before_sha256'], item['after_sha256']
        if digest(current) not in (before, after):
            raise ValueError(f'Unexpected baseline: {role}/{name}')
        parent = path.parent.stat()
        if mode != 'check' and (parent.st_uid != 0 or parent.st_mode & 0o022 or info and info.st_uid != 0):
            raise ValueError(f'Expected root-controlled code: {role}/{name}')
        if before == after:
            continue
        payloads = {direction: read(PACKAGE/direction/role/name)[0] if fingerprint is not None else None
                    for direction, fingerprint in (('before', before), ('after', after))}
        if digest(payloads['before']) != before or digest(payloads['after']) != after:
            raise ValueError(f'Corrupt package: {role}/{name}')
        target = 'before' if mode == 'rollback' else 'after'
        status = 'already-installed' if digest(current) == after else 'baseline'
        print(f'{status} {role}/{name}')
        if payloads[target] != current:
            plan.append((path, current, payloads[target], info))
    if mode == 'check':
        print('Baseline and archive verified. No changes.')
        return
    for path, current, payload, info in plan:
        if read(path)[0] != current:
            raise ValueError(f'Code changed during preflight: {path}')
        write(path, payload, info)
    print(f'{mode}: {len(plan)} code files changed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('mode', choices=('check', 'apply', 'rollback'))
    args = parser.parse_args()
    if args.mode != 'check' and (os.geteuid() != 0 or args.root != PRODUCTION):
        parser.error('Use the approved root operator and the production release path for writes')
    try:
        process(args.root, args.mode)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
