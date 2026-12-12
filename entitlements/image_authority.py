"""Authoritative image rights and refund journal, independent of both payment files."""

import re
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
CREATE TABLE IF NOT EXISTS image_link_successors(
  web TEXT NOT NULL, max TEXT NOT NULL, proof TEXT PRIMARY KEY
) STRICT;
CREATE INDEX IF NOT EXISTS image_successors_pair ON image_link_successors(web,max);
CREATE TABLE IF NOT EXISTS image_unlink_cases(
  id TEXT PRIMARY KEY, web TEXT NOT NULL, max TEXT NOT NULL,
  proof TEXT NOT NULL, web_operation TEXT NOT NULL, ownership_evidence TEXT NOT NULL,
  approval TEXT, opened INTEGER NOT NULL, ended INTEGER, finished INTEGER,
  state TEXT NOT NULL CHECK(state IN ('review','ended','finished')),
  UNIQUE(proof)
) STRICT;
CREATE VIEW IF NOT EXISTS image_active_links AS
  SELECT link.* FROM (SELECT * FROM image_links UNION ALL SELECT * FROM image_link_successors) link
  WHERE NOT EXISTS (SELECT 1 FROM image_unlink_cases c WHERE c.proof=link.proof AND c.ended IS NOT NULL);
CREATE TABLE IF NOT EXISTS image_closed_trial_lots(
  lot TEXT PRIMARY KEY REFERENCES image_lots(id), operation TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS image_trials(
  member TEXT PRIMARY KEY, claimed INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS image_trial_restrictions(
  member TEXT PRIMARY KEY, case_id TEXT NOT NULL, termination TEXT NOT NULL,
  basis TEXT NOT NULL, purpose TEXT NOT NULL CHECK(purpose IN ('financial_evidence','legal_claim','statutory_obligation')),
  review_due INTEGER NOT NULL, recorded INTEGER NOT NULL CHECK(review_due>recorded)
) STRICT;
CREATE TABLE IF NOT EXISTS image_trial_erasure_pending(
  member TEXT PRIMARY KEY, operation TEXT NOT NULL UNIQUE,
  approval TEXT NOT NULL, clearance TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS image_trial_erasure_events(
  operation TEXT PRIMARY KEY, approval TEXT NOT NULL, clearance TEXT NOT NULL,
  completed INTEGER NOT NULL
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
CREATE TABLE IF NOT EXISTS image_builder_approvals(
  reservation TEXT PRIMARY KEY REFERENCES image_reservations(id),
  evidence TEXT NOT NULL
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
CREATE TABLE IF NOT EXISTS image_historical_scopes(
  purchase TEXT PRIMARY KEY REFERENCES image_purchases(id),
  bucket TEXT NOT NULL CHECK(bucket IN ('legacy','restricted'))
) STRICT;
CREATE TABLE IF NOT EXISTS image_historical_transfers(
  purchase TEXT PRIMARY KEY REFERENCES image_purchases(id),
  source_lot TEXT NOT NULL REFERENCES image_lots(id),
  lot TEXT NOT NULL UNIQUE REFERENCES image_lots(id),
  units INTEGER NOT NULL CHECK(units>0),
  evidence TEXT NOT NULL UNIQUE,
  created INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS image_transfer_source ON image_historical_transfers(source_lot);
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
        async with connect(self.path, 10) as db, transaction(db):
            for statement in SCHEMA.split(';'):
                if statement.strip():
                    await db.execute(statement)
            # Guard immutable evidence independently of application entrypoints.
            for table in ('image_links', 'image_trials', 'image_lots', 'image_purchases',
                          'image_allocations', 'image_changes', 'image_imports', 'image_historical_transfers', 'image_historical_scopes', 'image_link_successors', 'image_closed_trial_lots', 'image_trial_restrictions', 'image_trial_erasure_events', 'image_builder_approvals'):
                for verb in ('update', 'delete'):
                    await db.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_no_{verb}
                        BEFORE {verb.upper()} ON {table} BEGIN SELECT RAISE(ABORT,'image_history_immutable'); END''')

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
            if await one(db, 'SELECT 1 FROM image_active_links WHERE web=? AND max=?', (web, max_id)):
                return
        async with connect(self.path, 10) as db, transaction(db):
            await self._bind_link(db, web, max_id, proof)

    async def _bind_link(self, db, web, max_id, proof):
        retired = await one(db, """SELECT 1 FROM image_unlink_cases
            WHERE ended IS NOT NULL AND (proof=? OR web_operation=?)""", (proof, proof))
        if retired:
            return
        found = await one(db, 'SELECT * FROM image_active_links WHERE web=? OR max=?', (web, max_id))
        if found:
            if (found['web'], found['max']) != (web, max_id):
                raise Conflict('Image wallet link already bound')
            return
        await self._require_no_link_review(db, (web, max_id))
        if await self._trial_restricted(db, (web, max_id)):
            raise Conflict('A linked account has been terminated')
        await self._change(db, web, 'link_confirmed', max_id, proof, 'link:' + digest(proof))
        await db.execute('INSERT INTO image_link_successors VALUES(?,?,?)', (web, max_id, proof))

    async def _members(self, db, actor):
        link = await one(db, 'SELECT web,max FROM image_active_links WHERE web=? OR max=?', (actor, actor))
        return (actor, actor) if link is None else (link['web'], link['max'])

    async def _require_no_link_review(self, db, members):
        if await one(db, """SELECT 1 FROM image_unlink_cases WHERE state!='finished'
                AND (web IN (?,?) OR max IN (?,?))""", (*members, *members)):
            raise Conflict('Account link is under review')

    async def _availability(self, db, members, *, product, source=None):
        lots = await rows(db, '''SELECT l.*,
             l.quantity
             - COALESCE((SELECT SUM(t.units) FROM image_historical_transfers t WHERE t.source_lot=l.id),0)
             - (SELECT COUNT(*) FROM image_allocations a JOIN image_reservations r
                ON r.id=a.reservation WHERE a.lot=l.id AND r.state!='released')
             - COALESCE((SELECT SUM(f.units) FROM image_refunds f WHERE f.purchase=l.purchase
                         AND f.state!='cancelled'),0) AS available
             FROM image_lots l WHERE l.member IN (?,?) AND (l.expires IS NULL OR l.expires>?)
             AND (? IS NULL OR l.channel=?) AND (? OR l.bucket!='restricted')
             AND NOT EXISTS (SELECT 1 FROM image_closed_trial_lots c WHERE c.lot=l.id)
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
            claimed = await self._trial_restricted(db, members)
            if not claimed:
                claimed = await one(db, 'SELECT 1 FROM image_trials WHERE member IN (?,?)', members)
            return {'balance': sum(r['available'] for r in lots if r['channel'] == 'max' and r['bucket'] != 'restricted'),
                    'promo_image_balance': sum(r['available'] for r in lots if r['channel'] == 'max' and r['bucket'] == 'restricted'),
                    'shared_web_image_balance': sum(r['available'] for r in lots if r['channel'] == 'web'),
                    'free_trial_used': bool(claimed)}

    async def _trial_restricted(self, db, members):
        return bool(await one(db, '''SELECT 1 FROM image_trial_restrictions WHERE member IN (?,?)
            UNION ALL SELECT 1 FROM image_trial_erasure_pending WHERE member IN (?,?) LIMIT 1''', (*members, *members)))

    async def trial(self, channel, owner, *, claim=False):
        actor = member(channel, owner)
        if not claim:
            async with connect(self.path, 10, readonly=True) as db:
                await db.execute('BEGIN')
                members = await self._members(db, actor)
                return not (await self._trial_restricted(db, members) or
                            await one(db, 'SELECT 1 FROM image_trials WHERE member IN (?,?)', members))
        async with connect(self.path, 10) as db, transaction(db):
            members = await self._members(db, actor)
            await self._require_no_link_review(db, members)
            if await self._trial_restricted(db, members) or await one(
                    db, 'SELECT 1 FROM image_trials WHERE member IN (?,?)', members):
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
                    WHERE member=? AND (state IN ('reserved','submitting') OR
                    (state='uncertain' AND generation NOT GLOB 'builder:*'))''', (actor,)):
                raise Conflict('An earlier MAX image operation requires reconciliation')
            members = await self._members(db, actor)
            await self._require_no_link_review(db, members)
            lots = await self._availability(db, members, product=product)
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

    async def approve_builder_compensation(self, owner, request_id, evidence):
        """Persist the operator's approval before attempting any native write."""
        actor = member('max', owner)
        from entitlements.link_review import checked_evidence

        checked_evidence(evidence)
        operation = 'builder:' + token(request_id)
        async with connect(self.path, 10) as db, transaction(db):
            found = await one(db, """SELECT id,state FROM image_reservations
                WHERE member=? AND generation=? AND product='postcard'""", (actor, operation))
            if found is None:
                raise NotFound('Builder reservation missing')
            previous = await one(db, 'SELECT evidence FROM image_builder_approvals WHERE reservation=?',
                                 (found['id'],))
            if previous is not None:
                if previous['evidence'] != evidence:
                    raise Conflict('Builder approval already exists')
                return
            if found['state'] not in ('submitting', 'uncertain'):
                raise InvalidTransition('Compensation requires a dispatched builder reservation')
            await db.execute('INSERT INTO image_builder_approvals VALUES(?,?)', (found['id'], evidence))

    async def builder_approval(self, owner, request_id):
        actor = member('max', owner)
        async with connect(self.path, 10, readonly=True) as db:
            return await one(db, """SELECT p.evidence,r.id FROM image_builder_approvals p
                JOIN image_reservations r ON r.id=p.reservation
                WHERE r.member=? AND r.generation=? AND r.product='postcard'""",
                             (actor, 'builder:' + token(request_id)))

    async def resume_builder_compensation(self, max_path, owner, request_id):
        operation = 'builder:' + token(request_id)
        actor = member('max', owner)
        async with connect(max_path, 5, readonly=True) as db:
            native = await one(db, """SELECT r.evidence FROM postcard_recovery r
                JOIN postcard_requests p USING(request_id) WHERE p.user_id=? AND p.request_id=?
                AND p.status='reconciling' AND p.result_url IS NULL AND r.closed_at IS NULL
                AND r.decision='operator_compensation'""", (owner, request_id))
        if native is None:
            return False
        key = 'builder-recovery:' + operation
        approval = await self.builder_approval(owner, request_id)
        if approval is None:
            # Accept legacy operations only when the exact ledger release already committed.
            async with connect(self.path, 10, readonly=True) as db:
                prior = await one(db, """SELECT c.facts FROM image_changes c
                    JOIN image_reservations r ON r.id=c.subject WHERE c.id=? AND c.member=?
                    AND c.action='released' AND r.member=c.member AND r.generation=?
                    AND r.product='postcard' AND r.state='released'""", (key, actor, operation))
            return prior is not None and prior['facts'] == digest(('compensated', native['evidence']))
        if approval['evidence'] != native['evidence']:
            return False
        result = await self.move('max', owner, approval['id'], 'released', key,
                                 VerifiedOutcome('compensated', approval['evidence']), operator=True)
        return result.state == 'released'

    async def move(self, channel, owner, identifier, target, key, verification=None, *, dispatch=False, operator=False):
        actor = member(channel, owner)
        token(identifier)
        token(key)
        outcomes = {'committed': ('success',), 'released': ('failed', 'not_submitted')}
        if operator and channel == 'max':
            outcomes['released'] += ('compensated',)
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
                if evidence and evidence[0] == 'compensated' and (
                        not found['generation'].startswith('builder:') or found['product'] != 'postcard'
                        or found['state'] not in ('submitting', 'uncertain')):
                    raise InvalidTransition('Compensation requires a dispatched builder reservation')
                await db.execute('UPDATE image_reservations SET state=? WHERE id=?', (target, identifier))
                found['state'] = target
            return inserted if dispatch else self._reservation(found, owner)

    async def allocate_historical(self, order_num, units, purchase_units, amount, evidence):
        """Allocate once using operator evidence covering the invoice and refunds."""
        token(order_num)
        integer(units)
        integer(purchase_units)
        integer(amount)
        if not isinstance(evidence, str) or not re.fullmatch(r'[0-9a-f]{64}', evidence):
            raise InvalidOperation('A verified evidence digest is required')
        async with connect(self.path, 10) as db, transaction(db):
            purchase = await one(db, "SELECT * FROM image_purchases WHERE channel='max' AND order_num=?",
                                 (order_num,))
            if purchase is None:
                raise NotFound('Verified historical MAX purchase missing')
            if purchase['lot'] or (purchase_units, amount) != (purchase['units'], purchase['amount']):
                raise Conflict('Existing purchase allocation or invoice mismatch')
            prior = await one(db, 'SELECT * FROM image_historical_transfers WHERE purchase=?', (purchase['id'],))
            if prior:
                if (prior['units'], prior['evidence']) != (units, evidence):
                    raise Conflict('Historical allocation already recorded')
                return
            if await one(db, 'SELECT 1 FROM image_historical_transfers WHERE evidence=?', (evidence,)):
                raise Conflict('Allocation evidence already used')
            members = await self._members(db, purchase['member'])
            await self._require_no_link_review(db, members)
            if await one(db, """SELECT 1 FROM image_reservations
                    WHERE member IN (?,?) AND state IN ('reserved','submitting','uncertain')""", members):
                raise Conflict('Generation awaits reconciliation')
            if await one(db, """SELECT 1 FROM image_refunds f JOIN image_purchases p ON p.id=f.purchase
                    WHERE (p.member IN (?,?) AND f.state='held') OR (p.id=? AND f.state='confirmed')""",
                         (*members, purchase['id'])):
                raise Conflict('Refund history requires operator review')
            # The stored migration fingerprint must explicitly establish the product scope.
            if not await one(db, """SELECT 1 FROM image_historical_scopes WHERE purchase=?""", (purchase['id'],)):
                raise Conflict('Reconcile historical purchase scope before allocation')
            scope = await one(db, 'SELECT bucket FROM image_historical_scopes WHERE purchase=?', (purchase['id'],))
            lots = await self._availability(db, (purchase['member'], purchase['member']), product='postcard')
            source = next((lot for lot in lots if lot['bucket'] == scope['bucket'] and lot['purchase'] is None), None)
            if source is None or units > min(purchase_units, source['available']):
                raise InsufficientRights('Insufficient proven historical balance')
            identifier = 'historical-purchase:' + purchase['id']
            now = self.now()
            await self._change(db, purchase['member'], 'historical_transfer', purchase['id'],
                               (source['id'], units, evidence), identifier)
            await db.execute('INSERT INTO image_lots VALUES(?,?,?,?,?,?,?,?)',
                             (identifier, purchase['member'], 'max',
                              'restricted' if scope['bucket'] == 'restricted' else 'paid',
                              units, purchase['id'], source['expires'], now))
            await db.execute('INSERT INTO image_historical_transfers VALUES(?,?,?,?,?,?)',
                             (purchase['id'], source['id'], identifier, units, evidence, now))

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
            await self._require_no_link_review(db, await self._members(db, purchase['member']))
            lots = await self._availability(db, (purchase['member'], purchase['member']), product='postcard')
            transfer = await one(db, 'SELECT lot FROM image_historical_transfers WHERE purchase=?', (purchase['id'],))
            lot_id = transfer['lot'] if transfer else purchase['lot']
            lot = next((candidate for candidate in lots if candidate['id'] == lot_id), None)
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
