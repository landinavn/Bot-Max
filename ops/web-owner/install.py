"""Install the isolated owner cabinet without editing the public release or MAX."""

import argparse
from contextlib import contextmanager
import fcntl
import getpass
import grp
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

BUNDLE = Path(__file__).resolve().parent
HOST = 'app.wish-bot.ru'
MAX = Path('/root/Bot-Max')
MAX_HEAD = '30ddbfe4e9bbcbafca2241a414fa1918495e759b'
MAX_TREE = '245b5ffcfeaef8c96e8ce3e3e2ad7c1377db5ad8'
PUBLIC = Path('/var/www/wish-app/current')
PUBLIC_TARGET = Path('/var/lib/wish-app-public-releases/seo-0ea44b310b2b-a1969d47f55a')
VHOST = Path('/etc/nginx/sites-available/wish-app')
VHOST_SHA = '42cdd59be855890d7b33e6fffde27abfc19a0bd74a97518e360e24892fc65962'
NGINX = Path('/etc/nginx/botmax-web-owner')
APPLIED_LINE = b'    include /etc/nginx/botmax-web-owner/account.inc;\n'
PRIVATE_ANCHOR = b'    location ~ ^/(?:account|login|orders|admin|api|__account-test)(?:/|$) {\n'
USER = 'botmax-web-owner'
SERVICE, SOCKET = (USER + '.service', USER + '.socket')
UNITS = Path('/etc/systemd/system')
CONFIG = Path('/etc/botmax-web-owner')
DATA = Path('/var/lib/botmax-web-owner')
APP = Path('/opt/botmax-web-owner')
STATIC = Path('/srv/botmax-web-owner')
STATE = Path('/var/lib/botmax-web-owner-deploy')
PUBLIC_LOCK = Path('/var/lib/wish-app-public-deploy/deploy.lock')
SHA = re.compile(r'[a-f0-9]{64}')
WORD = re.compile(r'[A-Za-z0-9_.\-/]+')
SAFE_SETTINGS = {
    'WEB_API_ENV': 'production', 'WEB_API_ORIGIN': 'https://app.wish-bot.ru', 'WEB_API_SECURE_COOKIES': 'true',
    'BOTMAX_OWNER_DATA_ROOT': str(DATA), 'WEB_API_DATABASE': str(DATA / 'accounts.sqlite3'),
    'WEB_PRIVACY_REGISTRY': str(DATA / 'privacy.sqlite3'), 'WEB_PRIVACY_ENABLED': 'true',
    'WEB_MAX_LINKING_ENABLED': 'false', 'WEB_WORKING_COMMERCE': 'false', 'WEB_COMMERCE_ENABLED': 'false',
    'WEB_PRODAMUS_ENABLED': 'false', 'WEB_CLOSED_SALES_APPROVED': 'false',
    'WEB_CLOSED_PROVIDER_APPROVED': 'false', 'BOTMAX_MEDIA_PERMANENT_DELETE': 'false',
}


class Refused(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def call(*args, payload=None, check=True, timeout=30):
    result = subprocess.run(args, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if check and result.returncode:
        # Never echo credential-bearing stdout, headers, or child tracebacks.
        raise Refused(f'{Path(args[0]).name} {args[1]} exited {result.returncode}')
    return result


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def check_regular(path, *, mode=None):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
            and (mode is None or stat.S_IMODE(info.st_mode) == mode), f'Unsafe path {path.name}')
    return info


def atomic_write(path, data, mode, *, group=0):
    fd, temp = tempfile.mkstemp(prefix='.owner-update-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), 0, group)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temp).unlink(missing_ok=True)


def directory(path, mode):
    try:
        path.mkdir(mode=mode)
        path.chmod(mode)
    except FileExistsError:
        pass
    require(path.is_dir() and path.resolve() == path and path.stat().st_uid == 0
            and stat.S_IMODE(path.stat().st_mode) == mode, f'Unsafe directory {path}')


@contextmanager
def locked():
    directory(STATE, 0o700)
    check_regular(PUBLIC_LOCK)
    with PUBLIC_LOCK.open('rb') as publication, (STATE / 'deploy.lock').open('ab') as owner:
        fcntl.flock(publication, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def verify_bundle():
    totals = (BUNDLE / 'SHA256SUMS').read_text().splitlines()
    for row in totals:
        digest, name = row.split('  ', 1)
        require(SHA.fullmatch(digest) and WORD.fullmatch(name) and not PurePosixPath(name).is_absolute()
                and '..' not in PurePosixPath(name).parts, 'Bad bundle manifest')
        path = BUNDLE / name
        check_regular(path)
        require(file_sha(path) == digest, f'Checksum mismatch: {name}')
    return json.loads((BUNDLE / 'release.json').read_text())


def resources():
    require(sys_platform(), 'Requires Ubuntu 24.04 x86_64 and Python 3.12')
    for command in ('git', 'nginx', 'systemctl', 'systemd-run', 'curl', 'openssl', 'useradd', 'runuser'):
        require(shutil.which(command), f'Required command unavailable: {command}')
    require(call('python3', '-c', 'import ensurepip', check=False).returncode == 0,
            'Install the Ubuntu python3.12-venv package first')
    free = min(shutil.disk_usage(path).free for path in (APP.parent, STATIC.parent, DATA.parent))
    available = int(re.search(r'^MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text(), re.M)[1])
    require(free >= 2048 * 2**20, 'Less than 2 GiB available for the reserved production headroom')
    require(available >= 256 * 1024, 'Less than 256 MiB currently available in RAM')
    print(f'Resources: free >= {free // 2**20} MiB, RAM available {available // 1024} MiB', flush=True)


def sys_platform():
    distribution = Path('/etc/os-release').read_text()
    return ('ID=ubuntu' in distribution.splitlines() and 'VERSION_ID="24.04"' in distribution.splitlines()
            and os.uname().machine == 'x86_64' and tuple(sys.version_info[:2]) == (3, 12))


def production_matches():
    require(call('git', '-C', str(MAX), 'rev-parse', 'HEAD').stdout.decode().strip() == MAX_HEAD, 'Unexpected MAX HEAD')
    require(call('git', '-C', str(MAX), 'rev-parse', 'HEAD^{tree}').stdout.decode().strip() == MAX_TREE,
            'Unexpected MAX tree')
    call('systemctl', 'is-active', '--quiet', 'botmax.service')
    require(PUBLIC.is_symlink() and PUBLIC.resolve(strict=True) == PUBLIC_TARGET, 'Unexpected live storefront target')
    check_regular(VHOST)


def archive_files(name, destination, manifest):
    expected = manifest.copy()
    with tarfile.open(BUNDLE / name, 'r|gz') as archive:
        for member in archive:
            parts = PurePosixPath(member.name)
            require(member.isfile() and WORD.fullmatch(member.name) and not parts.is_absolute()
                    and '..' not in parts.parts and member.name in expected, 'Unexpected archived file')
            body = archive.extractfile(member).read(8 * 1024 * 1024 + 1)
            require(len(body) <= 8 * 1024 * 1024 and checksum(body) == expected.pop(member.name),
                    'Archived file checksum mismatch')
            path = destination / member.name
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            with path.open('xb') as stream:
                stream.write(body)
            path.chmod(0o644)
    require(not expected, 'Archive incomplete')
    for path in destination.rglob('*'):
        if path.is_dir():
            path.chmod(0o755)


def provision_venv_access(venv, gid):
    for path in (venv, *venv.rglob('*')):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            continue  # Python may point to a system interpreter outside the venv.
        directory_entry = stat.S_ISDIR(info.st_mode)
        require(directory_entry or stat.S_ISREG(info.st_mode), 'Unexpected virtual environment file type')
        require(info.st_uid == 0, 'Virtual environment files must remain owned by root')
        os.chown(path, 0, gid, follow_symlinks=False)
        path.chmod(0o750 if directory_entry or info.st_mode & stat.S_IXUSR else 0o640)


def stage(meta):
    require(file_sha(VHOST) == VHOST_SHA, 'Unexpected live Nginx configuration')
    require(not (STATE / 'staged.json').exists(), 'Cabinet already staged')
    for path in (NGINX, CONFIG, DATA, APP, STATIC, UNITS / SERVICE, UNITS / SOCKET):
        require(not path.exists() and not path.is_symlink(), f'Occupied owner-cabinet path {path}')
    created = []
    try:
        try:
            account = pwd.getpwnam(USER)
        except KeyError:
            call('useradd', '--system', '--user-group', '--home-dir', str(DATA),
                 '--shell', '/usr/sbin/nologin', '--no-create-home', USER)
            account = pwd.getpwnam(USER)
        require(account.pw_uid != 0 and account.pw_gid == grp.getgrnam(USER).gr_gid
                and account.pw_dir == str(DATA) and account.pw_shell == '/usr/sbin/nologin',
                'Existing owner service user has unexpected identity')
        for path, mode in ((APP, 0o755), (STATIC, 0o755), (CONFIG, 0o700), (DATA, 0o700), (NGINX, 0o755)):
            directory(path, mode)
            created.append(path)
        os.chown(DATA, account.pw_uid, account.pw_gid)
        runtime = APP / 'app'
        directory(runtime, 0o755)
        archive_files('runtime.tar.gz', runtime, meta['runtime_files'])
        archive_files('closed-assets.tar.gz', STATIC, meta['asset_files'])
        call('python3', '-m', 'venv', str(APP / 'venv'), timeout=150)
        python = str(APP / 'venv/bin/python')
        call(python, '-m', 'pip', '--isolated', 'install', '--no-index', '--require-hashes',
             '--find-links', str(BUNDLE / 'wheelhouse'), '-r', str(BUNDLE / 'requirements.lock'), timeout=150)
        call(python, '-m', 'pip', 'check')
        provision_venv_access(APP / 'venv', account.pw_gid)
        call('runuser', '--user', USER, '--', python, '-IB', '-c', 'import aiosqlite, fastapi, uvicorn')
        settings = (BUNDLE / 'account.env.example').read_bytes().replace(
            b'WEB_API_AUTH_SECRET=\n', b'WEB_API_AUTH_SECRET=' + os.urandom(32).hex().encode() + b'\n')
        atomic_write(CONFIG / 'account.env', settings, 0o600)
        for name in ('account.inc', 'headers.inc'):
            atomic_write(NGINX / name, (BUNDLE / name).read_bytes(), 0o644)
        atomic_write(STATE / 'staged.json', (BUNDLE / 'release.json').read_bytes(), 0o600)
    except BaseException:
        for path in reversed(created):
            shutil.rmtree(path)
        raise
    print(f'Staged. Fill the SMTP and address lines in {CONFIG / "account.env"}.')


def verify_staged(meta):
    marker = STATE / 'staged.json'
    check_regular(marker, mode=0o600)
    require(json.loads(marker.read_text()) == meta, 'Staged snapshot is not this ZIP')
    for directory_path, files in ((APP / 'app', meta['runtime_files']), (STATIC, meta['asset_files'])):
        for name, digest in files.items():
            path = directory_path / name
            check_regular(path, mode=0o644)
            require(file_sha(path) == digest, f'Staged checksum differs: {name}')
    for name in ('account.inc', 'headers.inc'):
        check_regular(NGINX / name, mode=0o644)
        require(file_sha(NGINX / name) == file_sha(BUNDLE / name), 'Staged Nginx fragment differs')
    config = CONFIG / 'account.env'
    check_regular(config, mode=0o600)
    keys = set()
    for line in config.read_text().splitlines():
        if line.startswith('#') or not line.strip():
            continue
        key, equals, value = line.partition('=')
        require(equals and key not in keys and (key in SAFE_SETTINGS or key in {
            'WEB_API_AUTH_SECRET', 'BOTMAX_CLOSED_SMTP_RECIPIENTS', 'BOTMAX_CLOSED_ADMIN_EMAILS',
            'SMTP_HOST', 'SMTP_PORT', 'SMTP_TLS_MODE', 'SMTP_FROM_EMAIL', 'SMTP_USERNAME', 'SMTP_PASSWORD',
            'SMTP_TIMEOUT', 'SMTP_FROM_NAME',
        }), 'Unexpected owner environment assignment')
        if key in SAFE_SETTINGS:
            require(value == SAFE_SETTINGS[key], f'Unsafe owner setting: {key}')
        if key == 'WEB_API_AUTH_SECRET':
            require(SHA.fullmatch(value), 'Use the separate generated auth secret')
        keys.add(key)
    require(set(SAFE_SETTINGS) <= keys, 'Owner environment is incomplete')


def patched_vhost(original):
    require(checksum(original) == VHOST_SHA and original.count(PRIVATE_ANCHOR) == 1
            and original.count(b'server_name app.wish-bot.ru;') == 2, 'Unexpected live Nginx configuration')
    return original.replace(PRIVATE_ANCHOR, APPLIED_LINE + PRIVATE_ANCHOR, 1)


def https(path, password=None, *, get=True, payload=None):
    command = ['curl', '--noproxy', '*', '--silent', '--show-error', '--max-time', '5', '--max-filesize',
               '1048576', '--resolve', f'{HOST}:443:127.0.0.1', '--proto', '=https',
               '--include', f'https://{HOST}{path}']
    if not get:
        command += ['--head']
    if password is not None:
        command += ['--config', '-']
    if payload is not None:
        command += ['-H', f'Origin: https://{HOST}', '-H', 'Content-Type: application/json', '--data', payload]
    result = call(*command, payload=('user = ' + json.dumps('owner:' + password) + '\n').encode()
                  if password is not None else None, check=False)
    require(result.returncode == 0, f'HTTPS {path} (curl {result.returncode})')
    head, _, body = result.stdout.partition(b'\r\n\r\n')
    return int(head.split()[1]), head.lower(), body


def public_ready(meta):
    for path, expected in meta['public_hashes'].items():
        status, headers, body = https(path)
        require(status == 200 and b'noindex' not in headers and checksum(body) == expected,
                f'Public route {path} differs from the verified release: HTTP {status}')
    status, headers, _ = https('/api/public/site-stats', payload='{}')
    require(status == 400 and b'no-store' in headers and b'noindex' in headers,
            'Public statistics collector boundary differs')


def verify_ready(meta, password):
    for path in ('/account', '/account/orders', '/account/works', '/account/balance', '/account/linking', '/account/admin'):
        status, headers, body = https(path, password)
        require(status == 200 and b'noindex' in headers and b'no-store' in headers
                and checksum(body) == meta['asset_files']['closed-account/index.html'],
                f'Cabinet page {path} failed: HTTP {status}')
    for path in ('/account', '/api/v1/auth/csrf', '/api/v1/auth/privacy-notice'):
        status, headers, _ = https(path)
        require(status == 401 and b'noindex' in headers, f'Basic Auth failed on {path}: HTTP {status}')
    status, headers, body = https('/api/v1/auth/csrf', password)
    require(status == 200 and json.loads(body).get('csrf_token') and b'; secure' in headers
            and b'; httponly' in headers, f'Authentication backend failed: HTTP {status}')
    for path in ('/api/v1/me', '/api/v1/account/orders', '/api/v1/admin/owner-cabinet'):
        status, _, _ = https(path, password)
        require(status == 401, f'Application session guard failed on {path}: HTTP {status}')
    for path in ('/api/v1/commerce/packages', '/api/v1/account/max-link/status', '/__account-test/inbox',
                 '/api/v1/me/unknown', '/media/private/owner-probe', '/api/v1/admin/site-stats'):
        status, headers, _ = https(path, password)
        require(status == 404 and b'noindex' in headers, f'Closed route changed on {path}: HTTP {status}')
    public_ready(meta)


def bounded(check):
    for attempt in range(5):
        try:
            check()
            return
        except (Refused, ValueError, subprocess.TimeoutExpired) as error:
            if attempt == 4:
                raise
            time.sleep(0.5 * (attempt + 1))


def restore(meta):
    journal = STATE / 'active.json'
    check_regular(journal, mode=0o600)
    record = json.loads(journal.read_text())
    original = (STATE / 'vhost.before').read_bytes()
    require(checksum(original) == VHOST_SHA and file_sha(VHOST) in (record['new'], VHOST_SHA),
            'Nginx changed since activation. Restore only CABINET include after reviewing the live file.')
    installed = []
    for name in (SOCKET, SERVICE):
        path = UNITS / name
        if path.exists() or path.is_symlink():
            check_regular(path)
            require(file_sha(path) == file_sha(BUNDLE / name), f'Unrelated systemd change: {name}')
            installed.append(name)
    atomic_write(VHOST, original, record['mode'])
    call('nginx', '-t')
    call('systemctl', 'reload', 'nginx')
    if installed:
        call('systemctl', 'stop', *installed)
    if SOCKET in installed:
        call('systemctl', 'disable', SOCKET)
    for name in installed:
        (UNITS / name).unlink()
    call('systemctl', 'daemon-reload')
    bounded(lambda: public_ready(meta))
    journal.rename(STATE / f'rolled-back-{time.time_ns()}.json')
    print('PASS: original public configuration restored, owner cabinet stopped. Private Web records retained.')


def activate(meta, docs, docs_sha):
    verify_staged(meta)
    require(not (STATE / 'active.json').exists(), 'Use rollback before another activation')
    for name in (SERVICE, SOCKET):
        path = UNITS / name
        require(not path.exists() and not path.is_symlink(), f'Systemd unit already exists: {name}')
    original = VHOST.read_bytes()
    candidate = patched_vhost(original)
    public_ready(meta)
    password = getpass.getpass('Basic Auth password (owner, min. 16 printable ASCII characters): ')
    require(16 <= len(password) <= 128 and all(33 <= ord(char) <= 126 for char in password)
            and password == getpass.getpass('Repeat Basic Auth password: '), 'Invalid or mismatched Basic Auth password')
    password_hash = call('openssl', 'passwd', '-6', '-stdin', payload=(password + '\n').encode()).stdout
    atomic_write(NGINX / 'owners.htpasswd', b'owner:' + password_hash, 0o640,
                 group=grp.getgrnam('www-data').gr_gid)
    subprocess.run(('python3', str(BUNDLE / 'prepare-owner.py'), str(docs), docs_sha), check=True)
    atomic_write(STATE / 'vhost.before', original, 0o600)
    mode = stat.S_IMODE(VHOST.stat().st_mode)
    atomic_write(STATE / 'active.json', json.dumps({'new': checksum(candidate), 'mode': mode}).encode(), 0o600)
    try:
        for name in (SERVICE, SOCKET):
            atomic_write(UNITS / name, (BUNDLE / name).read_bytes(), 0o644)
        call('systemctl', 'daemon-reload')
        call('systemctl', 'enable', '--now', SOCKET)
        atomic_write(VHOST, candidate, mode)
        call('nginx', '-t')
        call('systemctl', 'reload', 'nginx')
        bounded(lambda: verify_ready(meta, password))
        production_matches()
    except BaseException:
        restore(meta)
        raise
    print(f'PASS: https://{HOST}/account, Basic Auth user owner. Confirm mailbox delivery with one owner login.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('stage', 'apply', 'rollback'))
    parser.add_argument('--documents', type=Path)
    parser.add_argument('--manifest-sha256')
    args = parser.parse_args()
    require(os.getuid() == 0, 'Run as root')
    os.umask(0o077)
    def interrupt(*_):
        raise Refused('Cabinet operation interrupted')

    signal.signal(signal.SIGTERM, interrupt)
    metadata = verify_bundle()
    with locked():
        if args.action == 'rollback':
            restore(metadata)
        else:
            resources()
            production_matches()
            if args.action == 'stage':
                stage(metadata)
            else:
                require(args.documents is not None and SHA.fullmatch(args.manifest_sha256 or ''),
                        'Supply approved documents and reviewed manifest SHA-256')
                activate(metadata, args.documents, args.manifest_sha256)


if __name__ == '__main__':
    try:
        main()
    except (Refused, OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error) if isinstance(error, Refused) else f'Cabinet operation failed: {type(error).__name__}') from None
