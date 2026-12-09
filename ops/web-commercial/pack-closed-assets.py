"""Package the checked closed-account build for staging on a server without Node."""

import argparse
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile


ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / 'web' / 'dist-account-closed'


def git(*args):
    return subprocess.check_output(('git', '-C', str(ROOT), *args), text=True).strip()


def checksum(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    if git('status', '--porcelain', '--untracked-files=normal'):
        parser.exit(2, 'Build the package from a clean checkout.\n')
    sha = git('rev-parse', 'HEAD')
    subprocess.run(('npm', '--prefix', str(ROOT / 'web'), 'run', 'build:closed-account'), check=True)
    if git('rev-parse', 'HEAD') != sha or git('status', '--porcelain', '--untracked-files=normal'):
        parser.exit(2, 'The checkout changed during the build.\n')
    files = sorted(path for path in BUILD.rglob('*') if path.is_file())
    if any(path.is_symlink() or not path.resolve().is_relative_to(BUILD) for path in files):
        parser.exit(2, 'The build contains unexpected links.\n')
    names = {path.relative_to(BUILD).as_posix(): checksum(path) for path in files}
    if sum(path.stat().st_size for path in files) > 8 * 1024 * 1024:
        parser.exit(2, 'The closed-account build exceeds the staging limit.\n')
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = args.output / f'closed-assets-{sha}.tar.gz'
    manifest = args.output / f'closed-assets-{sha}.json'
    if archive.exists() or manifest.exists():
        parser.exit(2, 'The release already exists in this output directory.\n')
    with archive.open('xb') as output, gzip.GzipFile(filename='', fileobj=output, mode='wb', mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode='w|', format=tarfile.USTAR_FORMAT) as pack:
        for path, name in zip(files, names, strict=True):
            member = tarfile.TarInfo(name)
            member.size = path.stat().st_size
            with path.open('rb') as source:
                pack.addfile(member, source)
    with manifest.open('x') as stream:
        json.dump({'commit': sha, 'files': names}, stream, sort_keys=True)
        stream.write('\n')
    for path in (archive, manifest):
        path.chmod(0o600)
        print(f'{checksum(path)}  {path.name}')


if __name__ == '__main__':
    main()
