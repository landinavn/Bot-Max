"""Authoritative image rights and refund journal, independent of both payment files."""

import time
from dataclasses import dataclass
from uuid import uuid4

from accounts.models import account_id, max_subject
from accounts.storage import connect, transaction
from entitlements.errors import Conflict, InsufficientRights, InvalidOperation, InvalidTransition, NotFound
from entitlements.models import Reservation, VerifiedOutcome, integer, token
from entitlements.repository import digest, one, rows

PRODUCTS = ('postcard', 'vision_board')
ACTIVE = ('reserved', 'submitting', 'uncertain')
TRANSITIONS = {
    'reserved': ('submitting', 'released'),
    'submitting': ('uncertain', 'committed', 'released'),
    'uncertain': ('committed', 'released'),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS image_links(
  web TEXT PRIMARY KEY, max TEXT NOT NULL UNIQUE,
  proof TEXT NOT NULL UNIQUE
) STRICT;
CREATE TABLE IF NOT EXISTS image_trials(
  member TEXT PRIMARY KEY, claimed INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS image_lots(
  id TEXT PRIMARY KEY, member TEXT NOT NULL, channel TEXT NOT NULL CHECK(channel IN ('max','web')),
  bucket TEXT NOT NULL CHECK(bucket IN ('paid','restricted','trial','legacy')),
  quantity INTEGER NOT NULL CHECK(quantity>=0),
  purchase TEXT, expires INTEGER, created INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS image_lots_member ON image_lots(member,created);
CREATE TABLE IF NOT EXISTS image_purchases(
  id TEXT PRIMARY KEY, member TEXT NOT NULL, channel TEXT NOT NULL CHECK(channel IN ('max','web')),
  order_num TEXT NOT NULL, units INTEGER NOT NULL CHECK(units>0),
  amount INTEGER NOT NULL CHECK(amount>0), lot TEXT REFERENCES image_lots(id),
  UNIQUE(channel,order_num)
) STRICT;
CREATE TABLE IF NOT EXISTS image_reservations(
  id TEXT PRIMARY KEY, member TEXT NOT NULL, product TEXT NOT NULL,
  generation TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('reserved','submitting','uncertain','committed','released')),
  created INTEGER NOT NULL, UNIQUE(member,generation)
) STRICT;
CREATE TABLE IF NOT EXISTS image_allocations(
  reservation TEXT PRIMARY KEY REFERENCES image_reservations(id),
  lot TEXT NOT NULL REFERENCES image_lots(id)
) STRICT;
CREATE INDEX IF NOT EXISTS image_allocations_lot ON image_allocations(lot);
CREATE TABLE IF NOT EXISTS image_refunds(
  id TEXT PRIMARY KEY, purchase TEXT NOT NULL REFERENCES image_purchases(id),
  units INTEGER NOT NULL CHECK(units>0), amount INTEGER NOT NULL CHECK(amount>0),
  state TEXT NOT NULL CHECK(state IN ('held','confirmed','cancelled')),
  created INTEGER NOT NULL, resolved INTEGER, evidence TEXT UNIQUE,
  CHECK((state='held' AND resolved IS NULL AND evidence IS NULL) OR
        (state<>'held' AND resolved IS NOT NULL AND evidence IS NOT NULL))
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS image_refunds_open ON image_refunds(purchase) WHERE state='held';
CREATE TABLE IF NOT EXISTS image_changes(
  id TEXT PRIMARY KEY, member TEXT NOT NULL, action TEXT NOT NULL,
  subject TEXT NOT NULL, facts TEXT NOT NULL, created INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS image_imports(
  channel TEXT PRIMARY KEY, cohort TEXT NOT NULL, completed INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS image_reservations_open ON image_reservations(member,state);
"""


def member(channel, owner):
    if channel == 'max':
        return 'max:' + max_subject(owner)
    if channel == 'web':
        return 'web:' + account_id(owner)
    raise InvalidOperation('Unknown image rights channel')


@dataclass(frozen=True)
class VerifiedImagePurchase:
    """Built after guarded settlement or from explicitly reconciled legacy evidence."""

    channel: str
    owner: str | int
    receipt: str  # canonical payment fingerprint, shared across channels
    order_num: str
    units: int
    amount: int
    restricted: bool = False


class ImageAuthority:
    def __init__(self, path, *, clock=time.time):
        self.path, self.clock = path, clock

    def now(self):
        return int(self.clock())

    async def install(self):
        async with connect(self.path, 10) as db:
            await db.executescript(SCHEMA)
            # Guard immutable evidence independently of application entrypoints.
            for table in ('image_links', 'image_trials', 'image_lots', 'image_purchases',
                          'image_allocations', 'image_changes', 'image_imports'):
                for verb in ('update', 'delete'):
                    await db.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_no_{verb}
                        BEFORE {verb.upper()} ON {table} BEGIN SELECT RAISE(ABORT,'image_history_immutable'); END''')
            await db.commit()

    async def provisioned(self, cohort):
        token(cohort)
        async with connect(self.path, 10, readonly=True) as db:
            imports = await rows(db, 'SELECT channel,cohort FROM image_imports ORDER BY channel')
        return imports == [{'channel': 'max', 'cohort': cohort}, {'channel': 'web', 'cohort': cohort}]

    async def _change(self, db, actor, action, subject, facts, key):
        previous = await one(db, 'SELECT * FROM image_changes WHERE id=?', (key,))
        binding = (actor, action, subject, digest(facts))
        if previous is not None:
            if tuple(previous[field] for field in ('member', 'action', 'subject', 'facts')) != binding:
                raise Conflict('Operation key already used')
            return False
        await db.execute('INSERT INTO image_changes VALUES(?,?,?,?,?,?)', (key, *binding, self.now()))
        return True

    async def link(self, web, max_id, proof):
        web, max_id, proof = member('web', web), member('max', max_id), token(proof)
        async with connect(self.path, 10, readonly=True) as db:
            if await one(db, '''SELECT 1 FROM image_links WHERE web=? AND max=? AND proof=?
                AND EXISTS (SELECT 1 FROM image_changes WHERE id=?)''', (web, max_id, proof, 'link:' + web)):
                return
        async with connect(self.path, 10) as db, transaction(db):
            await self._bind_link(db, web, max_id, proof)

    async def _bind_link(self, db, web, max_id, proof):
        found = await one(db, 'SELECT * FROM image_links WHERE web=? OR max=?', (web, max_id))
        if found and (found['web'], found['max'], found['proof']) != (web, max_id, proof):
            raise Conflict('Image wallet link already bound')
        await self._change(db, web, 'link_confirmed', max_id, proof, 'link:' + web)
        if not found:
            await db.execute('INSERT INTO image_links VALUES(?,?,?)', (web, max_id, proof))

    async def _members(self, db, actor):
        link = await one(db, 'SELECT web,max FROM image_links WHERE web=? OR max=?', (actor, actor))
        return (actor, actor) if link is None else (link['web'], link['max'])

    async def _availability(self, db, members, *, product, source=None):
        lots = await rows(db, '''SELECT l.*,
             l.quantity
             - (SELECT COUNT(*) FROM image_allocations a JOIN image_reservations r
                ON r.id=a.reservation WHERE a.lot=l.id AND r.state!='released')
             - COALESCE((SELECT SUM(f.units) FROM image_refunds f WHERE f.purchase=l.purchase
                         AND f.state!='cancelled'),0) AS available
             FROM image_lots l WHERE l.member IN (?,?) AND (l.expires IS NULL OR l.expires>?)
             AND (? IS NULL OR l.channel=?) AND (? OR l.bucket!='restricted')
             ORDER BY l.bucket!='trial',l.bucket!='restricted',l.expires IS NULL,l.expires,l.created,l.id''',
             (*members, self.now(), source, source, product in PRODUCTS))
        if len(members) == 2 and members[0] != members[1]:
            # Linking may follow two independent historical claims. Preserve any spent
            # or in-flight trial, and expose at most one unused trial to the merged owner.
            occupied = await one(db, '''SELECT 1 FROM image_lots l JOIN image_allocations a ON a.lot=l.id
                JOIN image_reservations r ON r.id=a.reservation
                WHERE l.member IN (?,?) AND l.bucket='trial' AND r.state!='released'
                UNION ALL SELECT 1 FROM image_lots WHERE member IN (?,?) AND bucket='trial'
                AND quantity=0 LIMIT 1''', (*members, *members))
            remaining_trial = int(not occupied)
            for lot in lots:
                if lot['bucket'] == 'trial' and lot['available'] > 0:
                    lot['available'] = min(remaining_trial, lot['available'])
                    remaining_trial -= lot['available']
        return lots

    async def available(self, channel, owner, product, *, source=None):
        actor = member(channel, owner)
        if product not in PRODUCTS or source not in (None, 'max', 'web'):
            raise InvalidOperation('Invalid image wallet request')
        async with connect(self.path, 10, readonly=True) as db:
            await db.execute('BEGIN')
            return sum(lot['available'] for lot in await self._availability(
                db, await self._members(db, actor), product=product, source=source))

    async def max_view(self, owner):
        actor = member('max', owner)
        async with connect(self.path, 10, readonly=True) as db:
            await db.execute('BEGIN')
            members = await self._members(db, actor)
            lots = await self._availability(db, members, product='postcard')
            claimed = await one(db, 'SELECT 1 FROM image_trials WHERE member IN (?,?)', members)
            return {'balance': sum(r['available'] for r in lots if r['channel'] == 'max' and r['bucket'] != 'restricted'),
                    'promo_image_balance': sum(r['available'] for r in lots if r['channel'] == 'max' and r['bucket'] == 'restricted'),
                    'shared_web_image_balance': sum(r['available'] for r in lots if r['channel'] == 'web'),
                    'free_trial_used': bool(claimed)}

    async def trial(self, channel, owner, *, claim=False):
        actor = member(channel, owner)
        if not claim:
            async with connect(self.path, 10, readonly=True) as db:
                await db.execute('BEGIN')
                return not await one(db, 'SELECT 1 FROM image_trials WHERE member IN (?,?)',
                                     await self._members(db, actor))
        async with connect(self.path, 10) as db, transaction(db):
            if await one(db, 'SELECT 1 FROM image_trials WHERE member IN (?,?)', await self._members(db, actor)):
                return False
            now = self.now()
            await self._change(db, actor, 'trial_claimed', actor, 1, 'trial:' + actor)
            await db.execute('INSERT INTO image_trials VALUES(?,?)', (actor, now))
            await db.execute('INSERT INTO image_lots VALUES(?,?,?,?,?,NULL,NULL,?)',
                             ('trial:' + actor, actor, channel, 'trial', 1, now))
            return True

    async def record_max_recovery(self, owner, receipt, quantity):
        actor = member('max', owner)
        token(receipt)
        integer(quantity)
        async with connect(self.path, 10) as db, transaction(db):
            identifier = 'max-recovery:' + receipt
            if await self._change(db, actor, 'photo_recovery_bonus', receipt, quantity, identifier):
                await db.execute('INSERT INTO image_lots VALUES(?,?,?,?,?,NULL,NULL,?)',
                                 (identifier, actor, 'max', 'legacy', quantity, self.now()))

    async def record_purchase(self, purchase, *, available=None):
        if type(purchase) is not VerifiedImagePurchase:
            raise InvalidOperation('Verified payment evidence required')
        async with connect(self.path, 10) as db, transaction(db):
            await self._purchase(db, purchase, available=available)

    async def _purchase(self, db, purchase, *, available=None):
        actor = member(purchase.channel, purchase.owner)
        receipt, order_num = token(purchase.receipt), token(purchase.order_num)
        integer(purchase.units)
        integer(purchase.amount, maximum=2**63-1)
        if available is None:
            available = purchase.units
        integer(available, minimum=0, maximum=purchase.units)
        lot = 'purchase:' + receipt if available else None
        values = (receipt, actor, purchase.channel, order_num, purchase.units, purchase.amount, lot)
        prior = await one(db, 'SELECT * FROM image_purchases WHERE id=? OR (channel=? AND order_num=?)',
                          (receipt, purchase.channel, order_num))
        if prior is not None:
            if tuple(prior.values()) != values:
                raise Conflict('Purchase evidence changed')
            if lot:
                found = await one(db, 'SELECT quantity,bucket FROM image_lots WHERE id=?', (lot,))
                if (found['quantity'], found['bucket']) != (available, 'restricted' if purchase.restricted else 'paid'):
                    raise Conflict('Purchase units changed')
            return
        if lot:
            await db.execute('INSERT INTO image_lots VALUES(?,?,?,?,?,?,NULL,?)',
                             (lot, actor, purchase.channel, 'restricted' if purchase.restricted else 'paid',
                              available, receipt, self.now()))
        await db.execute('INSERT INTO image_purchases VALUES(?,?,?,?,?,?,?)', values)

    def _reservation(self, row, owner):
        return Reservation(row['id'], owner, 'image_credit', row['product'], 1, None,
                           row['generation'], row['state'], row['created'])

    async def reserve(self, channel, owner, product, generation, key):
        actor = member(channel, owner)
        if product not in PRODUCTS:
            raise InvalidOperation('Invalid image product')
        token(generation)
        token(key)
        async with connect(self.path, 10) as db, transaction(db):
            found = await one(db, 'SELECT * FROM image_reservations WHERE member=? AND generation=?', (actor, generation))
            if found:
                if found['product'] != product:
                    raise Conflict('Generation request changed')
                await self._change(db, actor, 'reserve', found['id'], (generation, product), key)
                return self._reservation(found, owner)
            if channel == 'max' and await one(db, '''SELECT 1 FROM image_reservations
                    WHERE member=? AND state IN ('reserved','submitting','uncertain')''', (actor,)):
                raise Conflict('An earlier MAX image operation requires reconciliation')
            lots = await self._availability(db, await self._members(db, actor), product=product)
            lot = next((row for row in lots if row['available'] > 0), None)
            if lot is None:
                raise InsufficientRights('Недостаточно доступных прав.')
            identifier = str(uuid4())
            await self._change(db, actor, 'reserve', identifier, (generation, product), key)
            await db.execute('INSERT INTO image_reservations VALUES(?,?,?,?,?,?)',
                             (identifier, actor, product, generation, 'reserved', self.now()))
            await db.execute('INSERT INTO image_allocations VALUES(?,?)', (identifier, lot['id']))
            found = await one(db, 'SELECT * FROM image_reservations WHERE id=?', (identifier,))
            return self._reservation(found, owner)

    async def find(self, channel, owner, *, identifier=None, generation=None):
        actor = member(channel, owner)
        if (identifier is None) == (generation is None):
            raise InvalidOperation('Specify one reservation reference')
        token(identifier or generation)
        async with connect(self.path, 10, readonly=True) as db:
            found = await one(db, '''SELECT * FROM image_reservations
                WHERE member=? AND (id=? OR generation=?)''', (actor, identifier, generation))
            return self._reservation(found, owner) if found else None

    async def move(self, channel, owner, identifier, target, key, verification=None, *, dispatch=False):
        actor = member(channel, owner)
        token(identifier)
        token(key)
        outcomes = {'committed': ('success',), 'released': ('failed', 'not_submitted')}
        if target in outcomes:
            if type(verification) is not VerifiedOutcome or verification.outcome not in outcomes[target]:
                raise InvalidOperation('Verified generation outcome required')
            evidence = (verification.outcome, token(verification.evidence_ref))
        else:
            if verification is not None or target not in ('submitting', 'uncertain'):
                raise InvalidOperation('Invalid state transition')
            evidence = None
        async with connect(self.path, 10) as db, transaction(db):
            found = await one(db, 'SELECT * FROM image_reservations WHERE member=? AND id=?', (actor, identifier))
            if found is None:
                raise NotFound('Reservation missing')
            inserted = await self._change(db, actor, target, identifier, evidence, key)
            if inserted:
                if target not in TRANSITIONS.get(found['state'], ()):
                    raise InvalidTransition('Reservation state changed')
                if evidence and evidence[0] == 'not_submitted':
                    if found['state'] != 'reserved':
                        raise InvalidTransition('Submission has already started')
                await db.execute('UPDATE image_reservations SET state=? WHERE id=?', (target, identifier))
                found['state'] = target
            return inserted if dispatch else self._reservation(found, owner)

    async def hold_refund(self, channel, order_num, units, identifier):
        token(order_num)
        token(identifier)
        integer(units)
        if channel not in ('max', 'web'):
            raise InvalidOperation('Unknown purchase channel')
        async with connect(self.path, 10) as db, transaction(db):
            purchase = await one(db, 'SELECT * FROM image_purchases WHERE channel=? AND order_num=?',
                                 (channel, order_num))
            if purchase is None:
                raise NotFound('Verified purchase missing')
            previous = await one(db, 'SELECT * FROM image_refunds WHERE id=?', (identifier,))
            if previous:
                if (previous['purchase'], previous['units']) != (purchase['id'], units):
                    raise Conflict('Refund key already used')
                return previous
            prior = await one(db, """SELECT COALESCE(SUM(units),0) AS units,COALESCE(SUM(amount),0) AS amount,
                 COUNT(CASE WHEN state='held' THEN 1 END) AS held FROM image_refunds
                 WHERE purchase=? AND state!='cancelled'""", (purchase['id'],))
            if prior['held']:
                raise Conflict('A prior refund still awaits reconciliation')
            lots = await self._availability(db, (purchase['member'], purchase['member']), product='postcard')
            lot = next((candidate for candidate in lots if candidate['id'] == purchase['lot']), None)
            if lot is None or units > lot['available']:
                raise InsufficientRights('Refund requires unspent rights attributable to the purchase')
            amount = purchase['amount'] * (prior['units'] + units) // purchase['units'] - prior['amount']
            integer(amount, maximum=purchase['amount'])
            await db.execute('INSERT INTO image_refunds VALUES(?,?,?,?,?,?,NULL,NULL)',
                             (identifier, purchase['id'], units, amount, 'held', self.now()))
            await self._change(db, purchase['member'], 'refund_held', identifier, (units, amount), 'refund:hold:' + identifier)
            return await one(db, 'SELECT * FROM image_refunds WHERE id=?', (identifier,))

    async def settle_refund(self, identifier, state, evidence_sha256, *, amount=None):
        token(identifier)
        if (state not in ('confirmed', 'cancelled') or not isinstance(evidence_sha256, str)
                or len(evidence_sha256) != 64 or any(c not in '0123456789abcdef' for c in evidence_sha256)):
            raise InvalidOperation('Verified refund evidence required')
        async with connect(self.path, 10) as db, transaction(db):
            row = await one(db, 'SELECT * FROM image_refunds WHERE id=?', (identifier,))
            if row is None:
                raise NotFound('Refund missing')
            if state == 'confirmed':
                if type(amount) is not int or amount != row['amount']:
                    raise InvalidOperation('The receipt refund amount does not match the held amount')
            elif amount is not None:
                raise InvalidOperation('Rejected refunds cannot record a credited amount')
            if row['state'] != 'held':
                if (row['state'], row['evidence']) != (state, evidence_sha256):
                    raise Conflict('Refund outcome changed')
                return row
            if await one(db, 'SELECT 1 FROM image_refunds WHERE evidence=?', (evidence_sha256,)):
                raise Conflict('Refund evidence already used')
            await db.execute('UPDATE image_refunds SET state=?,resolved=?,evidence=? WHERE id=?',
                             (state, self.now(), evidence_sha256, identifier))
            await self._change(db, 'refund-authority', 'refund_' + state, identifier, evidence_sha256,
                               'refund:outcome:' + identifier)
            return await one(db, 'SELECT * FROM image_refunds WHERE id=?', (identifier,))

    async def committed_trial(self, owner, identifier):
        actor = member('max', owner)
        token(identifier)
        async with connect(self.path, 10, readonly=True) as db:
            return await one(db, """SELECT 1 FROM image_reservations r
                JOIN image_allocations a ON a.reservation=r.id JOIN image_lots l ON l.id=a.lot
                WHERE r.id=? AND r.member=? AND r.state='committed' AND l.bucket='trial'""",
                (identifier, actor)) is not None

    async def refund_summary(self, start, end):
        async with connect(self.path, 10, readonly=True) as db:
            return await rows(db, """SELECT p.channel,
                COUNT(CASE WHEN f.state='held' THEN 1 END) AS pending,
                COUNT(CASE WHEN f.state='confirmed' AND f.resolved>=? AND f.resolved<? THEN 1 END) AS confirmed,
                COALESCE(SUM(CASE WHEN f.state='confirmed' AND f.resolved>=? AND f.resolved<? THEN f.amount END),0) AS amount_kopecks
                FROM image_refunds f JOIN image_purchases p ON p.id=f.purchase
                GROUP BY p.channel ORDER BY p.channel""", (start, end, start, end))

    async def open_operations(self):
        async with connect(self.path, 10, readonly=True) as db:
            await db.execute('BEGIN')
            reservations = await rows(db, """SELECT id,member,product,generation,state,created
                FROM image_reservations WHERE state IN ('reserved','submitting','uncertain')
                ORDER BY created,id LIMIT 101""")
            refunds = await rows(db, """SELECT f.id,p.channel,p.order_num,f.units,f.amount,f.state,f.created
                FROM image_refunds f JOIN image_purchases p ON p.id=f.purchase
                WHERE f.state='held' ORDER BY f.created,f.id LIMIT 101""")
            return {'reservations': reservations[:100], 'reservations_truncated': len(reservations) > 100,
                    'refunds': refunds[:100], 'refunds_truncated': len(refunds) > 100}
