"""Privileged operator entrypoint. Reads private evidence metadata; prints status only."""
import argparse
import asyncio
import json
import os
import stat
from pathlib import Path

from accounts.errors import AccountError
from accounts.storage import connect
from entitlements.repository import one
from account_linking import privacy_review
from entitlements import link_review
from entitlements.errors import EntitlementError
from entitlements.image_authority import ImageAuthority
from entitlements.image_cutover import Cutover
from payment_receipts.registry import RegistryUnavailable, verify_private_file
from payment_receipts.split import load_profile


async def run(args):
    verify_private_file(args.request)
    record = json.loads(args.request.read_bytes())
    if not isinstance(record, dict):
        raise ValueError('Expected private case metadata')
    if args.action == 'intake':
        if set(record) != {'case', 'owner', 'kind'}:
            raise ValueError('Unexpected intake fields')
        return await privacy_review.register(args.web, **record)
    if args.action == 'privacy-inventory':
        if set(record) != {'case'}:
            raise ValueError('Unexpected inventory fields')
        return await privacy_review.inventory(args.web, **record)
    if args.action == 'privacy-review':
        if set(record) != {'case', 'phase', 'evidence'}:
            raise ValueError('Unexpected review fields')
        return await privacy_review.advance(args.web, **record)
    profile = load_profile(args.profile)
    if args.web != profile.web.database:
        raise ValueError('Web database differs from the verified profile')
    if os.geteuid() != 0:
        raise PermissionError('Cross-database review requires the private operator')
    for role in ('max','web'):
        profile.verify_target(role)
    info = args.register.lstat()
    if (args.register.resolve() != args.register or not stat.S_ISREG(info.st_mode)
            or info.st_uid != profile.controller_uid or info.st_nlink != 1 or info.st_mode & 0o077):
        raise RegistryUnavailable('Unexpected register ownership')
    authority = ImageAuthority(args.register)
    await Cutover(profile.max.database, profile.web.database, args.merchant, args.cohort).verify(authority)
    if args.action == 'open-unlink':
        if set(record) != {'identifier', 'owner', 'max_id', 'evidence'}:
            raise ValueError('Unexpected disconnection fields')
        return await link_review.open_case(authority, args.web, **record)
    if args.action == 'approve-unlink':
        if set(record) != {'identifier', 'approval'}:
            raise ValueError('Unexpected approval fields')
        info = args.receipts.lstat()
        if (args.receipts.resolve() != args.receipts or not stat.S_ISREG(info.st_mode)
                or info.st_uid != profile.controller_uid or info.st_nlink != 1 or info.st_mode & 0o077):
            raise RegistryUnavailable('Unexpected receipts ownership')
        async with connect(args.receipts, 10, readonly=True) as db:
            if await one(db, "SELECT 1 FROM receipts WHERE state IN ('received','settlement_pending') LIMIT 1"):
                raise RegistryUnavailable('Reconcile accepted payment notifications before disconnection')
        return await link_review.finish(authority, args.web, **record)
    if set(record) != {'identifier'}:
        raise ValueError('Unexpected preview fields')
    return await link_review.preview(authority, **record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--web', required=True, type=Path)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('intake', 'privacy-inventory', 'privacy-review', 'open-unlink', 'preview-unlink', 'approve-unlink'):
        command = sub.add_parser(action)
        command.add_argument('request', type=Path)
        if action.endswith('-unlink'):
            for key in ('profile', 'register'):
                command.add_argument('--' + key, required=True, type=Path)
            command.add_argument('--merchant', required=True)
            command.add_argument('--cohort', required=True)
        if action == 'approve-unlink':
            command.add_argument('--receipts', required=True, type=Path)
    try:
        result = asyncio.run(run(parser.parse_args()))
    except (OSError, ValueError, AccountError, EntitlementError, RegistryUnavailable):
        parser.exit(1, 'Operator action refused. Review protected evidence, open operations and case state.\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
