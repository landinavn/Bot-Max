"""Write an explicit SQLite backup set to stdout for an encrypted backup pipeline."""
import argparse
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tarfile
import time
from tempfile import TemporaryDirectory


STUDIO_TEMP = re.compile(r"\.(?:part|private|legacy|download|mobile|frame|child)-[0-9a-f]{32}(?:\.(?:mp4|png))?")


def _snapshot(source, target):
    path = Path(source)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Database input is not a regular file")
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as live:
        with closing(sqlite3.connect(target)) as backup:
            deadline = time.monotonic() + 120

            def check_deadline(status, remaining, total):
                if time.monotonic() > deadline:
                    raise TimeoutError("Database snapshot timed out")

            live.backup(backup, pages=128, progress=check_deadline)
            if backup.execute("PRAGMA quick_check").fetchall() != [('ok',)]:
                raise ValueError("Database snapshot failed integrity check")
            backup.execute("VACUUM")


def _add_studio(archive, root, allowed=None):
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or (root / "database.sqlite3").exists():
        raise ValueError("Expected the studio files directory")
    scratch = os.environ.get("BOTMAX_MEDIA_SCRATCH")
    if scratch and Path(scratch).resolve().is_relative_to(root.resolve()):
        raise ValueError("The scratch directory must be outside the studio directory")
    included = set()
    for folder, dirs, names, directory_fd in os.fwalk(root, follow_symlinks=False):
        for name in sorted(dirs + names):
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("Unexpected symlink in studio backup")
            if stat.S_ISDIR(info.st_mode) or STUDIO_TEMP.fullmatch(name):
                continue
            relative = (Path(folder).relative_to(root) / name).as_posix()
            if allowed is not None and relative not in allowed:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Unexpected special file in studio backup")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Studio backup entry changed")
                entry = tarfile.TarInfo("studio_files/" + relative)
                entry.mode, entry.size = 0o600, info.st_size
                archive.addfile(entry, stream)
                included.add(relative)
    if allowed is not None and allowed - included:
        raise ValueError('An active studio file was not included')


def _scrub_registry(path, tombstones):
    from private_media import PREFIX
    from media_lifecycle_runtime import digest

    with closing(sqlite3.connect(path)) as db, db:
        db.execute('PRAGMA secure_delete=ON')
        rows = [row[0] for row in db.execute('SELECT id FROM media_objects') if digest(PREFIX+row[0]) in tombstones]
        for identifier in rows:
            db.execute('DELETE FROM media_grants WHERE asset_id=?', (identifier,))
            db.execute('DELETE FROM media_objects WHERE id=?', (identifier,))
    with closing(sqlite3.connect(path)) as db:
        db.execute('VACUUM')


def _scrub_snapshot(path, ledger, *, restore=False):
    from media_lifecycle_runtime import digest
    from media_lifecycle_graph import sanitize_database, _business_rows, _refs
    from media_lifecycle_jobs import _read_origins

    operations, blocked = _read_origins(ledger)
    with ledger._connection() as records:
        studio_closed = dict(records.execute('SELECT operation,fingerprint FROM studio_closures'))
    with closing(sqlite3.connect(path)) as db:
        with db:
            sanitize_database(db, operations, blocked_refs=blocked if restore else frozenset(),
                              eligible_refs=None if restore else blocked, studio_closed=studio_closed)
        allowed = {ref.removeprefix('studio-local:') for table, row, identity in _business_rows(db, studio_closed)
                   if identity is None for ref in _refs(table, row)
                   if ref.startswith('studio-local:') and not ref.startswith('studio-local:retired/')
                   and digest(ref) not in blocked}
        db.execute('VACUUM')
    return allowed, blocked


def backup(output, database, registry=None, studio=None, *, lifecycle=None):
    files = {"database.sqlite3": database}
    if registry is not None:
        files["private_media.sqlite3"] = registry
    with TemporaryDirectory(prefix="botmax-db-backup-") as directory:
        for name, origin in files.items():
            _snapshot(origin, Path(directory) / name)
        allowed = None
        if lifecycle is not None:
            lifecycle.verify_checkpoint()
            allowed, blocked = _scrub_snapshot(Path(directory) / 'database.sqlite3', lifecycle)
            if registry is not None:
                _scrub_registry(Path(directory) / 'private_media.sqlite3', blocked)
        marker = None
        if registry is not None:
            marker_path = Path(str(registry) + '.required')
            if marker_path.exists():
                if marker_path.is_symlink() or marker_path.read_bytes() != b'111\n':
                    raise ValueError("Unexpected registry marker")
                marker = b'111\n'
        with tarfile.open(fileobj=output, mode='w|gz') as archive:
            for name in files:
                with (Path(directory) / name).open('rb') as stream:
                    entry = tarfile.TarInfo(name)
                    entry.mode = 0o600
                    entry.size = stream.seek(0, 2)
                    stream.seek(0)
                    archive.addfile(entry, stream)
            if marker is not None:
                entry = tarfile.TarInfo("private_media.sqlite3.required")
                entry.mode, entry.size = 0o600, len(marker)
                archive.addfile(entry, BytesIO(marker))
            if studio is not None:
                _add_studio(archive, studio, allowed)


def prepare_restore(source, target, ledger, checkpoint):
    """Produce a quarantined, sanitized restore from an authenticated decrypted archive."""
    from shutil import copyfileobj, rmtree
    from pathlib import PurePosixPath
    from media_lifecycle_runtime import digest
    from media_legacy_plan import _protected

    _protected(target)
    ledger.verify_checkpoint(checkpoint)
    target.mkdir(mode=0o700)
    try:
        static = {'database.sqlite3', 'private_media.sqlite3', 'private_media.sqlite3.required'}
        paths = set()
        total = 0
        with tarfile.open(fileobj=source, mode='r|gz') as archive:
            for entry in archive:
                relative = PurePosixPath(entry.name)
                if (not entry.isfile() or not relative.parts or '\\' in entry.name
                        or relative.as_posix() != entry.name or relative.is_absolute()
                        or '..' in relative.parts or (entry.name not in static and
                            (relative.parts[0] != 'studio_files' or len(relative.parts) < 2))
                        or entry.name in paths or entry.size < 0):
                    raise ValueError('Unexpected restore archive entry')
                total += entry.size
                if total > 4 * 1024**3 or len(paths) >= 50000:
                    raise ValueError('Restore archive exceeds bounds')
                paths.add(entry.name)
                file = target / relative
                file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as output, archive.extractfile(entry) as data:
                    copyfileobj(data, output, length=64*1024)
        if 'database.sqlite3' not in paths:
            raise ValueError('Business database is missing')
        marker = target / 'private_media.sqlite3.required'
        if marker.exists() and (marker.read_bytes() != b'111\n' or 'private_media.sqlite3' not in paths):
            raise ValueError('Invalid registry restore marker')
        for name in ('database.sqlite3', 'private_media.sqlite3'):
            file = target / name
            if file.exists():
                with closing(sqlite3.connect(file)) as db:
                    if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                        raise ValueError('Restored database failed integrity check')
        allowed, blocked = _scrub_snapshot(target / 'database.sqlite3', ledger, restore=True)
        if 'private_media.sqlite3' in paths:
            _scrub_registry(target / 'private_media.sqlite3', blocked)
        for name in paths - static:
            path = name.removeprefix('studio_files/')
            if digest('studio-local:'+path) in blocked or path not in allowed:
                (target / name).unlink()
        ledger.verify_checkpoint(checkpoint)
    except BaseException:
        rmtree(target)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--retention-ledger", type=Path)
    parser.add_argument("--restore-prepare", type=Path)
    parser.add_argument("--checkpoint")
    parser.add_argument("--private-registry", type=Path)
    parser.add_argument("--studio", type=Path, help="Durable studio files from a stable snapshot")
    args = parser.parse_args()
    try:
        from media_lifecycle_runtime import ManagedLedger

        ledger = ManagedLedger(args.retention_ledger) if args.retention_ledger else None
        if args.restore_prepare:
            if ledger is None or not args.checkpoint or sys.stdin.isatty():
                parser.error('A decrypted input stream and an authoritative ledger/checkpoint are required')
            prepare_restore(sys.stdin.buffer, args.restore_prepare, ledger, args.checkpoint)
            print(json.dumps({'status': 'restore_quarantined'}))
            return 0
        if args.db is None or sys.stdout.isatty():
            parser.error('Provide the database and pipe stdout into the backup encryption tool')
        from contextlib import nullcontext
        from media_lifecycle_runtime import STATE, _lock

        if ledger is not None:
            os.environ[STATE] = str(ledger.path)
        with _lock() if ledger is not None else nullcontext():
            backup(sys.stdout.buffer, args.db, args.private_registry, args.studio, lifecycle=ledger)
    except (OSError, sqlite3.Error, ValueError, tarfile.TarError):
        print(json.dumps({"status": "backup_failed"}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
