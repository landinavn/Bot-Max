"""Loopback launcher over an already provisioned Prodamus receipt authority."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import stat
from types import SimpleNamespace

from aiohttp import web

from prodamus import ProdamusPayments
from webhook import create_webhook_app

from .ed25519 import sign, verify
from .live import LiveSettlement
from .live_links import LINK_REPORT_LIMIT, LINK_TIMEOUT, link_action
from .registry import RegistryUnavailable, verify_private_file
from .split import listen, load_profile, signer_action, wait_for_stop, writer_action
from .witness import IndependentWitness

FORM_FIELDS = {
    'prodamus_domain', 'prodamus_secret_key', 'prodamus_return_url',
    'prodamus_webhook_url', 'bot_link',
}
FORM_PIN = re.compile(r'[a-f0-9]{64}')


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate payment configuration')
        result[key] = value
    return result


def _configuration(path, fields):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as config:
        info = os.fstat(config.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError('Unsafe role configuration')
        data = config.read(8193)
    if len(data) > 8192:
        raise ValueError('Payment configuration is too large')
    values = json.loads(data, object_pairs_hook=_unique)
    if (not isinstance(values, dict) or values.keys() != fields
            or any(not isinstance(value, str) or not value.strip() for value in values.values())):
        raise ValueError('Unexpected payment configuration')
    return values


def live_scope(root, witness_path, profile, form_file):
    configuration = _configuration(form_file, FORM_FIELDS | {'witness_pin'})
    witness_pin = configuration.pop('witness_pin')
    if not FORM_PIN.fullmatch(witness_pin):
        raise ValueError('Invalid independent witness pin')
    payments = ProdamusPayments(SimpleNamespace(**configuration))
    scope = LiveSettlement(root, payments, IndependentWitness(witness_path, witness_pin), profile)
    return payments, scope


def writer_hostname(path):
    # The writer only receives the merchant hostname; it has no form secret.
    hostname = _configuration(path, {'hostname'})['hostname']
    if (len(hostname) > 253 or not re.fullmatch(r'[a-z0-9][a-z0-9.-]+', hostname)
            or '..' in hostname or not hostname.endswith(('.payform.ru', '.prodamus.ru', '.prodamus.tech'))):
        raise ValueError('Invalid merchant hostname')
    return hostname


async def run(args):
    profile = load_profile(args.profile)
    audience = args.role if args.role in {'max', 'web'} else None
    endpoint = profile.writer(audience).endpoint if audience else profile.signer
    if os.geteuid() != endpoint.uid:
        raise PermissionError('Role UID mismatch')

    if audience:
        profile.verify_target(audience)
        action = writer_action(profile, audience, live_hostname=writer_hostname(args.config))
    else:
        if not args.root or not args.witness:
            raise ValueError('Receipt authority and witness paths required')
        payments, scope = live_scope(args.root, args.witness, profile, args.config)
        await scope._verify_scope()
        if bool(args.image_register) != bool(args.image_cohort):
            raise ValueError('Both image register and cohort are required')
        if args.image_register:
            from entitlements.image_authority import ImageAuthority
            from entitlements.image_cutover import Cutover

            verify_private_file(args.image_register)
            authority = ImageAuthority(args.image_register)
            cutover = Cutover(profile.max.database, profile.web.database, scope.form.merchant_id, args.image_cohort)
            await cutover.verify(authority)
            scope.image_authority = authority
        else:
            from accounts.storage import connect
            from entitlements.image_cutover import source_marker

            async with connect(profile.max.database, 10, readonly=True) as db:
                if await source_marker(db) is not None:
                    raise ValueError('The configured MAX payment target requires its image register')
        if args.role == 'check':
            return
        if args.role == 'recover':
            await scope.recover_pending()
            return
        if args.role == 'controller':
            # Resume confirmed receipts before opening the existing webhook port.
            await scope.recover_pending()
            runner = web.AppRunner(create_webhook_app(payments, live_settlement=scope), access_log=None)
            await runner.setup()
            try:
                await web.TCPSite(runner, '127.0.0.1', args.port).start()
                await wait_for_stop()
            finally:
                await runner.cleanup()
            return
        if args.role == 'links':
            path = args.link_socket
            if (not path or not path.is_absolute() or path != path.resolve()
                    or path in {profile.signer.path, profile.max.endpoint.path, profile.web.endpoint.path}):
                raise ValueError('Use a distinct absolute Web link socket')
            report_accounts = tuple(filter(None, os.getenv('WEB_COMMERCE_REPORT_ACCOUNTS', '').split(',')))
            issue = os.getenv('WEB_PAYFORM_ISSUE_LINKS', 'false')
            if issue not in ('true', 'false'):
                raise ValueError('Invalid Web Payform issue switch')
            action = link_action(scope, issue_enabled=args.issue_links or issue == 'true', report_accounts=report_accounts,
                                 image_packages_only=args.image_packages_only)
        else:
            if not args.private_key:
                raise ValueError('Signer requires its private Ed25519 key')
            verify_private_file(args.private_key)
            probe = ('live-key-check',)
            if not verify(profile.public_key, profile.public_pin, probe, sign(args.private_key, probe)):
                raise ValueError('Signing key does not match the pinned public key')
            action = signer_action(scope.registry, args.private_key, scope.form.merchant_id)

    if args.role == 'links':
        path, allowed_uid = args.link_socket, profile.web.endpoint.uid
        server = await listen(path, allowed_uid, action, timeout=LINK_TIMEOUT, reply_limit=LINK_REPORT_LIMIT)
    else:
        path = endpoint.path
        server = await listen(path, profile.controller_uid, action)
    try:
        async with server:
            await wait_for_stop()
    finally:
        path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description='Existing Prodamus split payment roles')
    parser.add_argument('role', choices=('check', 'controller', 'signer', 'max', 'web', 'recover', 'links'))
    parser.add_argument('profile', type=Path)
    parser.add_argument('config', type=Path)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--witness', type=Path)
    parser.add_argument('--private-key', type=Path)
    parser.add_argument('--link-socket', type=Path)
    parser.add_argument('--image-register', type=Path)
    parser.add_argument('--image-cohort')
    parser.add_argument('--issue-links', action='store_true')
    parser.add_argument('--image-packages-only', action='store_true')
    parser.add_argument('--port', type=int, default=4287)
    args = parser.parse_args()
    if (args.issue_links or args.image_packages_only) and args.role != 'links':
        parser.error('Only the link broker can enable link issuance')
    if not 1024 <= args.port <= 65535:
        parser.error('A nonprivileged loopback port is required')
    try:
        asyncio.run(run(args))
    except (OSError, ValueError, RegistryUnavailable, KeyError, TypeError):
        parser.exit(1, 'Payment role refused or unavailable.\n')
    print(f'{args.role}: completed')


if __name__ == '__main__':
    main()
