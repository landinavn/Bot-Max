"""One SQLite writer for linked image credits. Neither channel copies the other's balance."""

import os
from pathlib import Path
from uuid import uuid4

from accounts.models import account_id
from accounts.storage import connect, transaction
from entitlements.errors import Conflict, InsufficientRights, InvalidOperation, InvalidTransition, NotFound
from entitlements.models import Reservation, VerifiedOutcome, token
from entitlements.repository import one, rows

ACTIVE = "('reserved','submitting','uncertain')"
CONFIRMED_MAX = '''SELECT i.account_id,i.provider_subject AS subject, (SELECT o.operation_id FROM account_link_operations o
        WHERE o.account_id=i.account_id AND CAST(o.max_user_id AS TEXT)=i.provider_subject
        AND o.state='completed' ORDER BY o.completed_at DESC,o.rowid DESC LIMIT 1) AS operation_id
    FROM account_identities i
    WHERE i.provider='max' AND i.verified_at IS NOT NULL AND EXISTS (
        SELECT 1 FROM account_link_operations o WHERE o.account_id=i.account_id
        AND CAST(o.max_user_id AS TEXT)=i.provider_subject AND o.state='completed'
        AND o.max_claimed_at IS NOT NULL AND o.max_confirmed_at IS NOT NULL AND o.completed_at IS NOT NULL)'''
SCHEMA = """
CREATE TABLE IF NOT EXISTS shared_max_image_reservations (
    id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, max_user INTEGER NOT NULL,
    generation_ref TEXT NOT NULL, product TEXT NOT NULL, bucket TEXT NOT NULL CHECK(bucket IN ('balance','promo_image_balance')),
    state TEXT NOT NULL CHECK(state IN ('reserved','submitting','uncertain','committed','released')),
    created_at INTEGER NOT NULL, UNIQUE(owner,generation_ref)
) STRICT
"""
SCHEMA_JOURNAL = """
CREATE TABLE IF NOT EXISTS shared_max_image_events (
    key TEXT PRIMARY KEY NOT NULL, reservation TEXT NOT NULL REFERENCES shared_max_image_reservations(id),
    owner TEXT NOT NULL, state TEXT NOT NULL, evidence TEXT, observed_at INTEGER NOT NULL
) STRICT
"""


def configured(database):
    value = os.getenv('BOTMAX_SHARED_IMAGE_WALLET_DB')
    return bool(value and Path(value).is_absolute() and Path(value).resolve() == Path(database).resolve())


async def install(db):
    await db.execute(SCHEMA)
    await db.execute(SCHEMA_JOURNAL)


async def max_link(db, owner):
    match = await one(db, CONFIRMED_MAX + ' AND i.account_id=?', (owner,))
    if not match:
        return None
    value = match['subject']
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 2**63-1 or str(int(value)) != value:
        raise Conflict('Invalid linked MAX identity')
    return int(value)


async def account_for_max(db, user):
    match = await one(db, CONFIRMED_MAX + ' AND i.provider_subject=?', (str(user),))
    return match['account_id'] if match else None


async def max_buckets(db, user):
    row = await one(db, 'SELECT balance,promo_image_balance FROM users WHERE user_id=?', (user,))
    if row is None:
        return {'balance': 0, 'promo_image_balance': 0}
    holds = dict((item['bucket'], item['n']) for item in await rows(db, f'''SELECT bucket,COUNT(*) AS n FROM shared_max_image_reservations
         WHERE max_user=? AND state IN {ACTIVE} GROUP BY bucket''', (user,)))
    return {bucket: max(0, row[bucket]-holds.get(bucket, 0)) for bucket in ('balance', 'promo_image_balance')}


async def legacy_open(db, user, *, exclude=None):
    found = await one(db, '''SELECT COUNT(*) AS n FROM postcard_requests WHERE user_id=? AND request_id IS NOT ?
        AND COALESCE(credit_source,'')!='admin' AND status IN ('reserved','submitting','awaiting_credit')''', (user, exclude))
    return found['n']


async def verified_web_lots(repo, db, owner):
    if owner is None:
        return []
    lots = await repo._lots(db, owner)
    from payment_receipts.guard import digest as receipt_digest

    events = await rows(db, 'SELECT id,source,external_id FROM entitlement_events WHERE account_id=?', (owner,))
    claimed = await one(db, 'SELECT 1 FROM web_trial_claims WHERE owner=?', (owner,))
    linked = await max_link(db, owner)
    if linked is not None and claimed:
        trial = await one(db, 'SELECT free_trial_used FROM users WHERE user_id=?', (linked,))
        if trial is None or trial['free_trial_used']:
            claimed = None
    guarded = await one(db, "SELECT 1 FROM sqlite_schema WHERE name='payment_target_events'")
    proven = set()
    for event in events:
        if event['source'] == 'trial_policy' and claimed:
            proven.add((event['id'], 'trial'))
        elif guarded and event['source'] in ('payment.prodamus', 'synthetic') and await one(db,
                'SELECT 1 FROM payment_target_events WHERE receipt_key=?', (receipt_digest(('web', event['external_id'])),)):
            proven.add((event['id'], 'paid'))
    return [lot for lot in lots if (lot['event_id'], lot['bucket']) in proven]


async def web_available(repo, db, owner, product):
    return sum(lot['quantity'] - lot['reserved'] - lot['consumed'] for lot in await verified_web_lots(repo, db, owner)
               if repo._eligible(lot, 'image_credit', product, None, repo.now()))


async def consume_web(repo, db, owner, product, generation):
    if not owner:
        return False
    try:
        item = await repo._reserve_in(db, owner, dict(kind='image_credit', product=product, quantity=1,
            order_ref=None, generation_ref=generation), generation+':reserve', lots=await verified_web_lots(repo, db, owner))
    except InsufficientRights:
        return False
    await repo._transition_in(db, owner, item.id, 'committed', generation+':commit', VerifiedOutcome('success', generation))
    return True


def reservation(row):
    return Reservation(row['id'], row['owner'], 'image_credit', row['product'], 1, None,
                       row['generation_ref'], row['state'], row['created_at'])


class SharedImageWallet:
    """Private editor adapter bound to the same authority database as MAX."""

    def __init__(self, ledger):
        self.ledger = ledger
        self.path = ledger.path

    async def get_available(self, owner, kind, product, *, order_ref=None):
        owner = account_id(owner)
        self.ledger._request(kind, product, order_ref)
        async with connect(self.path, 5, readonly=True) as db:
            await db.execute('BEGIN')
            linked = await max_link(db, owner)
            if not linked or kind != 'image_credit' or order_ref is not None:
                ordinary = [lot for lot in await self.ledger._lots(db, owner)
                            if self.ledger._eligible(lot, kind, product, order_ref, self.ledger.now())]
                return sum(lot['quantity']-lot['reserved']-lot['consumed'] for lot in ordinary)
            return max(0, sum((await max_buckets(db, linked)).values()) +
                       await web_available(self.ledger, db, owner, product) - await legacy_open(db, linked))

    async def find(self, owner, generation_ref):
        async with connect(self.path, 5, readonly=True) as db:
            match = await one(db, '''SELECT id FROM entitlement_reservations WHERE account_id=? AND generation_ref=?
                UNION ALL SELECT id FROM shared_max_image_reservations WHERE owner=? AND generation_ref=?''',
                              (owner, generation_ref, owner, generation_ref))
            return match['id'] if match else None

    async def reserve(self, owner, kind, product, quantity, *, generation_ref, idempotency_key, order_ref=None):
        owner = account_id(owner)
        self.ledger._request(kind, product, order_ref)
        token(generation_ref)
        token(idempotency_key)
        if kind != 'image_credit' or quantity != 1 or order_ref is not None:
            raise InvalidOperation('One image reservation required')
        payload = dict(kind=kind, product=product, quantity=1, order_ref=None, generation_ref=generation_ref)
        async with connect(self.path, 5) as db, transaction(db):
            active = await one(db, 'SELECT * FROM shared_max_image_reservations WHERE owner=? AND generation_ref=?', (owner, generation_ref))
            if active:
                if active['product'] != product:
                    raise Conflict('The generation is already reserved for another product')
                return reservation(active)
            linked = await max_link(db, owner)
            if not linked:
                return await self.ledger._reserve_in(db, owner, payload, idempotency_key)
            old = await one(db, 'SELECT 1 FROM entitlement_reservations WHERE account_id=? AND generation_ref=?', (owner, generation_ref))
            buckets = await max_buckets(db, linked)
            older_holds = await legacy_open(db, linked)
            if (not old and sum(buckets.values()) + await web_available(self.ledger, db, owner, product) <= older_holds):
                raise InsufficientRights('Недостаточно доступных прав.')
            try:
                return await self.ledger._reserve_in(db, owner, payload, idempotency_key,
                                                    lots=await verified_web_lots(self.ledger, db, owner))
            except InsufficientRights:
                if sum(buckets.values()) <= older_holds:
                    raise
            bucket = 'promo_image_balance' if buckets['promo_image_balance'] else 'balance'
            identifier, now = str(uuid4()), self.ledger.now()
            await db.execute('INSERT INTO shared_max_image_reservations VALUES(?,?,?,?,?,?,?,?)',
                             (identifier, owner, linked, generation_ref, product, bucket, 'reserved', now))
            await db.execute('INSERT INTO shared_max_image_events VALUES(?,?,?,?,NULL,?)',
                             (idempotency_key, identifier, owner, 'reserved', now))
            return Reservation(identifier, owner, kind, product, 1, None, generation_ref, 'reserved', now)

    async def get_reservation(self, owner, reservation_id):
        async with connect(self.path, 5, readonly=True) as db:
            active = await one(db, 'SELECT * FROM shared_max_image_reservations WHERE id=? AND owner=?', (reservation_id, owner))
        return reservation(active) if active else await self.ledger.get_reservation(owner, reservation_id)

    async def _move(self, owner, identifier, state, key, verification=None):
        if state in ('committed','released') and (type(verification) is not VerifiedOutcome or verification.outcome not in
                (('success',) if state == 'committed' else ('failed','not_submitted'))):
            raise InvalidOperation('A verified outcome is required')
        evidence = token(verification.evidence_ref) if verification else None
        token(key)
        async with connect(self.path, 5) as db, transaction(db):
            row = await one(db, 'SELECT * FROM shared_max_image_reservations WHERE id=? AND owner=?', (identifier, owner))
            if row:
                prior = await one(db, 'SELECT * FROM shared_max_image_events WHERE key=?', (key,))
                if prior:
                    if (prior['reservation'], prior['owner'], prior['state'], prior['evidence']) != (identifier, owner, state, evidence):
                        raise Conflict('The command is already bound to another update')
                    return reservation(row)
                valid = {'reserved': {'submitting','uncertain','committed','released'}, 'submitting': {'uncertain','committed','released'},
                         'uncertain': {'committed','released'}}
                if state not in valid.get(row['state'], set()) or (verification and verification.outcome == 'not_submitted' and row['state'] != 'reserved'):
                    raise InvalidTransition('The reservation is protected')
                if state == 'committed':
                    bucket = row['bucket']
                    cursor = await db.execute(f'UPDATE users SET {bucket}={bucket}-1 WHERE user_id=? AND {bucket}>0', (row['max_user'],))
                    if cursor.rowcount != 1:
                        raise InvalidTransition('The reserved balance could not be reconciled')
                await db.execute('UPDATE shared_max_image_reservations SET state=? WHERE id=?', (state, identifier))
                await db.execute('INSERT INTO shared_max_image_events VALUES(?,?,?,?,?,?)',
                                 (key, identifier, owner, state, evidence, self.ledger.now()))
                return reservation({**row, 'state': state})
        if state == 'committed':
            return await self.ledger.commit(owner, identifier, verification=verification, idempotency_key=key)
        if state == 'released':
            return await self.ledger.release(owner, identifier, verification=verification, idempotency_key=key)
        action = self.ledger.mark_submitting if state == 'submitting' else self.ledger.mark_uncertain
        return await action(owner, identifier, idempotency_key=key)

    async def commit(self, owner, identifier, *, verification, idempotency_key):
        return await self._move(owner, identifier, 'committed', idempotency_key, verification)

    async def release(self, owner, identifier, *, verification, idempotency_key):
        return await self._move(owner, identifier, 'released', idempotency_key, verification)

    async def mark_submitting(self, owner, identifier, *, idempotency_key):
        return await self._move(owner, identifier, 'submitting', idempotency_key)

    async def mark_uncertain(self, owner, identifier, *, idempotency_key):
        return await self._move(owner, identifier, 'uncertain', idempotency_key)
