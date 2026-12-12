"""Transactional permit checks for explicitly guarded synthetic targets."""

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from weakref import WeakKeyDictionary


GUARD_DDL = """CREATE TABLE payment_write_guard(
    identity TEXT NOT NULL, audience TEXT NOT NULL,
    key_path TEXT NOT NULL, key_pin TEXT NOT NULL) STRICT"""
_AUTHORIZED_STATS = WeakKeyDictionary()
EVENTS_DDL = """CREATE TABLE payment_target_events(
    sequence INTEGER PRIMARY KEY, receipt_key TEXT UNIQUE NOT NULL, binding TEXT NOT NULL,
    chain TEXT NOT NULL) STRICT"""


class PaymentAuthorizationError(ValueError):
    """The target cannot verify authority for this exact payment."""


def encode(values):
    return json.dumps(values, ensure_ascii=True, separators=(',', ':'), sort_keys=True).encode()


def digest(values):
    return hashlib.sha256(encode(values)).hexdigest()


def mac(secret, purpose, values):
    return hmac.digest(secret, purpose.encode() + b'\0' + encode(values), 'sha256').hex()


def checked_key(path, pin):
    from .registry import verify_private_file, RegistryUnavailable

    try:
        verify_private_file(Path(path))
        key = Path(path).read_bytes()
    except (OSError, RegistryUnavailable) as exc:
        raise PaymentAuthorizationError('Witness signing key is unavailable') from exc
    if len(key) != 32 or not hmac.compare_digest(hashlib.sha256(key).hexdigest(), pin):
        raise PaymentAuthorizationError('Wrong witness signing key')
    return key


async def one(db, sql, args=()):
    async with db.execute(sql, args) as rows:
        return await rows.fetchone()


async def target_guard(db):
    if await one(db, "SELECT 1 FROM sqlite_schema WHERE name='payment_write_guard'"):
        row = await one(db, 'SELECT identity,audience,key_path,key_pin FROM payment_write_guard')
        if row is None:
            raise PaymentAuthorizationError('Payment guard is damaged')
        return tuple(row)
    location = await one(db, 'PRAGMA database_list')
    if location and location[2]:
        marker = Path(location[2] + '.mandatory')
        if marker.exists() or marker.is_symlink():
            raise PaymentAuthorizationError('A mandatory target cannot fall back to legacy writes')
    return None


async def install_target_guard(db, identity, audience, key_path, key_pin):
    await db.execute(GUARD_DDL)
    await db.execute(EVENTS_DDL)
    await db.execute('INSERT INTO payment_write_guard VALUES (?,?,?,?)', (identity, audience, str(key_path), key_pin))


async def permit_write(db, permit, audience, operation, receipt, order_num, binding, *, active_guard=None):
    """Verify and record authorization in the same transaction as the target effect."""
    guard = active_guard if active_guard is not None else await target_guard(db)
    if guard is None:
        if permit is not None:
            raise PaymentAuthorizationError('Target has no payment guard')
        return
    identity, target, key_path, key_pin = guard
    if target != audience or not isinstance(permit, str) or not receipt or not order_num:
        raise PaymentAuthorizationError('A payment permit is required')
    claims = (identity, audience, operation, receipt, order_num, binding)
    if key_pin.startswith('ed25519:'):
        from .ed25519 import verify

        valid = await asyncio.to_thread(verify, Path(key_path), key_pin, claims, permit)
    else:
        secret = checked_key(key_path, key_pin)
        valid = hmac.compare_digest(mac(secret, 'target-write', claims), permit)
    if not valid:
        raise PaymentAuthorizationError('Payment permit does not match the target write')
    receipt_key = digest((audience, receipt))
    write_binding = digest(claims)
    previous = await one(db, 'SELECT binding FROM payment_target_events WHERE receipt_key=?', (receipt_key,))
    if previous:
        if previous[0] != write_binding:
            raise PaymentAuthorizationError('Receipt is already bound to a different target write')
        _AUTHORIZED_STATS[db] = True
        return
    tip = await one(db, 'SELECT sequence,chain FROM payment_target_events ORDER BY sequence DESC LIMIT 1')
    sequence, chain = tuple(tip) if tip else (0, '')
    await db.execute('INSERT INTO payment_target_events VALUES (?,?,?,?)',
                     (sequence + 1, receipt_key, write_binding, digest((chain, sequence + 1, receipt_key, write_binding))))
    _AUTHORIZED_STATS[db] = True


async def authorize_max(db, product, row, payment_id, permit):
    guard = await target_guard(db)
    if guard is None and permit is None:
        return
    # Rebuild the snapshot from the current row inside the business transaction.
    from payment_identity_store import _legacy_identity

    order = _legacy_identity(product, row).identity
    await permit_write(db, permit, 'max', product, payment_id, order.order_num, order.snapshot, active_guard=guard)


async def forbid_unbound_write(db):
    if await target_guard(db) is not None:
        raise PaymentAuthorizationError('Unbound paid write is disabled')


async def authorize_sale_statistics(db):
    if await target_guard(db) is not None and not (db.in_transaction and _AUTHORIZED_STATS.get(db)):
        raise PaymentAuthorizationError('Sale counters need a verified payment transaction')


def grant_binding(event, idempotency_key):
    from dataclasses import asdict

    return digest((asdict(event), idempotency_key))
