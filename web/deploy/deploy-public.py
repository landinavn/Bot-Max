#!/usr/bin/env python3
"""Owner-run static deployment only. No imports from Bot-Max, databases or providers."""
import argparse
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time

HOST = 'app.wish-bot.ru'
VHOST = Path('/etc/nginx/sites-available/wish-app')
CURRENT = Path('/var/www/wish-app/current')
RELEASES = Path('/var/lib/wish-app-public-releases')
STATE = Path('/var/lib/wish-app-public-deploy')
MARGIN = 16 * 1024 * 1024


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_pinned(path, expected):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Pinned input must be a regular file')
    data = path.read_bytes()
    if digest(data) != expected:
        raise ValueError('Pinned input checksum mismatch')
    return data


def validate_manifest(meta):
    if (meta.get('schema') != 1 or meta.get('mode') != 'production'
            or meta.get('origin') != 'https://' + HOST or meta.get('webOrdering') is not False
            or len(meta.get('publicRoutes', [])) != 18):
        raise ValueError('Not an approved public storefront manifest')
    if (not re.fullmatch(r'[a-f0-9]{40}', meta.get('sourceCommit',''))
            or not re.fullmatch(r'[a-f0-9]{64}', meta.get('archiveSha256',''))
            or len(set(meta['publicRoutes'])) != 18
            or not all(isinstance(p,str) and re.fullmatch(r'/[A-Za-z0-9_/-]*',p) and '..' not in p for p in meta['publicRoutes'] + meta.get('privateRoutes',[]))):
        raise ValueError('Invalid source, archive or routes')
    files = {}
    for row in meta.get('files', []):
        name = row.get('file', '')
        if (not name or not re.fullmatch(r'[A-Za-z0-9_./-]+',name) or name.startswith('/') or '\\' in name
                or any(p in ('', '.', '..') or p.startswith('.') for p in name.split('/'))
                or name in files or type(row.get('bytes')) is not int or row['bytes'] < 0
                or len(row.get('sha256', '')) != 64):
            raise ValueError('Invalid static file manifest')
        if PurePosixPath(name).suffix not in {'.html','.css','.js','.txt','.xml','.webp','.avif','.jpg','.jpeg','.png','.ico','.mp4','.mp3'}:
            raise ValueError('Unexpected public file extension')
        files[name] = row
    if (not files or len(files) > 10000 or sum(r['bytes'] for r in files.values()) != meta.get('unpackedBytes')
            or meta['unpackedBytes'] > 512 * 1024 * 1024):
        raise ValueError('Invalid static build size')
    return files


def extract_checked(archive, target, meta):
    """Never extract tar paths/links directly. Write only exact manifest members."""
    expected = validate_manifest(meta)
    seen = set()
    with tarfile.open(archive, 'r:gz') as tar:
        for member in tar:
            name = member.name
            if name in seen or name not in expected or not member.isfile() or member.size != expected[name]['bytes']:
                raise ValueError('Unexpected, duplicate or unsafe archive member')
            seen.add(name)
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            parent = destination.parent
            while parent != target:
                os.chmod(parent, 0o755)
                parent = parent.parent
            hasher = hashlib.sha256()
            count = 0
            with tar.extractfile(member) as source, destination.open('xb') as output:
                os.chmod(destination, 0o644)
                while chunk := source.read(65536):
                    count += len(chunk)
                    if count > expected[name]['bytes']:
                        raise ValueError('Archive size exceeds manifest')
                    hasher.update(chunk)
                    output.write(chunk)
            if count != expected[name]['bytes'] or hasher.hexdigest() != expected[name]['sha256']:
                raise ValueError('Extracted file checksum mismatch')
    if seen != set(expected):
        raise ValueError('Incomplete static archive')


def atomic_bytes(path, data, mode=0o644):
    descriptor, temporary = tempfile.mkstemp(prefix='.wish-update-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as file:
            os.fchmod(file.fileno(), mode)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_link(path, target):
    temporary = path.parent / ('.wish-link-' + str(os.getpid()))
    if temporary.exists() or temporary.is_symlink():
        raise ValueError('Temporary release link already exists')
    os.symlink(target, temporary)
    try:
        os.replace(temporary, path)
    finally:
        if temporary.is_symlink():
            temporary.unlink()


def run(command):
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if result.returncode:
        # Do not print nginx -T, private configuration, credentials or response bodies.
        raise RuntimeError('Command failed: ' + command[0])
    return result


def http_probe(url_path, directory):
    headers = directory / 'probe-headers.tmp'
    body = directory / 'probe-body.tmp'
    result = run(['curl','--silent','--show-error','--noproxy','*','--max-time','15',
                  '--resolve',HOST + ':443:127.0.0.1','--dump-header',str(headers),
                  '--output',str(body),'--write-out','%{http_code}', 'https://' + HOST + url_path])
    return int(result.stdout), headers.read_text().lower(), body.read_bytes()


def verify_http(meta, directory):
    expected = {row['file']: row for row in meta['files']}
    for route in meta['publicRoutes']:
        filename = 'index.html' if route == '/' else route.strip('/') + '/index.html'
        status_code, headers, body = http_probe(route, directory)
        if status_code != 200 or 'noindex' in headers or digest(body) != expected[filename]['sha256']:
            raise RuntimeError('Public route validation failed: ' + route)
    for route in ('/legal/offer/', '/legal/privacy/', '/legal/cookies/', '/legal/photo-rules/', '/contacts/'):
        filename = route.strip('/') + '/index.html'
        status_code, _, body = http_probe(route, directory)
        if status_code != 200 or filename not in expected or digest(body) != expected[filename]['sha256']:
            raise RuntimeError('Legal or contact route validation failed: ' + route)
    for route, filename in [('/robots.txt','robots.txt'),('/sitemap.xml','sitemap.xml')]:
        code, headers, body = http_probe(route, directory)
        if code != 200 or digest(body) != expected[filename]['sha256']:
            raise RuntimeError('Crawl file validation failed')
    for route in meta['privateRoutes'] + ['/orders/','/admin/','/api/v1/me','/api/v1/admin/articles','/api/v1/media/synthetic-probe','/media/private/synthetic-probe']:
        code, headers, _ = http_probe(route, directory)
        if code not in (401,403,404) or 'noindex' not in headers:
            raise RuntimeError('Private route protection failed: ' + route)
    code, headers, _ = http_probe('/wish-release-nonexistent-probe/', directory)
    if code != 404 or 'noindex' not in headers:
        raise RuntimeError('HTTP 404 protection failed')


def deploy(args):
    if os.geteuid() != 0:
        raise ValueError('Run the reviewed deployment as root')
    for command in ('nginx','systemctl','curl'):
        if not shutil.which(command):
            raise ValueError('Required existing command missing: ' + command)
    meta = json.loads(read_pinned(args.metadata, args.metadata_sha256))
    validate_manifest(meta)
    plan = json.loads(read_pinned(args.plan, args.plan_sha256))
    if plan.get('schema') != 1 or plan.get('host') != HOST or plan.get('reviewed_private_and_acme') is not True:
        raise ValueError('A reviewed plan preserving private routes and ACME is required')
    if VHOST.is_symlink() or not VHOST.is_file():
        raise ValueError('Unexpected active vhost path')
    old_config = read_pinned(VHOST, plan['current_vhost_sha256'])
    candidate = read_pinned(args.candidate_vhost, plan['candidate_vhost_sha256'])
    if CURRENT.exists() and not CURRENT.is_symlink():
        raise ValueError('Refuse to replace an existing current directory')
    old_target = os.readlink(CURRENT) if CURRENT.is_symlink() else None
    expected_release = plan.get('current_link_resolved_target')
    if expected_release is not None:
        if (not old_target or not Path(expected_release).is_absolute()
                or CURRENT.resolve(strict=True) != Path(expected_release)):
            raise ValueError('Current release does not resolve to the reviewed target')
    elif old_target != plan.get('current_link_target'):
        raise ValueError('Current release pointer differs from the reviewed plan')
    # The reviewed candidate is the complete app-only vhost, not a generic replacement for nginx.conf.
    if HOST.encode() not in candidate or str(CURRENT).encode() not in candidate:
        raise ValueError('Candidate does not point this host at the static release link')
    for content in (old_config,candidate):
        names = re.findall(rb'(?m)^\s*server_name\s+([^;]+);',content)
        if not names or any(set(row.decode().split()) != {HOST} for row in names):
            raise ValueError('Vhost must contain only app.wish-bot.ru; refuse shared-host edits')
    # The complete candidate and private/ACME preservation are reviewed off production.
    # Their exact checksums are pinned in the operator plan; HTTP checks then enforce access.

    archive = Path(args.archive)
    if archive.is_symlink() or archive.stat().st_size != meta['archiveBytes']:
        raise ValueError('Unexpected archive')
    hasher = hashlib.sha256()
    with archive.open('rb') as file:
        while chunk := file.read(65536):
            hasher.update(chunk)
    if hasher.hexdigest() != meta['archiveSha256']:
        raise ValueError('Archive checksum mismatch')
    run(['nginx','-t'])
    for directory, mode in ((STATE,0o700),(RELEASES,0o755)):
        if directory.is_symlink():
            raise ValueError('Unexpected deployment directory symlink')
        if not directory.exists():
            directory.mkdir(mode=mode, parents=True)
            os.chmod(directory, mode)
        if directory.stat().st_uid != 0 or stat.S_IMODE(directory.stat().st_mode) != mode:
            raise ValueError('Unexpected deployment directory ownership/permissions')
    with (STATE/'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Repeat mutable preconditions after acquiring the exclusive operator lock.
        read_pinned(VHOST, plan['current_vhost_sha256'])
        actual_target = os.readlink(CURRENT) if CURRENT.is_symlink() else None
        if (actual_target != old_target or expected_release is not None
                and CURRENT.resolve(strict=True) != Path(expected_release)):
            raise ValueError('Release pointer changed while waiting')
        if shutil.disk_usage(RELEASES).free < meta['unpackedBytes'] + MARGIN:
            raise ValueError('Insufficient free space for one new release and 16 MiB reserve')
        release = RELEASES / ('seo-' + meta['sourceCommit'][:12] + '-' + meta['archiveSha256'][:12])
        if release.exists():
            raise ValueError('Release already exists; do not overwrite immutable files')
        backup = Path(tempfile.mkdtemp(prefix='release-'+str(int(time.time()))+'-', dir=STATE))
        atomic_bytes(backup/'vhost.before',old_config,0o600)
        atomic_bytes(backup/'rollback.json',json.dumps({'old_target':old_target,'new_release':str(release)}).encode(),0o600)
        changed = False
        try:
            release.mkdir(mode=0o755)
            os.chmod(release,0o755)
            extract_checked(archive, release, meta)
            CURRENT.parent.mkdir(parents=True, exist_ok=True)
            changed = True
            atomic_link(CURRENT, str(release))
            atomic_bytes(VHOST, candidate, stat.S_IMODE(VHOST.stat().st_mode))
            run(['nginx','-t'])
            run(['systemctl','reload','nginx'])
            verify_http(meta, backup)
            atomic_bytes(backup/'success.json',json.dumps({'sourceCommit':meta['sourceCommit'],'archiveSha256':meta['archiveSha256']}).encode(),0o600)
            print('PASS: public release installed and checked; rollback state: ' + str(backup))
        except BaseException:
            if changed:
                if old_target is None:
                    CURRENT.unlink(missing_ok=True)
                else:
                    atomic_link(CURRENT,old_target)
                atomic_bytes(VHOST,old_config,stat.S_IMODE(VHOST.stat().st_mode))
                try:
                    run(['nginx','-t']);run(['systemctl','reload','nginx'])
                except Exception:
                    print('ERROR: rollback could not reload nginx. Old configuration was restored; operator intervention required.')
                    raise
                print('ROLLBACK: previous vhost and release pointer restored.')
            if release.exists() and (not CURRENT.is_symlink() or CURRENT.resolve() != release):
                shutil.rmtree(release)
            raise
        finally:
            (backup/'probe-headers.tmp').unlink(missing_ok=True)
            (backup/'probe-body.tmp').unlink(missing_ok=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('archive','metadata','metadata-sha256','plan','plan-sha256','candidate-vhost'):
        parser.add_argument('--'+name,required=True)
    args=parser.parse_args()
    def interrupted(*_):
        raise RuntimeError('Deployment interrupted')
    signal.signal(signal.SIGTERM,interrupted)
    try:
        deploy(args)
    except (Exception,KeyboardInterrupt):
        parser.exit(1,'Release not completed. Inspect local rollback state; no MAX/database action was performed.\n')


if __name__ == '__main__':
    main()
