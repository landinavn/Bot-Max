#!/usr/bin/env python3
"""Encrypt a coordinated set of offline SQLite snapshots, then verify in a fresh directory."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile


NAME = re.compile(r'[a-z][a-z0-9_-]{0,62}')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def sqlite_open(path, mode):
    return closing(sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=' + mode, uri=True, timeout=10))


def verify_db(path):
    with sqlite_open(path, 'ro') as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite archive integrity failed')


def snapshot(source, target):
    target.touch(mode=0o600, exist_ok=False)
    with sqlite_open(source, 'ro') as db, sqlite_open(target, 'rw') as copy:
        db.backup(copy)
        copy.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        if copy.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
            raise ValueError('Snapshot requires an independent SQLite archive')
    verify_db(target)


def encrypt(args):
    selection = {}
    for family, items in (('sqlite', args.db), ('file', args.file)):
        for item in items:
            name, sep, path = item.partition('=')
            if not sep or not NAME.fullmatch(name) or name in selection:
                raise ValueError('Use distinct NAME=PATH selections')
            source = Path(path).resolve(strict=True)
            if not source.is_file():
                raise ValueError('Expected an existing file')
            selection[name] = (family, source)
    if not {'max', 'web', 'privacy'} <= {name for name, (family, _) in selection.items() if family == 'sqlite'}:
        raise ValueError('Select the MAX, Web and privacy databases')
    if not re.fullmatch(r'[A-Fa-f0-9]{40}|[A-Fa-f0-9]{64}', args.recipient):
        raise ValueError('Use the verified full fingerprint of the backup recipient')
    output = args.output.resolve()
    if output.exists() or args.output.is_symlink():
        raise FileExistsError('Archive already exists')
    estimated = sum(source.stat().st_size + (Path(str(source) + '-wal').stat().st_size
                    if Path(str(source) + '-wal').is_file() else 0) for _, source in selection.values())
    if shutil.disk_usage(output.parent).free < 2 * estimated + (64 << 20):
        raise ValueError('Insufficient free space for the staged snapshots and encrypted archive')
    with tempfile.TemporaryDirectory(prefix='.backup-', dir=output.parent) as temp:
        stage = Path(temp)
        members = {}
        for name, (family, source) in selection.items():
            destination = stage / f'{name}.{family}'
            if family == 'sqlite':
                snapshot(source, destination)
            else:
                shutil.copyfile(source, destination)
            members[destination.name] = digest(destination)
        (stage / 'manifest.json').write_text(json.dumps(members), encoding='utf-8')
        encrypted = stage / 'encrypted.gpg'
        with subprocess.Popen(['gpg', '--batch', '--quiet', '--trust-model', 'always', '--recipient', args.recipient,
                               '--output', str(encrypted), '--encrypt'], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL) as gpg:
            with tarfile.open(fileobj=gpg.stdin, mode='w|') as tar:
                for name in sorted((*members, 'manifest.json')):
                    tar.add(stage / name, arcname=name, recursive=False)
            gpg.stdin.close()
            if gpg.wait() != 0:
                raise ValueError('GnuPG encryption failed')
        with encrypted.open('rb') as stream:
            os.fsync(stream.fileno())
        os.link(encrypted, output)
    return {'encrypted_sha256': digest(output), 'entries': len(selection)}


def verify(args):
    archive = args.archive.resolve(strict=True)
    target = args.destination
    if target.exists() or target.is_symlink():
        raise FileExistsError('Use a new private verification directory')
    with tempfile.TemporaryDirectory(prefix='.restore-', dir=target.parent) as temp:
        stage = Path(temp)
        names = set()
        with subprocess.Popen(['gpg', '--quiet', '--decrypt', str(archive)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as gpg:
            with tarfile.open(fileobj=gpg.stdout, mode='r|') as tar:
                for member in tar:
                    name = member.name
                    if (not member.isfile() or name in names
                            or (name != 'manifest.json' and not re.fullmatch(r'[a-z][a-z0-9_-]{0,62}\.(?:file|sqlite)', name))):
                        raise ValueError('Invalid encrypted archive member')
                    with tar.extractfile(member) as source, (stage / name).open('xb') as copy:
                        shutil.copyfileobj(source, copy)
                    names.add(name)
            while gpg.stdout.read(1024 * 1024):
                pass
            if gpg.wait() != 0:
                raise ValueError('GnuPG did not authenticate the archive')
        manifest = json.loads((stage / 'manifest.json').read_text(encoding='utf-8'))
        if set(manifest) != names - {'manifest.json'}:
            raise ValueError('Archive manifest differs')
        for name, expected in manifest.items():
            if digest(stage / name) != expected:
                raise ValueError('Archive checksum differs')
            if name.endswith('.sqlite'):
                verify_db(stage / name)
        target.mkdir(mode=0o700, exist_ok=False)
        for name in names:
            os.replace(stage / name, target / name)
    return {'verified_entries': len(manifest), 'sqlite_integrity': 'ok'}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    save = sub.add_parser('capture')
    save.add_argument('output', type=Path)
    save.add_argument('--recipient', required=True)
    save.add_argument('--db', action='append', default=[])
    save.add_argument('--file', action='append', default=[])
    check = sub.add_parser('verify')
    check.add_argument('archive', type=Path)
    check.add_argument('destination', type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(encrypt(args) if args.operation == 'capture' else verify(args)))
    except (OSError, sqlite3.Error, ValueError, tarfile.TarError):
        parser.exit(1, 'Backup verification or creation failed. Check free disk, GnuPG and private paths.\n')


if __name__ == '__main__':
    main()
