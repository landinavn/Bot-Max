"""Offline image rights import. Leave legacy spend fenced after cutover."""

from contextlib import AsyncExitStack
from dataclasses import dataclass
import json
from pathlib import Path

from accounts.storage import connect, transaction
from entitlements.errors import Conflict
from entitlements.image_authority import PRODUCTS, VerifiedImagePurchase, member
from entitlements.models import integer, token
from entitlements.repository import digest, one, rows
from payment_receipts.guard import digest as receipt_digest, target_guard
from payment_receipts.registry import fingerprint
from shared_image_wallet import CONFIRMED_MAX


@dataclass(frozen=True)
class Cutover:
    max_database: Path
    web_database: Path
    merchant: str
    cohort: str

    def __post_init__(self):
        if self.max_database.resolve() == self.web_database.resolve():
            raise ValueError('MAX and Web require separate payment storage')
        token(self.merchant)
        token(self.cohort)

    async def verify(self, authority):
        if len({self.max_database.resolve(), self.web_database.resolve(), Path(authority.path).resolve()}) != 3:
            raise ValueError('The rights register requires separate storage')
        for channel, path in (('max', self.max_database), ('web', self.web_database)):
            async with connect(path, 10, readonly=True) as db:
                if await source_marker(db) != self.cohort:
                    raise Conflict('Existing payment source cutover is unconfirmed')
        if not await authority.provisioned(self.cohort):
            raise Conflict('The image rights import has not completed')


async def source_marker(db):
    if await one(db, "SELECT 1 FROM sqlite_schema WHERE name='image_rights_cutover'"):
        row = await one(db, 'SELECT cohort FROM image_rights_cutover')
        if row is None:
            raise Conflict('Missing image rights cutover marker')
        return row['cohort']
    return None


async def _fence(db, channel, cohort):
    await db.execute('CREATE TABLE IF NOT EXISTS image_rights_cutover(cohort TEXT PRIMARY KEY) STRICT')
    await db.execute('INSERT OR IGNORE INTO image_rights_cutover VALUES(?)', (cohort,))
    if channel == 'max':
        await db.execute('''CREATE TRIGGER IF NOT EXISTS image_rights_max_spend
            BEFORE UPDATE OF balance,promo_image_balance ON users WHEN NEW.balance<OLD.balance
            OR NEW.promo_image_balance<OLD.promo_image_balance BEGIN SELECT RAISE(ABORT,'image_rights_moved'); END''')
    else:
        from entitlements.schema import IMAGE_CUTOVER_TRIGGER

        await db.execute(IMAGE_CUTOVER_TRIGGER.replace('CREATE TRIGGER', 'CREATE TRIGGER IF NOT EXISTS', 1))


async def _legacy_balance(db, owner, channel, bucket, quantity, now, suffix, *, expires=None):
    if quantity or bucket == 'trial':
        await db.execute('INSERT INTO image_lots VALUES(?,?,?,?,?,NULL,?,?)',
                         ('import:' + suffix + ':' + owner, owner, channel, bucket, quantity, expires, now))


def _max_purchase(config, order):
    from promo1111 import validate_order

    restricted = (order['package_id'] or '').startswith('promo1111_') and validate_order(order)[1][3]
    return VerifiedImagePurchase('max', order['user_id'],
                                 fingerprint('prodamus', config.merchant, order['provider_payment_id']),
                                 order['order_id'], order['credits'], order['amount_kopecks'], restricted)


async def verify_historical_scope(authority, config, order_num):
    """Backfill one scope on an already migrated register from the fenced MAX source."""
    await config.verify(authority)
    async with connect(config.max_database, 10, readonly=True) as db:
        order = await one(db, """SELECT * FROM payment_orders WHERE order_id=? AND status='paid'
            AND provider_payment_id IS NOT NULL AND paid_at IS NOT NULL""", (order_num,))
        if order is None:
            raise Conflict('Verified MAX invoice missing')
        purchase = _max_purchase(config, order)
    async with connect(authority.path, 10) as db, transaction(db):
        stored = await one(db, 'SELECT * FROM image_purchases WHERE id=?', (purchase.receipt,))
        if (not stored or stored['lot'] or
                (stored['channel'], stored['member'], stored['order_num'], stored['units'], stored['amount']) !=
                ('max', member('max', purchase.owner), order_num, purchase.units, purchase.amount)):
            raise Conflict('MAX invoice does not match the migrated purchase')
        bucket = 'restricted' if purchase.restricted else 'legacy'
        scope = await one(db, 'SELECT bucket FROM image_historical_scopes WHERE purchase=?', (purchase.receipt,))
        if scope:
            if scope['bucket'] != bucket:
                raise Conflict('Historical scope changed')
        else:
            await db.execute('INSERT INTO image_historical_scopes VALUES(?,?)', (purchase.receipt, bucket))


async def _import_max(authority, target, original, config, allocation):
    # Historical MAX counted a single balance. An operator can assign demonstrably
    # unused units to a purchase using immutable reconciliation evidence.
    unknown = await one(original, '''SELECT 1 FROM postcard_requests WHERE status IN
        ('reserved','submitting','awaiting_credit') AND COALESCE(credit_source,'')!='admin'
        UNION ALL SELECT 1 FROM postcard_recovery_runs WHERE state IN ('submitting','review') LIMIT 1''')
    if unknown:
        raise Conflict('Unresolved MAX image requests must be reconciled before import')
    if await one(original, "SELECT 1 FROM sqlite_schema WHERE name='shared_max_image_reservations'"):
        if await one(original, "SELECT 1 FROM shared_max_image_reservations WHERE state IN ('reserved','submitting','uncertain')"):
            raise Conflict('Unresolved shared image reservations must be reconciled before import')
    assigned = {}
    seen = set()
    for order in await rows(original, """SELECT * FROM payment_orders WHERE status='paid'
             AND provider_payment_id IS NOT NULL AND paid_at IS NOT NULL ORDER BY rowid"""):
        purchase = _max_purchase(config, order)
        units, evidence = allocation.get(purchase.order_num, (0, None))
        integer(units, minimum=0, maximum=purchase.units)
        await authority._purchase(target, purchase, available=units)
        if not units:
            await target.execute('INSERT INTO image_historical_scopes VALUES(?,?)',
                                 (purchase.receipt, 'restricted' if purchase.restricted else 'legacy'))
        if purchase.order_num in allocation:
            seen.add(purchase.order_num)
            token(evidence)
            await authority._change(target, member('max', purchase.owner), 'historical_purchase_allocation', purchase.receipt,
                                    (units, evidence), 'migration-max:' + purchase.receipt)
        if units:
            pair = purchase.owner, 'promo_image_balance' if purchase.restricted else 'balance'
            assigned[pair] = assigned.get(pair, 0) + units
    if seen != set(allocation):
        raise Conflict('Historical purchase allocation has no verified MAX invoice')
    for row in await rows(original, 'SELECT user_id,balance,promo_image_balance,free_trial_used,total_generations FROM users'):
        owner = member('max', row['user_id'])
        balance = row['balance'] - assigned.pop((row['user_id'], 'balance'), 0)
        restricted = row['promo_image_balance'] - assigned.pop((row['user_id'], 'promo_image_balance'), 0)
        if min(balance, restricted) < 0:
            raise Conflict('Historical allocation exceeds the recorded MAX balance')
        if row['free_trial_used']:
            await target.execute('INSERT INTO image_trials VALUES(?,?)', (owner, authority.now()))
            trial = int(balance > 0 and row['total_generations'] == 0)
            await _legacy_balance(target, owner, 'max', 'trial', trial, authority.now(), 'trial')
            balance -= trial
        await _legacy_balance(target, owner, 'max', 'legacy', balance, authority.now(), 'balance')
        await _legacy_balance(target, owner, 'max', 'restricted', restricted, authority.now(), 'promo')
    if assigned:
        raise Conflict('Historical allocation has no native balance owner')


async def _import_web(authority, target, original):
    if await one(original, """SELECT 1 FROM entitlement_reservations WHERE kind='image_credit'
                              AND state IN ('reserved','submitting','uncertain')"""):
        raise Conflict('Unresolved Web image requests must be reconciled before import')
    guard = await target_guard(original)
    if not guard or guard[1] != 'web' or not guard[3].startswith('ed25519:'):
        raise Conflict('Web payment records require the split settlement guard')
    has_refunds = await one(original, "SELECT 1 FROM sqlite_schema WHERE name='web_verified_refunds'")
    for row in await rows(original, '''SELECT g.*,e.source,e.external_id,o.amount_kopecks,
            (SELECT COALESCE(SUM(a.quantity),0) FROM entitlement_allocations a JOIN entitlement_reservations r
             ON r.id=a.reservation_id WHERE a.grant_id=g.id AND r.state='committed') AS used
            FROM entitlement_grants g JOIN entitlement_events e ON e.id=g.event_id
            LEFT JOIN web_payment_orders o ON o.owner=g.account_id AND o.order_num=g.package_ref
            WHERE g.kind='image_credit' ORDER BY g.rowid'''):
        owner = member('web', row['account_id'])
        remaining = row['quantity'] - row['used']
        if sorted(json.loads(row['products'])) != sorted(PRODUCTS) or row['order_ref'] is not None or remaining < 0:
            raise Conflict('Unsupported Web image grant scope')
        if row['bucket'] == 'trial' and row['source'] == 'trial_policy' and row['quantity'] == 1:
            await target.execute('INSERT INTO image_trials VALUES(?,?) ON CONFLICT DO NOTHING', (owner, authority.now()))
            if await one(target, "SELECT 1 FROM image_lots WHERE member=? AND bucket='trial'", (owner,)):
                raise Conflict('Multiple prior Web trial grants')
            await _legacy_balance(target, owner, 'web', 'trial', remaining, authority.now(), 'trial',
                                  expires=row['expires_at'])
        elif row['bucket'] == 'paid' and row['source'] == 'payment.prodamus' and row['amount_kopecks'] and await one(
                original, 'SELECT 1 FROM payment_target_events WHERE receipt_key=?',
                (receipt_digest(('web', row['external_id'])),)):
            if row['expires_at'] is not None:
                raise Conflict('Unexpected expiration of Web image package')
            purchase = VerifiedImagePurchase('web', row['account_id'], row['external_id'], row['package_ref'],
                                             row['quantity'], row['amount_kopecks'])
            await authority._purchase(target, purchase, available=remaining)
            if has_refunds:
                adjustments = await rows(original, 'SELECT * FROM web_verified_refunds WHERE grant_id=?', (row['id'],))
                effective = sum(item['units'] for item in adjustments if item['state'] != 'cancelled')
                if effective > remaining:
                    raise Conflict('Web refund journal exceeds remaining rights')
                for item in adjustments:
                    await target.execute('INSERT INTO image_refunds VALUES(?,?,?,?,?,?,?,?)',
                        (item['id'], purchase.receipt, item['units'], item['amount'], item['state'],
                         item['created'], item['resolved'], item['evidence']))
        elif remaining:
            raise Conflict('Web image grant lacks supported independent evidence')
    for link in await rows(original, CONFIRMED_MAX):
        web, max_id = link['account_id'], link['subject']
        await authority._bind_link(target, member('web', web), member('max', int(max_id)), f"confirmed-operation:{link['operation_id']}")


async def _verify_max_units(target, original):
    imported = {row['member']: (row['ordinary'], row['promo']) for row in await rows(target, '''
        SELECT member,
               SUM(CASE WHEN bucket!='restricted' THEN quantity ELSE 0 END) AS ordinary,
               SUM(CASE WHEN bucket='restricted' THEN quantity ELSE 0 END) AS promo
        FROM image_lots WHERE channel='max' GROUP BY member''')}
    for row in await rows(original, 'SELECT user_id,balance,promo_image_balance FROM users'):
        account = member('max', row['user_id'])
        if imported.pop(account, (0, 0)) != (row['balance'], row['promo_image_balance']):
            raise Conflict('MAX per-account image import totals differ')
    if imported:
        raise Conflict('MAX image import contains an unknown owner')


async def _baseline(max_db, web_db, allocation):
    # Used only before all source markers commit. Any intervening spend or
    # payment requires a new reconciled cutover instead of reusing stale rights.
    statements = (
        (max_db, 'SELECT * FROM users ORDER BY user_id'),
        (max_db, 'SELECT * FROM payment_orders ORDER BY order_id'),
        (max_db, 'SELECT request_id,status FROM postcard_requests ORDER BY request_id'),
        (max_db, 'SELECT id,state FROM postcard_recovery_runs ORDER BY id'),
        (web_db, 'SELECT * FROM entitlement_grants ORDER BY id'),
        (web_db, 'SELECT * FROM entitlement_reservations ORDER BY id'),
        (web_db, 'SELECT * FROM entitlement_allocations ORDER BY reservation_id,grant_id'),
        (web_db, 'SELECT * FROM payment_target_events ORDER BY sequence'),
        (web_db, CONFIRMED_MAX + ' ORDER BY i.account_id'),
    )
    facts = [allocation]
    for db, statement in statements:
        facts.append(await rows(db, statement))
    if await one(web_db, "SELECT 1 FROM sqlite_schema WHERE name='web_verified_refunds'"):
        facts.append(await rows(web_db, 'SELECT * FROM web_verified_refunds ORDER BY id'))
    return digest(facts)


async def migrate_image_rights(authority, config, historical_allocations=None):
    """Requires an offline window for both old writers and the receipt controller."""
    if len({config.max_database.resolve(), config.web_database.resolve(), Path(authority.path).resolve()}) != 3:
        raise ValueError('The rights register requires separate storage')
    allocation = historical_allocations if historical_allocations is not None else {}
    async with AsyncExitStack() as stack:
        # Keep the source write locks until import commits. The import is not
        # serviceable until both independently committed source markers agree.
        sources, markers = [], []
        for path in (config.max_database, config.web_database):
            db = await stack.enter_async_context(connect(path, 10))
            await stack.enter_async_context(transaction(db))
            marker = await source_marker(db)
            if marker not in (None, config.cohort):
                raise Conflict('Source already bound to another rights cutover')
            sources.append(db)
            markers.append(marker)
        async with connect(authority.path, 10) as target, transaction(target):
            prior = await rows(target, 'SELECT channel,cohort FROM image_imports ORDER BY channel')
            if prior:
                if prior != [{'channel': 'max', 'cohort': config.cohort}, {'channel': 'web', 'cohort': config.cohort}]:
                    raise Conflict('Rights registry belongs to a different cutover')
                command = await one(target, "SELECT facts FROM image_changes WHERE id='image-import'")
                if None in markers and (command is None or command['facts'] != digest(await _baseline(*sources, allocation))):
                    raise Conflict('Historical allocation changed during cutover')
            else:
                await _import_max(authority, target, sources[0], config, allocation)
                await _import_web(authority, target, sources[1])
                await _verify_max_units(target, sources[0])
                await authority._change(target, 'image-import', 'baseline', config.cohort,
                                        await _baseline(*sources, allocation), 'image-import')
                await target.executemany('INSERT INTO image_imports VALUES(?,?,?)',
                    ((channel, config.cohort, authority.now()) for channel in ('max', 'web')))
            for channel, source in zip(('max', 'web'), sources):
                await _fence(source, channel, config.cohort)
    await config.verify(authority)
