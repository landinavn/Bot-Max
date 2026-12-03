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


def _add_studio(archive, root):
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or (root / "database.sqlite3").exists():
        raise ValueError("Expected the studio files directory")
    scratch = os.environ.get("BOTMAX_MEDIA_SCRATCH")
    if scratch and Path(scratch).resolve().is_relative_to(root.resolve()):
        raise ValueError("The scratch directory must be outside the studio directory")
    for folder, dirs, names, directory_fd in os.fwalk(root, follow_symlinks=False):
        for name in sorted(dirs + names):
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("Unexpected symlink in studio backup")
            if stat.S_ISDIR(info.st_mode) or STUDIO_TEMP.fullmatch(name):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Unexpected special file in studio backup")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Studio backup entry changed")
                relative = (Path(folder).relative_to(root) / name).as_posix()
                entry = tarfile.TarInfo("studio_files/" + relative)
                entry.mode, entry.size = 0o600, info.st_size
                archive.addfile(entry, stream)


def backup(output, database, registry=None, studio=None):
    files = {"database.sqlite3": database}
    if registry is not None:
        files["private_media.sqlite3"] = registry
    with TemporaryDirectory(prefix="botmax-db-backup-") as directory:
        for name, origin in files.items():
            _snapshot(origin, Path(directory) / name)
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
                _add_studio(archive, studio)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--private-registry", type=Path)
    parser.add_argument("--studio", type=Path, help="Durable studio files from a stable snapshot")
    args = parser.parse_args()
    if sys.stdout.isatty():
        parser.error("Pipe stdout into the existing backup encryption tool")
    try:
        backup(sys.stdout.buffer, args.db, args.private_registry, args.studio)
    except (OSError, sqlite3.Error, ValueError):
        print(json.dumps({"status": "backup_failed"}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
