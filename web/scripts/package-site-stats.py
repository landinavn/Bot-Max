#!/usr/bin/env python3
"""Wrap an indexed storefront build and the independent statistics services."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / 'web/deploy'
META = 'wish-app-production-metadata.json'
PLAN = 'wish-app.production-plan.json'
VHOST = 'wish-app.production.conf'
RUNTIME = 'wish-app-stats-runtime.tar.gz'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def package(destination, previous, vendor):
    destination.mkdir(parents=True, exist_ok=True)
    files = ('wish-app-production.tar.gz', 'wish-app-production.tar.gz.sha256', META, META + '.sha256',
             'wish-app-production-files.txt')
    if not all((destination / name).is_file() for name in files):
        raise ValueError('Package the new static storefront in the destination first')
    baseline = json.loads((previous / META).read_text())
    if baseline['origin'] != 'https://app.wish-bot.ru' or baseline['webOrdering'] is not False:
        raise ValueError('The previous archive must be the public storefront')
    old_vhost = previous / VHOST
    if old_vhost.read_bytes() != (DEPLOY / 'nginx' / VHOST).read_bytes():
        raise ValueError('Review the exact current app-only vhost before packaging')
    marker = b'    ssl_protocols TLSv1.2 TLSv1.3;\n'
    data = old_vhost.read_bytes()
    if data.count(marker) != 1:
        raise ValueError('Expected one reviewed HTTPS insertion point')
    limit = (DEPLOY / 'nginx/wish-app.stats-limit.conf').read_bytes()
    location = (DEPLOY / 'nginx/wish-app.stats-location.conf').read_bytes()
    new_vhost = destination / VHOST
    new_vhost.write_bytes(limit + b'\n' + data.replace(marker, marker + b'\n' + b''.join(
        b'    ' + line if line.strip() else line for line in location.splitlines(keepends=True)), 1))
    (destination / PLAN).write_text(json.dumps({
        'schema': 1, 'host': 'app.wish-bot.ru', 'reviewed_private_and_acme': True, 'public_stats': True,
        'current_vhost_sha256': digest(old_vhost), 'candidate_vhost_sha256': digest(new_vhost),
        'current_link_resolved_target': '/var/lib/wish-app-public-releases/seo-'
        + baseline['sourceCommit'][:12] + '-' + baseline['archiveSha256'][:12],
    }, indent=2) + '\n')
    for name in ('deploy-public.py', 'deploy-site-stats.py'):
        shutil.copyfile(DEPLOY / name, destination / name)
    for name in ('wish-app-public-stats.service', 'wish-app-public-report.service', 'wish-app-public-report.socket'):
        shutil.copyfile(DEPLOY / 'systemd' / name, destination / name)
    with tarfile.open(destination / RUNTIME, 'w:gz') as archive:
        for name in ('web_api/__init__.py', 'web_api/public_stats.py', 'web_api/public_stats_report.py', 'web/content/public-stats.json'):
            archive.add(ROOT / name, arcname=name)
        for path in sorted(vendor.rglob('*')):
            name = path.relative_to(vendor)
            if path.is_symlink():
                raise ValueError('Unexpected symlink in the isolated runtime')
            if path.is_file() and not {'__pycache__', 'bin'}.intersection(name.parts):
                archive.add(path, arcname='vendor/' + name.as_posix())
    (destination / 'install.sh').write_text(f'''#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
case "${{1:-}}" in
  --apply-approved|--rollback) action="${{1#--}}" ;;
  *) printf '%s\\n' 'Use --apply-approved after policy approval, or --rollback.' >&2; exit 2 ;;
esac
sha256sum -c SHA256SUMS
exec python3 deploy-site-stats.py --action "$action" \\
  --metadata-sha256 {digest(destination / META)} \\
  --plan-sha256 {digest(destination / PLAN)}
''')
    shutil.copyfile(ROOT / 'docs/web-public-statistics-rollout.md', destination / 'README.md')
    names = sorted((*files, VHOST, PLAN, RUNTIME, 'deploy-public.py', 'deploy-site-stats.py',
                    'wish-app-public-stats.service', 'wish-app-public-report.service', 'wish-app-public-report.socket',
                    'install.sh', 'README.md'))
    (destination / 'SHA256SUMS').write_text(''.join(f'{digest(destination / name)}  {name}\n' for name in names))
    archive_path = destination.parent / 'wish-app-public-stats-20261207.zip'
    with zipfile.ZipFile(archive_path, 'w', compression=zipfile.ZIP_STORED) as archive:
        for name in (*names, 'SHA256SUMS'):
            archive.write(destination / name, name)
    with zipfile.ZipFile(archive_path) as archive:
        if archive.testzip() is not None:
            raise ValueError('Statistics update archive verification failed')
    print(f'{digest(archive_path)}  {archive_path.name}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    parser.add_argument('previous', type=Path)
    parser.add_argument('vendor', type=Path)
    args = parser.parse_args()
    package(args.destination, args.previous, args.vendor)
