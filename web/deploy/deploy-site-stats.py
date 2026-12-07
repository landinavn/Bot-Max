#!/usr/bin/env python3
"""Install or roll back the owner-approved storefront counters without touching MAX."""

import argparse
import fcntl
import grp
import importlib.util
import json
from pathlib import Path
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time


BUNDLE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('wish_static_deploy', BUNDLE / 'deploy-public.py')
static = importlib.util.module_from_spec(spec)
spec.loader.exec_module(static)
RUNTIME = Path('/opt/wish-app-stats')
UNITS = Path('/etc/systemd/system')
COLLECTOR = 'wish-app-public-stats.service'
REPORT_SOCKET = 'wish-app-public-report.socket'
REPORT = 'wish-app-public-report.service'
SOCKET = Path('/run/wish-app-public-report.sock')
MARKER = static.STATE / 'stats-active.json'
PLAN_NAME = 'wish-app.production-plan.json'
META_NAME = 'wish-app-production-metadata.json'
VHOST_NAME = 'wish-app.production.conf'
RUNTIME_NAME = 'wish-app-stats-runtime.tar.gz'


def secure_directory(path, mode):
    if path.is_symlink() or not path.is_dir() or path.stat().st_uid or stat.S_IMODE(path.stat().st_mode) != mode:
        raise ValueError(f'Unexpected owner or permissions for {path}')


def install_runtime():
    try:
        user = pwd.getpwnam('wish-stats')
    except KeyError:
        static.run(['useradd', '--system', '--user-group', '--no-create-home', '--shell', '/usr/sbin/nologin', 'wish-stats'])
        user = pwd.getpwnam('wish-stats')
    if not 0 < user.pw_uid < 1000 or user.pw_gid != grp.getgrnam('wish-stats').gr_gid or user.pw_shell != '/usr/sbin/nologin':
        raise ValueError('The wish-stats user is not the expected non-login service user')
    if not RUNTIME.exists() and not RUNTIME.is_symlink():
        RUNTIME.mkdir()
        RUNTIME.chmod(0o755)
    secure_directory(RUNTIME, 0o755)
    if shutil.disk_usage(RUNTIME).free < 48 * 1024 * 1024:
        raise ValueError('Insufficient free space on the statistics runtime filesystem')
    active = RUNTIME / 'current'
    if active.is_symlink():
        if active.resolve().parent != RUNTIME:
            raise ValueError('Statistics runtime pointer leaves its dedicated directory')
    elif active.exists():
        raise ValueError('Unexpected statistics runtime pointer')
    release = Path(tempfile.mkdtemp(prefix='release-', dir=RUNTIME))
    with tarfile.open(BUNDLE / RUNTIME_NAME, 'r:gz') as archive:
        seen = set()
        size = 0
        for member in archive:
            parts = member.name.split('/')
            size += member.size
            if (not member.isfile() or not parts or parts[0] not in ('web_api', 'web', 'vendor')
                    or {'', '.', '..'}.intersection(parts) or member.name in seen or size > 24 * 1024 * 1024):
                raise ValueError('Unsafe statistics runtime archive')
            seen.add(member.name)
            path = release / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, path.open('xb') as destination:
                shutil.copyfileobj(source, destination)
            path.chmod(0o644)
    if not {'web_api/public_stats.py', 'web_api/public_stats_report.py', 'web/content/public-stats.json'} <= seen:
        raise ValueError('Incomplete statistics runtime archive')
    for directory, _, _ in os.walk(release):
        Path(directory).chmod(0o755)
    static.atomic_link(active, str(release))


def systemd_action(*arguments):
    static.run(['systemctl', *arguments])


def verify_services():
    for delay in (0, 0.5, 1, 2, 3):
        if delay:
            time.sleep(delay)
        status = subprocess.run(['curl', '--noproxy', '*', '--silent', '--max-time', '2', '--output', '/dev/null',
                                 '--write-out', '%{http_code}', '-H', 'Origin: https://app.wish-bot.ru',
                                 '-H', 'Content-Type: application/json', '--data', '{}',
                                 'http://127.0.0.1:4188/api/public/site-stats'], capture_output=True, timeout=4)
        if status.returncode == 0 and status.stdout == b'400':
            break
    else:
        raise RuntimeError(f'Collector readiness failed: curl exit {status.returncode}, HTTP {status.stdout.decode()}')
    info = SOCKET.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError('Statistics report socket is not root-only')
    probe = static.run(['curl', '--noproxy', '*', '--silent', '--fail', '--max-time', '10', '--unix-socket', str(SOCKET),
                        'http://localhost/'])
    if '<title>Статистика сайта</title>'.encode() not in probe.stdout:
        raise RuntimeError('Statistics report did not render the owner panel')


def stop_services():
    try:
        systemd_action('disable', '--now', REPORT_SOCKET, COLLECTOR)
    finally:
        systemd_action('stop', REPORT)


def preflight(plan, meta):
    if os.geteuid() != 0:
        raise ValueError('Run the owner deployment as root')
    secure_directory(static.STATE, 0o700)
    for executable in ('nginx', 'systemctl', 'curl', 'ss', 'useradd'):
        if shutil.which(executable) is None:
            raise ValueError(f'Missing required command: {executable}')
    static.validate_manifest(meta)
    if plan.get('host') != static.HOST or plan.get('public_stats') is not True:
        raise ValueError('Invalid storefront statistics plan')
    static.read_pinned(static.VHOST, plan['current_vhost_sha256'])
    static.read_pinned(BUNDLE / VHOST_NAME, plan['candidate_vhost_sha256'])
    if not static.CURRENT.is_symlink() or str(static.CURRENT.resolve(strict=True)) != plan['current_link_resolved_target']:
        raise ValueError('Current storefront differs from the reviewed statistics baseline')
    if MARKER.exists() or MARKER.is_symlink():
        raise ValueError('Statistics release already recorded as active')
    if SOCKET.exists() or SOCKET.is_symlink() or static.run(['ss', '-H', '-ltn', 'sport = :4188']).stdout.strip():
        raise ValueError('Port 4188 or the report socket is already in use')
    if shutil.disk_usage(static.RELEASES).free < meta['unpackedBytes'] + static.MARGIN:
        raise ValueError('Insufficient free space for the staged storefront')
    static.run(['nginx', '-t'])
    for name in (COLLECTOR, REPORT, REPORT_SOCKET):
        source, destination = BUNDLE / name, UNITS / name
        if destination.is_symlink() or (destination.exists() and destination.read_bytes() != source.read_bytes()):
            raise ValueError(f'Existing statistics unit differs: {name}')
        for state in ('is-active', 'is-enabled'):
            check = subprocess.run(['systemctl', state, '--quiet', name], timeout=10)
            if check.returncode == 0:
                raise ValueError(f'Existing statistics unit is {state}: {name}')


def apply(args, plan, meta):
    preflight(plan, meta)
    install_runtime()
    for name in (COLLECTOR, REPORT, REPORT_SOCKET):
        static.atomic_bytes(UNITS / name, (BUNDLE / name).read_bytes())
    systemd_action('daemon-reload')
    try:
        systemd_action('enable', '--now', COLLECTOR, REPORT_SOCKET)
        verify_services()

        def activate(backup):
            static.atomic_bytes(MARKER, json.dumps({'backup': backup.name,
                                                   'candidate_vhost_sha256': plan['candidate_vhost_sha256']}).encode(), 0o600)

        static.deploy(args, on_success=activate)
    except BaseException:
        try:
            stop_services()
        except RuntimeError as error:
            print(f'Could not stop statistics units after failure: {error}', flush=True)
        raise


def rollback(plan):
    if os.geteuid() or MARKER.is_symlink() or not MARKER.is_file():
        raise ValueError('No active statistics update was found for this root-only operation')
    saved = json.loads(MARKER.read_bytes())
    if not re.fullmatch(r'release-\d+-[a-z0-9_]+', saved.get('backup', '')):
        raise ValueError('Invalid statistics rollback state')
    backup = static.STATE / saved['backup']
    secure_directory(backup, 0o700)
    rollback_data = json.loads((backup / 'rollback.json').read_bytes())
    target = rollback_data['old_target']
    before = static.read_pinned(backup / 'vhost.before', plan['current_vhost_sha256'])
    expected_release = Path(plan['current_link_resolved_target'])
    if not target or (static.CURRENT.parent / target).resolve(strict=True) != expected_release or not static.CURRENT.is_symlink():
        raise ValueError('Release pointer changed since the statistics deployment')
    if saved['candidate_vhost_sha256'] != plan['candidate_vhost_sha256']:
        raise ValueError('Use the bundle that installed the active statistics release')
    if static.CURRENT.resolve() == expected_release:
        static.read_pinned(static.VHOST, plan['current_vhost_sha256'])
        stop_services()
        MARKER.unlink()
        print('PASS: rollback completed; aggregate database retained')
        return
    if str(static.CURRENT.resolve()) != rollback_data['new_release']:
        raise ValueError('Release pointer changed since the statistics deployment')
    active = static.read_pinned(static.VHOST, saved['candidate_vhost_sha256'])
    mode = stat.S_IMODE(static.VHOST.stat().st_mode)
    try:
        static.atomic_link(static.CURRENT, target)
        static.atomic_bytes(static.VHOST, before, mode)
        static.run(['nginx', '-t'])
        systemd_action('reload', 'nginx')
    except BaseException:
        static.atomic_link(static.CURRENT, rollback_data['new_release'])
        static.atomic_bytes(static.VHOST, active, mode)
        systemd_action('reload', 'nginx')
        raise
    stop_services()
    MARKER.unlink()
    print('PASS: previous storefront restored; aggregate database retained')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--metadata-sha256', required=True)
    parser.add_argument('--plan-sha256', required=True)
    parser.add_argument('--action', dest='action_value', choices=['apply-approved', 'rollback'], required=True)
    options = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, 'Run the owner deployment as root.\n')
    def interrupted(*_):
        raise RuntimeError('Owner deployment interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    try:
        secure_directory(static.STATE, 0o700)
        plan = json.loads(static.read_pinned(BUNDLE / PLAN_NAME, options.plan_sha256))
        with (static.STATE / 'stats-deploy.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if options.action_value == 'rollback':
                with (static.STATE / 'deploy.lock').open('a') as site_lock:
                    fcntl.flock(site_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    rollback(plan)
            else:
                options.archive = str(BUNDLE / 'wish-app-production.tar.gz')
                options.metadata = str(BUNDLE / META_NAME)
                options.plan = str(BUNDLE / PLAN_NAME)
                options.candidate_vhost = str(BUNDLE / VHOST_NAME)
                meta = json.loads(static.read_pinned(options.metadata, options.metadata_sha256))
                apply(options, plan, meta)
    except (ValueError, RuntimeError) as error:
        parser.exit(1, f'Statistics update stopped: {error}\n')
    except (Exception, KeyboardInterrupt) as error:
        parser.exit(1, f'Statistics update stopped: {type(error).__name__}. Check local rollback state.\n')


if __name__ == '__main__':
    main()
