"""Private operator and socket commands for the independent image register."""

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
import os
import stat
from pathlib import Path

from accounts.errors import AccountError
from entitlements.errors import EntitlementError
from entitlements.image_authority import ImageAuthority
from entitlements.image_cutover import Cutover, migrate_image_rights
from entitlements.image_ipc import socket_endpoint, wallet_action
from entitlements.models import VerifiedOutcome
from payment_receipts.registry import RegistryUnavailable, new_private_file, verify_private_file
from payment_receipts.split import listen, load_profile, wait_for_stop


async def run(args):
    if not args.register.is_absolute() or args.register != args.register.resolve():
        raise ValueError('The rights register path must be absolute')
    authority = ImageAuthority(args.register)
    if args.operation == 'initialize':
        new_private_file(args.register)
        await authority.install()
        return
    if args.operation != 'migrate':
        verify_private_file(args.register)
    if args.operation == 'hold-refund':
        return await authority.hold_refund(args.channel, args.order, args.units, args.identifier)
    if args.operation == 'close-refund':
        return await authority.settle_refund(args.identifier, args.outcome, args.evidence, amount=args.amount)
    if args.operation == 'open-operations':
        return await authority.open_operations()
    if args.operation == 'reconcile-generation':
        owner = int(args.owner) if args.channel == 'max' else args.owner
        return await authority.move(args.channel, owner, args.identifier, args.outcome,
                                    'operator:' + args.evidence,
                                    VerifiedOutcome('success' if args.outcome == 'committed' else 'failed', args.evidence))
    profile = load_profile(args.profile)
    config = Cutover(profile.max.database, profile.web.database, args.merchant, args.cohort)
    for channel in ('max', 'web'):
        profile.verify_target(channel)
    if args.operation == 'migrate':
        register = args.register.lstat()
        if (os.geteuid() != 0 or register.st_uid != profile.controller_uid or register.st_nlink != 1
                or not stat.S_ISREG(register.st_mode) or register.st_mode & 0o077):
            raise PermissionError('Offline cutover requires root and the preprovisioned authority file')
        allocation = None
        if args.allocation:
            verify_private_file(args.allocation)
            allocation = json.loads(args.allocation.read_text())
            if type(allocation) is not dict:
                raise ValueError('Historical order allocations must be a mapping')
        await migrate_image_rights(authority, config, allocation)
        return
    if profile.controller_uid != os.geteuid():
        raise PermissionError('Authority service UID required')
    await config.verify(authority)
    sockets = (('max', args.max_socket), ('web', args.web_socket))
    reserved = {profile.max.endpoint.path, profile.web.endpoint.path, profile.signer.path}
    if args.max_socket == args.web_socket or any(path in reserved for _, path in sockets):
        raise ValueError('Use distinct rights service sockets')
    async with AsyncExitStack() as stack:
        for channel, path in sockets:
            endpoint = socket_endpoint(path, profile.writer(channel).endpoint.uid)
            action = wallet_action(authority, config.web_database, channel, max_path=config.max_database)
            server = await listen(endpoint.path, endpoint.uid, action)
            stack.callback(endpoint.path.unlink, missing_ok=True)
            await stack.enter_async_context(server)
        await wait_for_stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('register', type=Path)
    sub = parser.add_subparsers(dest='operation', required=True)
    sub.add_parser('initialize')
    sub.add_parser('open-operations')
    for operation in ('migrate', 'serve'):
        command = sub.add_parser(operation)
        command.add_argument('--profile', type=Path, required=True)
        command.add_argument('--merchant', required=True)
        command.add_argument('--cohort', required=True)
        if operation == 'migrate':
            command.add_argument('--allocation', type=Path)
        else:
            command.add_argument('--max-socket', type=Path, required=True)
            command.add_argument('--web-socket', type=Path, required=True)
    command = sub.add_parser('hold-refund')
    command.add_argument('channel', choices=('max', 'web'))
    command.add_argument('order')
    command.add_argument('units', type=int)
    command.add_argument('identifier')
    command = sub.add_parser('close-refund')
    command.add_argument('identifier')
    command.add_argument('outcome', choices=('confirmed', 'cancelled'))
    command.add_argument('evidence')
    command.add_argument('--amount', type=int, help='Exact confirmed refund amount in kopecks')
    command = sub.add_parser('reconcile-generation')
    command.add_argument('channel', choices=('max', 'web'))
    command.add_argument('owner')
    command.add_argument('identifier')
    command.add_argument('outcome', choices=('committed', 'released'))
    command.add_argument('evidence')
    try:
        result = asyncio.run(run(parser.parse_args()))
    except (OSError, ValueError, AccountError, EntitlementError, RegistryUnavailable):
        parser.exit(1, 'Image rights operation refused. Inspect source markers and verified evidence.\n')
    if result is not None:
        print(json.dumps(result if isinstance(result, dict) else {'state': result.state}))


if __name__ == '__main__':
    main()
