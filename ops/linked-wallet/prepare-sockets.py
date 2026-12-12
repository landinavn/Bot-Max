#!/usr/bin/env python3
"""Remove only the service's own dead Unix socket after an abrupt exit."""
import argparse
import errno
import os
from pathlib import Path
import socket
import stat


def clear_dead_socket(path):
    if not path.is_absolute() or path.parent.resolve(strict=True) != path.parent:
        raise ValueError('Unix socket requires a canonical directory')
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError('Existing Unix socket is not owned by this service')
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(.5)
        if probe.connect_ex(path.as_posix()) != errno.ECONNREFUSED:
            raise ValueError('Existing Unix socket is accepting connections or cannot be verified')
    current = path.lstat()
    if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
        raise ValueError('Unix socket changed during the restart check')
    path.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', nargs='+', type=Path)
    try:
        for path in parser.parse_args().paths:
            clear_dead_socket(path)
    except (OSError, ValueError):
        parser.exit(1, 'Socket preflight stopped. Check socket ownership, permissions and liveness.\n')


if __name__ == '__main__':
    main()
