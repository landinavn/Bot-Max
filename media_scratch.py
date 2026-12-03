"""Private scratch space and crash cleanup shared by media workers."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import TemporaryDirectory, mkdtemp
import time

try:
    import fcntl
except ImportError:
    fcntl = None

LEASE = ".botmax-media-lease"
ROOT_VARIABLE = "BOTMAX_MEDIA_SCRATCH"
MANAGED = re.compile(r"batch-[a-zA-Z0-9_-]{8}")


def _root():
    root = Path(os.environ[ROOT_VARIABLE])
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("Scratch directory must be an absolute canonical path")
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Scratch directory must belong to this user and be private")
    return root


@contextmanager
def _locked_root():
    if fcntl is None:
        raise ValueError("Managed scratch requires filesystem locks")
    root = _root()
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield root
    finally:
        os.close(fd)


@contextmanager
def temporary_media(*, prefix):
    if not os.environ.get(ROOT_VARIABLE):
        with TemporaryDirectory(prefix=prefix) as directory:
            yield directory
        return
    with _locked_root() as root:
        directory = Path(mkdtemp(prefix="batch-", dir=root))
        lease = os.open(directory / LEASE, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        fcntl.flock(lease, fcntl.LOCK_EX)
    try:
        yield str(directory)
    finally:
        try:
            shutil.rmtree(directory)
        finally:
            os.close(lease)


def sweep(*, apply=False, older_than=86400, now=None):
    if older_than <= 0 or (apply and not shutil.rmtree.avoids_symlink_attacks):
        raise ValueError("Invalid or unsafe scratch cleanup")
    cutoff = (time.time() if now is None else now) - older_than
    counts = dict(active=0, young=0, eligible=0, removed=0, unverified=0, errors=0)
    with _locked_root() as root:
        for directory in root.iterdir():
            try:
                info = directory.lstat()
                if not MANAGED.fullmatch(directory.name) or not stat.S_ISDIR(info.st_mode):
                    counts["unverified"] += 1
                    continue
                fd = os.open(directory / LEASE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    lease = os.fstat(fd)
                    if (not stat.S_ISREG(lease.st_mode) or lease.st_uid != os.getuid()
                            or info.st_uid != os.getuid() or (lease.st_mode | info.st_mode) & 0o077):
                        counts["unverified"] += 1
                        continue
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        counts["active"] += 1
                        continue
                    if lease.st_mtime > cutoff:
                        counts["young"] += 1
                        continue
                    counts["eligible"] += 1
                    if apply:
                        shutil.rmtree(directory)
                        counts["removed"] += 1
                finally:
                    os.close(fd)
            except (FileNotFoundError, NotADirectoryError):
                counts["unverified"] += 1
            except OSError:
                counts["errors"] += 1
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Remove expired scratch directories")
    args = parser.parse_args()
    try:
        counts = sweep(apply=args.apply)
    except (OSError, KeyError, ValueError):
        print(json.dumps({"status": "scratch_unavailable"}))
        return 2
    print(json.dumps(counts))
    return int(bool(counts["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
