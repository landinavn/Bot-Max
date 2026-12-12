#!/usr/bin/env python3
"""Verify a same-volume studio move without displaying paths to client files."""
import argparse
import json
import os
from pathlib import Path
import stat


def unreadable(error):
    raise error


def inventory(path):
    directory = path.lstat()
    if not stat.S_ISDIR(directory.st_mode):
        raise ValueError('Studio root is not a directory')
    files = 0
    size = 0
    for folder, dirs, names in os.walk(path, followlinks=False, onerror=unreadable):
        for name in dirs + names:
            info = (Path(folder) / name).lstat()
            if info.st_dev != directory.st_dev:
                raise ValueError('Studio contains a different filesystem')
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('Studio contains a special or linked file')
            files += 1
            size += info.st_size
    return {'files': files, 'bytes': size, 'device': directory.st_dev, 'inode': directory.st_ino}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--rename-offline', action='store_true', help='Run only with the studio writer stopped')
    args = parser.parse_args()
    source, target = args.source, args.destination
    try:
        if not (source.is_absolute() and target.is_absolute() and source.resolve() == source
                and target.resolve() == target and not target.exists() and not target.is_relative_to(source)):
            raise ValueError('Use canonical paths and an absent destination outside the source')
        before = inventory(source)
        if target.parent.stat().st_dev != before['device']:
            raise ValueError('Source and destination are on different filesystems')
        if args.rename_offline:
            source.rename(target)
            if inventory(target) != before:
                raise ValueError('Studio changed during the offline move')
        print(json.dumps({**before, 'renamed': args.rename_offline}))
    except (OSError, ValueError):
        parser.exit(1, 'Studio move stopped. Check state, paths and filesystem before continuing.\n')


if __name__ == '__main__':
    main()
