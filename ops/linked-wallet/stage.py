#!/usr/bin/env python3
"""Stage MAX and Web code from a checked release. Never switch installed paths."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


PACKAGE = Path(__file__).resolve().parent


def read_git(path, *args):
    return subprocess.check_output(('git', '-C', str(path), *args),
                                   env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}, text=True).strip()


def checksum(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def stage(args):
    manifest = json.loads((PACKAGE / 'release.json').read_text(encoding='utf-8'))
    max_path, web_path = args.max.resolve(strict=True), args.web_app.resolve(strict=True)
    target = args.destination
    if not target.is_absolute() or target.resolve() != target or target.exists():
        raise ValueError('Use a new absolute staging directory')
    if target.is_relative_to(max_path) or target.is_relative_to(web_path):
        raise ValueError('Staging must be outside the installed application directories')
    if read_git(max_path, 'rev-parse', 'HEAD') != manifest['max']['published_base']:
        raise ValueError('MAX HEAD has changed. Reconcile this build with the installed revision.')
    if read_git(max_path, 'rev-parse', 'HEAD^{tree}') != manifest['max']['base_tree']:
        raise ValueError('MAX production tree does not match the reviewed tree')
    if read_git(max_path, 'status', '--porcelain', '--untracked-files=no'):
        raise ValueError('MAX has local changes in tracked files')
    for file, expected in manifest['web_runtime']['before'].items():
        if checksum(web_path / file) != expected:
            raise ValueError('Installed Web runtime differs: ' + file)
    for file in manifest['web_runtime']['new']:
        if (web_path / file).exists() or (web_path / file).is_symlink():
            raise ValueError('A staged Web dependency already exists with unknown provenance: ' + file)
    if shutil.disk_usage(target.parent).free < (512 << 20):
        raise ValueError('Keep at least 512 MiB available for this staging operation')
    with tempfile.TemporaryDirectory(prefix='.wallet-stage-', dir=target.parent) as temp:
        root = Path(temp)
        max_candidate = root / 'max'
        subprocess.run(('git', 'clone', '--quiet', '--shared', '--no-checkout', max_path, max_candidate), check=True)
        read_git(max_candidate, 'checkout', '--quiet', '--detach', manifest['max']['published_base'])
        read_git(max_candidate, 'apply', '--index', '--whitespace=error-all', str(PACKAGE / 'max-production.patch'))
        if read_git(max_candidate, 'write-tree') != manifest['max']['candidate_tree']:
            raise ValueError('The staged MAX tree differs from the release')
        web = root / 'web-app'
        shutil.copytree(web_path, web, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        for name, digest in manifest['web_runtime']['files'].items():
            file = PACKAGE / 'web-overlay' / name
            if checksum(file) != digest:
                raise ValueError('Web dependency checksum differs: ' + name)
            destination = web / name
            destination.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(file, destination)
        root.rename(target)
    return {'state': 'staged', 'max_tree': manifest['max']['candidate_tree'],
            'web_code': manifest['candidate_commit'], 'path': str(target)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--max', type=Path, default=Path('/root/Bot-Max'))
    parser.add_argument('--web-app', type=Path, default=Path('/opt/botmax-web-owner/app'))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(json.dumps(stage(args)))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Staging stopped: {error}\n')


if __name__ == '__main__':
    main()
