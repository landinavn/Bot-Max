"""Owner-only provisioning. Keeps SMTP configuration in systemd and legal text outside the release."""
import hashlib
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys


def command(*args):
    subprocess.run(args, check=True)


def main():
    if len(sys.argv) != 3:
        raise SystemExit('Usage: sudo python3 prepare-owner.py /private/consents <manifest-sha256>')
    import os
    if os.getuid() != 0:
        raise SystemExit('Run as root.')
    source = Path(sys.argv[1])
    checksum = sys.argv[2]
    working = Path('/var/lib/botmax-web-owner')
    if not source.is_absolute() or source.resolve(strict=True) != source or not re.fullmatch('[a-f0-9]{64}', checksum):
        raise SystemExit('Use the absolute private document directory and reviewed SHA-256.')
    if hashlib.file_digest((source / 'manifest.json').open('rb'), 'sha256').hexdigest() != checksum:
        raise SystemExit('Approved consent manifest SHA-256 differs.')
    target = working / 'approved-import'
    if target.exists() or target.is_symlink():
        raise SystemExit('An approved import is pending. Inspect it before retry.')
    target.mkdir(mode=0o700)
    try:
        for name in ('manifest.json', 'personal_data_processing.txt', 'terms_acceptance.txt', 'photo_processing.txt',
                     'third_party_photo_authorization.txt', 'child_data_representative_confirmation.txt',
                     'marketing_messages.txt', 'analytics.txt', 'portfolio_publication.txt'):
            file = source / name
            info = file.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 256 * 1024:
                raise ValueError('Unsafe approved file.')
            destination = target / name
            destination.write_bytes(file.read_bytes())
            destination.chmod(0o600)
            shutil.chown(destination, user='botmax-web-owner', group='botmax-web-owner')
        shutil.chown(target, user='botmax-web-owner', group='botmax-web-owner')
        def provision(*args):
            command('systemd-run', '--quiet', '--wait', '--collect', '--pipe',
                    '-p', 'User=botmax-web-owner', '-p', 'Group=botmax-web-owner',
                    '-p', 'WorkingDirectory=/opt/botmax-web-owner/app',
                    '-p', 'EnvironmentFile=/etc/botmax-web-owner/account.env',
                    '-p', 'ProtectSystem=strict', '-p', 'ProtectHome=yes', '-p', 'PrivateTmp=yes',
                    '-p', 'ReadWritePaths=/var/lib/botmax-web-owner', '-p', 'UMask=0077',
                    '/opt/botmax-web-owner/venv/bin/python', '-B', *args)
        provision('-m', 'web_api.owner_cabinet', 'prepare')
        provision('-m', 'privacy.approved_bundle', str(working / 'privacy.sqlite3'), str(target),
                  '--manifest-sha256', checksum, '--working', '--activate')
        provision('-m', 'web_api.owner_cabinet', 'check')
    finally:
        shutil.rmtree(target)


if __name__ == '__main__':
    main()
