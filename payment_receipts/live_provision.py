"""Initialize the guarded Prodamus scope on explicitly pinned offline candidates."""

import argparse
import asyncio
from hashlib import file_digest
import os
from pathlib import Path
import re
from uuid import UUID

from accounts.migrations import _validate
from accounts.storage import connect, transaction
from entitlements.repository import one
from payment_identity_store import MAX_TABLES
from web_payment_checkout import ATTEMPT_SCHEMA, CHECKOUT_SCHEMA, DRAFT_SCHEMA, MUSIC_DRAFT_SCHEMA, WEB_SCHEMA

from .guard import install_target_guard, target_guard
from .live_runtime import live_scope
from .registry import RegistryUnavailable, new_private_file, verify_private_file
from .split import load_profile
from .witness import IndependentWitness

SHA256 = re.compile(r'[a-f0-9]{64}')


def canonical_path(path):
    if not path.is_absolute() or path != path.resolve():
        raise ValueError('Canonical absolute path required')
    return path


async def prepare_authority(root, witness_path, profile, config):
    canonical_path(root)
    canonical_path(witness_path)
    if os.getuid() != profile.controller_uid:
        raise PermissionError('Run under the payment controller UID')
    if root.is_relative_to(witness_path) or witness_path.is_relative_to(root):
        raise RegistryUnavailable('The payment authority and witness need independent roots')
    if root.exists() or root.is_symlink():
        raise FileExistsError('Refusing to overwrite an existing payment authority')
    _, scope = live_scope(root, witness_path, profile, config)
    scope.witness.secret()
    for audience, path in scope.target_paths.items():
        profile.verify_target(audience)
        if (path.is_relative_to(root) or path.is_relative_to(witness_path)
                or Path(str(path) + '.mandatory').exists()):
            raise ValueError('Select separately prepared and unbound target copies')
        async with connect(path, 5, readonly=True) as db:
            if await one(db, """SELECT 1 FROM sqlite_schema WHERE name IN
                ('synthetic_payment_scope','live_payment_scope','payment_write_guard','account_data_test_format')"""):
                raise RegistryUnavailable('Target already has a payment or TEST authority')
    root.mkdir(mode=0o700, exist_ok=False)
    return scope.registry.provision()


async def _check_max(db):
    for table in MAX_TABLES:
        cursor = await db.execute(f'PRAGMA table_info({table})')
        if not {'order_id', 'status', 'provider_payment_id', 'paid_at'} <= {column['name'] for column in await cursor.fetchall()}:
            raise RegistryUnavailable('Required native payment table is unavailable')
    if not await one(db, "SELECT 1 FROM sqlite_schema WHERE name='payment_recoveries'"):
        raise RegistryUnavailable('Native recovery schema is unavailable')


async def _check_web(db):
    from accounts.migrations import versions

    if await _validate(db) != max(versions()):
        raise RegistryUnavailable('Apply the existing Web account migrations first')
    if await one(db, "SELECT 1 FROM sqlite_schema WHERE name='web_checkouts'"):
        raise RegistryUnavailable('Old checkout records require specific migration')
    found = await one(db, "SELECT 1 FROM sqlite_schema WHERE name='entitlement_events'")
    if found and await one(db, "SELECT 1 FROM entitlement_events WHERE source IN ('synthetic','payment.prodamus') LIMIT 1"):
        raise RegistryUnavailable('Do not rebind an existing Web receipt journal')


async def bind_target(profile, audience, identity, checksum):
    writer = profile.writer(audience)
    if os.getuid() != writer.endpoint.uid:
        raise PermissionError('Use the exact target writer UID')
    profile.verify_target(audience)
    if str(UUID(identity)) != identity or not SHA256.fullmatch(checksum):
        raise ValueError('A pinned target and authority ID are required')
    path = writer.database
    required = Path(str(path) + '.mandatory')
    async with connect(path, 5) as db, transaction(db):
        marker = await one(db, "SELECT 1 FROM sqlite_schema WHERE name='live_payment_scope'")
        if marker is not None:
            if (await one(db, 'SELECT identity FROM live_payment_scope') != {'identity': identity}
                    or await target_guard(db) != (identity, audience, str(profile.public_key), profile.public_pin)):
                raise RegistryUnavailable('Existing target belongs to another authority')
            verify_private_file(required)
            return
        if await one(db, """SELECT 1 FROM sqlite_schema
            WHERE name IN ('synthetic_payment_scope','payment_write_guard','account_data_test_format')"""):
            raise RegistryUnavailable('An existing payment or TEST scope cannot be rebound')
        if any(Path(str(path) + suffix).exists() for suffix in ('-wal','-shm','-journal')):
            raise RegistryUnavailable('Target must be an offline SQLite snapshot')
        with path.open('rb') as current:
            if file_digest(current, 'sha256').hexdigest() != checksum:
                raise RegistryUnavailable('Target checksum differs from the offline approval')
        if await one(db, 'PRAGMA quick_check') != {'quick_check': 'ok'}:
            raise RegistryUnavailable('Target SQLite integrity check failed')
        if audience == 'max':
            await _check_max(db)
        else:
            await _check_web(db)
            for statement in (WEB_SCHEMA, CHECKOUT_SCHEMA, ATTEMPT_SCHEMA, DRAFT_SCHEMA, MUSIC_DRAFT_SCHEMA):
                await db.execute(statement)
        # Leave an incomplete bind fenced for review. A complete bind is idempotent.
        if not required.exists():
            new_private_file(required)
        verify_private_file(required)
        await db.execute('CREATE TABLE live_payment_scope(identity TEXT PRIMARY KEY NOT NULL) STRICT')
        await db.execute('INSERT INTO live_payment_scope VALUES (?)', (identity,))
        await install_target_guard(db, identity, audience, profile.public_key, profile.public_pin)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    roles = parser.add_subparsers(dest='operation', required=True)
    witness = roles.add_parser('witness')
    witness.add_argument('path', type=Path)
    authority = roles.add_parser('authority')
    authority.add_argument('profile', type=Path)
    authority.add_argument('config', type=Path)
    authority.add_argument('root', type=Path)
    authority.add_argument('witness', type=Path)
    target = roles.add_parser('bind-target')
    target.add_argument('profile', type=Path)
    target.add_argument('audience', choices=('max', 'web'))
    target.add_argument('identity')
    target.add_argument('sha256')
    args = parser.parse_args()
    try:
        if args.operation == 'witness':
            print(IndependentWitness.provision(canonical_path(args.path), {}).key_pin)
        elif args.operation == 'authority':
            print(asyncio.run(prepare_authority(args.root, args.witness, load_profile(args.profile), args.config)))
        else:
            asyncio.run(bind_target(load_profile(args.profile), args.audience, args.identity, args.sha256))
    except (OSError, ValueError, RegistryUnavailable) as error:
        parser.exit(1, f'Offline payment provisioning stopped ({type(error).__name__}).\n')


if __name__ == '__main__':
    main()
