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
        raise ValueError(f'Pinned input must be a regular file: {path.name}')
    data = path.read_bytes()
    if digest(data) != expected:
        raise ValueError(f'Pinned input checksum mismatch: {path.name}')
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
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'{command[0]} {command[1]} exceeded 30 seconds') from None
    if result.returncode:
        # Do not print nginx -T, private configuration, credentials or response bodies.
        raise RuntimeError(f'{command[0]} {command[1]} exited with code {result.returncode}')
    return result


class HTTPProbeError(RuntimeError):
    def __init__(self, path, code):
        super().__init__(f'TLS HTTP probe for {path}: curl exit {code}')
        self.transient = code in (7, 28, 52, 55, 56)


def http_probe(url_path, directory, *, collector=False):
    headers = directory / 'probe-headers.tmp'
    body = directory / 'probe-body.tmp'
    command = ['curl','--silent','--show-error','--noproxy','*','--max-time','4',
               '--resolve',HOST + ':443:127.0.0.1','--dump-header',str(headers),
               '--output',str(body),'--write-out','%{http_code}']
    if collector:
        command.extend(['-H', 'Origin: https://' + HOST, '-H', 'Content-Type: application/json', '--data', '{}'])
    try:
        result = subprocess.run(command + ['https://' + HOST + url_path], capture_output=True, timeout=6)
    except subprocess.TimeoutExpired:
        raise HTTPProbeError(url_path, 28) from None
    if result.returncode:
        raise HTTPProbeError(url_path, result.returncode)
    return int(result.stdout), headers.read_text().lower(), body.read_bytes()


def collector_probe(directory):
    return http_probe('/api/public/site-stats', directory, collector=True)


def collector_ready(code, headers):
    return code == 400 and 'noindex' in headers and 'no-store' in headers


def wait_ready(directory, homepage_sha, *, stats=False):
    # A successful systemctl reload does not mean the workers already serve the candidate.
    for delay in (0, 0.5, 1, 2, 3):
        if delay:
            time.sleep(delay)
        try:
            code, headers, body = http_probe('/', directory)
            if code == 200 and 'noindex' not in headers and digest(body) == homepage_sha:
                if not stats:
                    return
                code, headers, _ = collector_probe(directory)
                if collector_ready(code, headers):
                    return
                detail = f'collector POST returned {code}, expected 400 with noindex and no-store'
                if code not in (400, 404, 502, 503, 504):
                    raise RuntimeError(detail)
                continue
        except HTTPProbeError as error:
            if not error.transient:
                raise
            detail = str(error)
            continue
        detail = f'GET / returned {code}, noindex={"noindex" in headers}, expected body={digest(body) == homepage_sha}'
        if code not in (200, 502, 503, 504):
            raise RuntimeError(detail)
    raise RuntimeError('Nginx did not serve the new release after five checks: ' + detail)


def verify_http(meta, directory, *, stats=False):
    expected = {row['file']: row for row in meta['files']}
    if '/' in meta['publicRoutes']:
        wait_ready(directory, expected['index.html']['sha256'], stats=stats)
    for route in meta['publicRoutes']:
        filename = 'index.html' if route == '/' else route.strip('/') + '/index.html'
        status_code, headers, body = http_probe(route, directory)
        if status_code != 200 or 'noindex' in headers or digest(body) != expected[filename]['sha256']:
            raise RuntimeError(f'Public route {route}: status={status_code}, noindex={"noindex" in headers}, '
                               f'expected body={digest(body) == expected[filename]["sha256"]}')
    for route in ('/legal/offer/', '/legal/privacy/', '/legal/cookies/', '/legal/photo-rules/', '/contacts/'):
        filename = route.strip('/') + '/index.html'
        status_code, _, body = http_probe(route, directory)
        if status_code != 200 or filename not in expected or digest(body) != expected[filename]['sha256']:
            raise RuntimeError(f'Legal or contact route {route}: status={status_code} or body checksum mismatch')
    for route, filename in [('/robots.txt','robots.txt'),('/sitemap.xml','sitemap.xml')]:
        code, headers, body = http_probe(route, directory)
        if code != 200 or digest(body) != expected[filename]['sha256']:
            raise RuntimeError(f'Crawl file {route}: status={code} or body checksum mismatch')
    private = ['/orders/','/admin/','/api/v1/me','/api/v1/admin/articles','/api/v1/media/synthetic-probe','/media/private/synthetic-probe']
    if stats:
        private.extend(['/api/v1/admin/site-stats', '/site-stats/'])
    for route in meta['privateRoutes'] + private:
        code, headers, _ = http_probe(route, directory)
        if code not in (401,403,404) or 'noindex' not in headers:
            raise RuntimeError(f'Private route {route}: status={code}, noindex={"noindex" in headers}')
    code, headers, _ = http_probe('/wish-release-nonexistent-probe/', directory)
    if code != 404 or 'noindex' not in headers:
        raise RuntimeError(f'Unknown route: status={code}, noindex={"noindex" in headers}')
    if stats:
        code, headers, _ = collector_probe(directory)
        if not collector_ready(code, headers):
            raise RuntimeError(f'Collector proxy did not reject the empty probe as expected: HTTP {code}')


def deploy(args, *, on_success=None):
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
    static_only = getattr(args, 'keep_vhost', False)
    if static_only and (candidate != old_config or plan.get('public_stats') is not True
                        or not plan.get('current_link_resolved_target')):
        raise ValueError('Static-only switch requires the exact active vhost, collector and reviewed current target')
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
        rollback = {'old_target':old_target,'new_release':str(release)}
        if static_only:
            previous = CURRENT.resolve(strict=True)
            rollback.update(static_only=True, previous=str(previous), vhost_sha256=digest(old_config),
                            previous_home_sha256=digest((previous/'index.html').read_bytes()))
        atomic_bytes(backup/'rollback.json',json.dumps(rollback).encode(),0o600)
        changed = False
        try:
            release.mkdir(mode=0o755)
            os.chmod(release,0o755)
            extract_checked(archive, release, meta)
            CURRENT.parent.mkdir(parents=True, exist_ok=True)
            changed = True
            atomic_link(CURRENT, str(release))
            if not static_only:
                atomic_bytes(VHOST, candidate, stat.S_IMODE(VHOST.stat().st_mode))
                run(['nginx','-t'])
                run(['systemctl','reload','nginx'])
            if plan.get('public_stats') is True:
                verify_http(meta, backup, stats=True)
            else:
                verify_http(meta, backup)
            atomic_bytes(backup/'success.json',json.dumps({'sourceCommit':meta['sourceCommit'],'archiveSha256':meta['archiveSha256']}).encode(),0o600)
            if on_success:
                on_success(backup)
            print('PASS: public release installed and checked; rollback state: ' + str(backup))
            return backup
        except BaseException:
            if changed:
                if old_target is None:
                    CURRENT.unlink(missing_ok=True)
                else:
                    atomic_link(CURRENT,old_target)
                if static_only:
                    print('ROLLBACK: previous public release pointer restored.')
                else:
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


def rollback_static(directory):
    directory = Path(directory)
    if (os.geteuid() != 0 or directory.parent != STATE or STATE.resolve(strict=True) != STATE
            or directory.resolve(strict=True) != directory
            or any(item.stat().st_uid or stat.S_IMODE(item.stat().st_mode) != 0o700 for item in (directory, STATE))):
        raise ValueError('Rollback requires its original root-only state directory')
    with (STATE/'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = directory/'rollback.json'
        if journal.is_symlink() or journal.stat().st_uid or stat.S_IMODE(journal.stat().st_mode) != 0o600:
            raise ValueError('Unexpected public rollback journal')
        saved = json.loads(journal.read_text())
        if saved.get('static_only') is not True or not CURRENT.is_symlink() or os.readlink(CURRENT) != saved['new_release']:
            raise ValueError('The current release is not the selected static-only deployment')
        previous = Path(saved['previous'])
        if (CURRENT.parent / saved['old_target']).resolve(strict=True) != previous:
            raise ValueError('The previous release target changed')
        read_pinned(previous/'index.html', saved['previous_home_sha256'])
        read_pinned(VHOST, saved['vhost_sha256'])
        atomic_link(CURRENT, saved['old_target'])
        try:
            wait_ready(directory, saved['previous_home_sha256'], stats=True)
        finally:
            (directory/'probe-headers.tmp').unlink(missing_ok=True)
            (directory/'probe-body.tmp').unlink(missing_ok=True)
    print('PASS: previous public release and live collector checked')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    inputs = ('archive','metadata','metadata-sha256','plan','plan-sha256','candidate-vhost')
    for name in inputs:
        parser.add_argument('--'+name)
    parser.add_argument('--keep-vhost', action='store_true')
    parser.add_argument('--rollback-static', type=Path)
    args=parser.parse_args()
    if args.rollback_static is None and not all(getattr(args, name.replace('-', '_')) for name in inputs):
        parser.error('archive, metadata, metadata-sha256, plan, plan-sha256 and candidate-vhost are required')
    def interrupted(*_):
        raise RuntimeError('Deployment interrupted')
    signal.signal(signal.SIGTERM,interrupted)
    try:
        if args.rollback_static is not None:
            rollback_static(args.rollback_static)
        else:
            deploy(args)
    except (ValueError, RuntimeError) as error:
        parser.exit(1, f'Release not completed: {error}\n')
    except (Exception, KeyboardInterrupt) as error:
        parser.exit(1, f'Release not completed: {type(error).__name__}. Check local rollback state.\n')


if __name__ == '__main__':
    main()
