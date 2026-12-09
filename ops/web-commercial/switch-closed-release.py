"""Switch only the prepared closed Web service and its static assets."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time


APPLICATION = Path('/opt/botmax-web-closed/current')
STATIC = Path('/srv/botmax-web-closed/current')
STATE = Path('/var/lib/botmax-web-closed-deploy')
ENVIRONMENT = Path('/etc/botmax-web-closed/account.env')
HOST = 'app.wish-bot.ru'
UNIT = 'botmax-closed-account.service'
SHA = re.compile(r'[a-f0-9]{40}')
SHA256 = re.compile(r'[a-f0-9]{64}')


class Refused(RuntimeError):
    pass


def command(*args):
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=30)


def checksum(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def canonical(path, *, mode=None):
    info = path.lstat()
    if path.resolve(strict=True) != path or info.st_uid != 0 or info.st_mode & 0o022:
        raise Refused('unsafe_release_path')
    if mode is not None and stat.S_IMODE(info.st_mode) != mode:
        raise Refused('unexpected_release_permissions')
    return info


def flush(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def set_link(link, target):
    if target is None:
        link.unlink(missing_ok=True)
    else:
        pending = link.with_name(link.name + '.switching')
        if pending.is_symlink():
            pending.unlink()
        os.symlink(target, pending)
        pending.replace(link)
    flush(link.parent)


def current(link):
    if not link.is_symlink():
        if link.exists():
            raise Refused('unexpected_current_path')
        return None
    target = link.resolve(strict=True)
    canonical(target)
    if target.parent != link.parent / 'releases':
        raise Refused('unexpected_current_destination')
    return str(target)


def validate_tree(path, sha, *, static, manifest=None):
    canonical(path)
    if not path.is_dir() or path.name != sha or not path.parent.name == 'releases':
        raise Refused('incorrect_release_directory')
    if not static:
        git = command('git', '-C', str(path), 'rev-parse', 'HEAD')
        status = command('git', '-C', str(path), 'status', '--porcelain', '--untracked-files=normal')
        if git.returncode or git.stdout.strip() != sha.encode() or status.returncode or status.stdout:
            raise Refused('unexpected_candidate_checkout')
        return
    contents = json.loads(manifest.read_text())
    if (type(contents) is not dict or set(contents) != {'commit','files'} or contents['commit'] != sha
            or type(contents['files']) is not dict):
        raise Refused('invalid_static_manifest')
    files = contents['files']
    if 'closed-account/index.html' not in files or not any(name.startswith('assets/') and name.endswith('.js') for name in files):
        raise Refused('missing_static_entry')
    seen = set()
    for item in path.rglob('*'):
        info = canonical(item)
        if stat.S_ISDIR(info.st_mode):
            continue
        name = item.relative_to(path).as_posix()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or name not in files or checksum(item) != files[name]:
            raise Refused('static_file_checksum_mismatch')
        seen.add(name)
    if seen != set(files):
        raise Refused('missing_static_file')


def write_journal(path, data):
    temporary = path.with_suffix('.next')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(data, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    flush(path.parent)


def system(action):
    if command('systemctl', action, UNIT).returncode:
        raise Refused('closed_web_service_' + action)


def readiness(probe_credentials, expected_index, expected_public):
    def curl(route, *, credentials=False, header=False):
        probes = ('--netrc-file', str(probe_credentials)) if credentials else ()
        output = ('--head',) if header else ()
        return command('curl', '--noproxy', '*', '--silent', '--fail', '--max-time', '4', '--max-filesize', '1048576',
                       '--resolve', f'{HOST}:443:127.0.0.1', '--proto', '=https', *probes, *output, f'https://{HOST}{route}')

    for attempt in range(5):
        result = curl('/account', credentials=True)
        if result.returncode == 0 and hashlib.sha256(result.stdout).hexdigest() == expected_index:
            break
        if attempt == 4:
            raise Refused('account_html_unavailable_or_checksum_mismatch')
        time.sleep(1)
    headers = curl('/account', credentials=True, header=True)
    if headers.returncode or b'x-robots-tag: noindex' not in headers.stdout.lower():
        raise Refused('account_indexing_protection_missing')
    denied = command('curl', '--noproxy', '*', '--silent', '--head', '--max-time', '4',
                     '--resolve', f'{HOST}:443:127.0.0.1', '--proto', '=https', f'https://{HOST}/account')
    if denied.returncode or not denied.stdout.startswith((b'HTTP/2 401', b'HTTP/1.1 401')):
        raise Refused('account_basic_auth_missing')
    endpoint = curl('/api/v1/auth/csrf', credentials=True)
    if endpoint.returncode or not json.loads(endpoint.stdout).get('csrf_token'):
        raise Refused('account_backend_unavailable')
    public = curl('/')
    if public.returncode or hashlib.sha256(public.stdout).hexdigest() != expected_public:
        raise Refused('public_homepage_changed')


def revert(record, links):
    for link, previous, target in zip(links, record['previous'], record['target'], strict=True):
        if current(link) not in (previous, target):
            raise Refused('rollback_target_changed')
    for link, previous in zip(links, record['previous'], strict=True):
        set_link(link, previous)
    system('restart' if record['previous_active'] else 'stop')


def deploy(journal, links, targets, checks):
    record = {'previous': [current(link) for link in links], 'target': list(map(str, targets)),
              'previous_active': command('systemctl','is-active','--quiet',UNIT).returncode == 0}
    if record['previous_active'] and any(path is None for path in record['previous']):
        raise Refused('active_service_without_complete_rollback')
    write_journal(journal, record)
    try:
        for link, target in zip(links, targets, strict=True):
            set_link(link, target)
        system('restart')
        readiness(*checks)
    except BaseException:
        revert(record, links)
        remember_rollback(journal)
        raise


def remember_rollback(journal):
    journal.rename(journal.with_name(f'{journal.stem}.rolled-back-{time.time_ns()}.json'))
    flush(journal.parent)


def ensure_closed(environment):
    values = environment.read_text().splitlines()
    for flag in ('WEB_CLOSED_SALES_APPROVED', 'WEB_CLOSED_PROVIDER_APPROVED', 'BOTMAX_MEDIA_PERMANENT_DELETE'):
        prefix = re.compile(r'^\s*' + flag + r'\s*=')
        assigned = [prefix.sub('', line).strip() for line in values if prefix.match(line)]
        if len(assigned) > 1 or (assigned and assigned[0] not in ('false', "'false'", '"false"')):
            raise Refused('paid_or_destructive_mode_enabled')


def verify_unit(candidate):
    location = command('systemctl', 'show', '-p', 'FragmentPath', '--value', UNIT)
    overrides = command('systemctl', 'show', '-p', 'DropInPaths', '--value', UNIT)
    if location.returncode or overrides.returncode or overrides.stdout.strip():
        raise Refused('unexpected_closed_web_unit')
    unit_file = Path(location.stdout.decode().strip())
    canonical(unit_file)
    if checksum(unit_file) != checksum(candidate / 'ops' / 'web-commercial' / UNIT):
        raise Refused('closed_web_unit_checksum_mismatch')


@contextmanager
def deployment_lock():
    STATE.mkdir(mode=0o700, exist_ok=True)
    canonical(STATE, mode=0o700)
    fd = os.open(STATE / 'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sha')
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--manifest-sha256')
    parser.add_argument('--env-sha256')
    parser.add_argument('--public-sha256')
    parser.add_argument('--probe-credentials', type=Path)
    parser.add_argument('--rollback', action='store_true')
    args = parser.parse_args()
    if os.getuid() != 0 or not SHA.fullmatch(args.sha):
        parser.exit(2, 'Root and a complete reviewed commit SHA are required.\n')
    journal, links = STATE / f'{args.sha}.json', (APPLICATION, STATIC)

    def interrupt(*_):
        raise Refused('closed_release_interrupted')

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    try:
        with deployment_lock():
            for link in links:
                canonical(link.parent)
                canonical(link.parent / 'releases')
            if args.rollback:
                canonical(journal, mode=0o600)
                revert(json.loads(journal.read_text()), links)
                remember_rollback(journal)
            else:
                if journal.exists() or not all(SHA256.fullmatch(value or '') for value in (
                        args.manifest_sha256, args.env_sha256, args.public_sha256)):
                    raise Refused('missing_pins_or_release_already_attempted')
                if args.manifest is None or args.probe_credentials is None:
                    raise Refused('manifest_and_credentials_required')
                canonical(args.manifest, mode=0o600)
                canonical(args.probe_credentials, mode=0o600)
                canonical(ENVIRONMENT, mode=0o600)
                if checksum(args.manifest) != args.manifest_sha256 or checksum(ENVIRONMENT) != args.env_sha256:
                    raise Refused('release_configuration_checksum_mismatch')
                ensure_closed(ENVIRONMENT)
                targets = tuple(link.parent / 'releases' / args.sha for link in links)
                validate_tree(targets[0], args.sha, static=False)
                validate_tree(targets[1], args.sha, static=True, manifest=args.manifest)
                verify_unit(targets[0])
                deploy(journal, links, targets, (args.probe_credentials, checksum(targets[1] / 'closed-account/index.html'),
                                                args.public_sha256))
    except (OSError, ValueError, TypeError, AttributeError, Refused, subprocess.TimeoutExpired) as error:
        parser.exit(1, (str(error) if isinstance(error, Refused) else 'closed_release_check_failed') + '\n')
    print('closed_web_rollback_complete' if args.rollback else 'closed_web_release_checked')


if __name__ == '__main__':
    main()
