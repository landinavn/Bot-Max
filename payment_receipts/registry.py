"""Single synthetic receipt authority and independent rollback checkpoint.

The receipt and order fences follow the RC1 registry. The checkpoint stores only
the authority UUID and its acknowledged sequence, never a second receipt copy.
"""

import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4

from payment_identity import OrderIdentity, PaymentReference


DDL = """
CREATE TABLE authority(identity TEXT PRIMARY KEY, sequence INTEGER NOT NULL CHECK(sequence>=0)) STRICT;
CREATE TABLE receipts(
    provider TEXT NOT NULL, merchant TEXT NOT NULL, receipt TEXT NOT NULL,
    order_num TEXT NOT NULL, channel TEXT CHECK(channel IN ('max','web')),
    product TEXT, snapshot TEXT, entitlement TEXT, fingerprint TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('received','settlement_pending','settled','reconciliation_required')),
    reason TEXT, completed_at INTEGER, historical INTEGER NOT NULL CHECK(historical IN (0,1)),
    PRIMARY KEY(provider,merchant,receipt)
) STRICT;
CREATE TABLE order_claims(
    order_num TEXT PRIMARY KEY, provider TEXT NOT NULL, merchant TEXT NOT NULL, receipt TEXT NOT NULL,
    FOREIGN KEY(provider,merchant,receipt) REFERENCES receipts(provider,merchant,receipt)
) STRICT;
CREATE TABLE reconciliation_required(
    event_key TEXT PRIMARY KEY, provider TEXT NOT NULL, merchant TEXT NOT NULL,
    receipt TEXT, order_num TEXT, amount_kopecks INTEGER, currency TEXT, channel TEXT CHECK(channel IN ('max','web')),
    reason TEXT NOT NULL, received_at INTEGER NOT NULL
) STRICT;
CREATE TABLE manual_recoveries(
    provider TEXT NOT NULL, merchant TEXT NOT NULL, receipt TEXT NOT NULL,
    order_num TEXT NOT NULL, order_number TEXT NOT NULL, owner INTEGER NOT NULL, binding TEXT NOT NULL,
    PRIMARY KEY(provider,merchant,receipt)
) STRICT;
CREATE TABLE operator_decisions(
    id TEXT PRIMARY KEY, event_key TEXT NOT NULL UNIQUE REFERENCES reconciliation_required(event_key),
    actor TEXT NOT NULL, reason TEXT NOT NULL, evidence TEXT NOT NULL, action TEXT NOT NULL,
    provider TEXT, merchant TEXT, receipt TEXT, order_num TEXT, channel TEXT,
    product TEXT, snapshot TEXT, entitlement TEXT, decided_at INTEGER NOT NULL
) STRICT;
CREATE UNIQUE INDEX one_operator_settlement ON operator_decisions(provider,merchant,receipt) WHERE action='settle';
CREATE TRIGGER operator_decisions_immutable_update BEFORE UPDATE ON operator_decisions
BEGIN SELECT RAISE(ABORT,'operator history is immutable'); END;
CREATE TRIGGER operator_decisions_immutable_delete BEFORE DELETE ON operator_decisions
BEGIN SELECT RAISE(ABORT,'operator history is immutable'); END;
CREATE INDEX pending_receipts ON receipts(state,received_at);
"""
CHECKPOINT = 'CREATE TABLE checkpoint(identity TEXT PRIMARY KEY, sequence INTEGER NOT NULL CHECK(sequence>=0)) STRICT'
KEY_FILTER = 'provider=? AND merchant=? AND receipt=?'
TECHNICAL_ID = re.compile(r'[A-Za-z0-9_.:-]{1,200}')


class RegistryUnavailable(RuntimeError):
    """The configured authority is missing, untrusted, stale or locked."""


def fingerprint(*values):
    return sha256(json.dumps(values, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def technical(value):
    return isinstance(value, str) and bool(TECHNICAL_ID.fullmatch(value))


def key(reference):
    return reference.provider, reference.merchant_id, reference.provider_payment_id


@dataclass(frozen=True)
class Observation:
    reference: PaymentReference
    order_num: str
    fingerprint: str
    order: OrderIdentity | None = None
    entitlement: str | None = None
    reason: str | None = None
    historical: bool = False
    amount_kopecks: int | None = None
    currency: str | None = None


def new_private_file(path):
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(descriptor)


def verify_private_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
        raise RegistryUnavailable('Invalid synthetic authority file')


def _open(path):
    verify_private_file(path)
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


class ReceiptRegistry:
    def __init__(self, root: Path, *, clock=time.time):
        self.path = root / 'receipts.sqlite3'
        self.checkpoint = root / 'checkpoint' / 'authority.sqlite3'
        self.clock = clock
        self.settlement_lock = root / 'checkpoint' / 'settlement.lock'

    def provision(self):
        identity = str(uuid4())
        self.checkpoint.parent.mkdir(mode=0o700)
        new_private_file(self.settlement_lock)
        for path, schema, table in ((self.checkpoint, CHECKPOINT, 'checkpoint'), (self.path, DDL, 'authority')):
            new_private_file(path)
            with closing(_open(path)) as db, db:
                db.executescript(schema)
                db.execute(f'INSERT INTO {table} VALUES (?,0)', (identity,))
        return identity

    async def _run(self, action):
        try:
            return await asyncio.to_thread(self._transaction, action)
        except (OSError, sqlite3.Error) as exc:
            raise RegistryUnavailable('Synthetic receipt store unavailable') from exc

    def _transaction(self, action):
        # A checkpoint transaction serializes the registry commit and publication of
        # the high-water mark across processes. Locks are released on process death.
        with closing(_open(self.checkpoint)) as witness, witness:
            witness.execute('BEGIN IMMEDIATE')
            expected = witness.execute('SELECT identity, sequence FROM checkpoint').fetchone()
            with closing(_open(self.path)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                if type(self) is ReceiptRegistry and db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='witnessed_registry'",
                ).fetchone():
                    raise RegistryUnavailable('Mandatory registry requires the independent witness')
                actual = db.execute('SELECT identity, sequence FROM authority').fetchone()
                if (not expected or not actual or actual['identity'] != expected['identity']
                        or actual['sequence'] < expected['sequence']):
                    raise RegistryUnavailable('Synthetic receipt store is stale or foreign')
                result = action(db, actual['identity'])
                current = actual['sequence']
                if db.total_changes:
                    current += 1
                    db.execute('UPDATE authority SET sequence=?', (current,))
            if current > expected['sequence']:
                witness.execute('UPDATE checkpoint SET sequence=?', (current,))
            return result

    async def identity(self):
        return await self._run(lambda db, identity: identity)

    def _issue(self, db, reference, order_num, reason, event, *, amount=None, currency=None, channel=None):
        receipt = reference.provider_payment_id if technical(reference.provider_payment_id) else None
        order_num = order_num if technical(order_num) else None
        token = fingerprint(reference.provider, reference.merchant_id, receipt, order_num, reason, event)
        db.execute(
            'INSERT OR IGNORE INTO reconciliation_required VALUES (?,?,?,?,?,?,?,?,?,?)',
            (token, reference.provider, reference.merchant_id, receipt, order_num, amount, currency, channel, reason, int(self.clock())),
        )

    @asynccontextmanager
    async def serialize_settlement(self):
        """Keep target application and disputed recovery ordered across processes."""
        try:
            verify_private_file(self.settlement_lock)
            descriptor = os.open(self.settlement_lock, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as exc:
            raise RegistryUnavailable('Synthetic settlement lock unavailable') from exc
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise RegistryUnavailable('Synthetic settlement is busy') from exc
                    await asyncio.sleep(.02)
            yield
        finally:
            os.close(descriptor)

    async def hold(self, reference, order_num, reason, event):
        await self._run(lambda db, _: self._issue(db, reference, order_num, reason, event))

    async def hold_manual(self, reference, order_num):
        """Reserve verified support evidence for a future operator decision."""
        return await self.accept(Observation(
            reference, order_num, fingerprint('manual', order_num), reason='manual_recovery_required',
        ))

    async def accept(self, observation):
        def reserve(db, _):
            reference, order_num = observation.reference, observation.order_num
            if not technical(reference.provider_payment_id) or not technical(order_num):
                self._issue(db, reference, order_num, 'invalid_identifiers', observation.fingerprint)
                return None
            details = {'amount': observation.amount_kopecks, 'currency': observation.currency,
                       'channel': observation.order.channel if observation.order else None}
            args = key(reference)
            old = db.execute(f'SELECT * FROM receipts WHERE {KEY_FILTER}', args).fetchone()
            if old:
                if old['fingerprint'] == observation.fingerprint:
                    return old['state']
                reason = observation.reason or 'contradictory_notice'
                self._issue(db, reference, order_num, reason, observation.fingerprint, **details)
                db.execute(
                    f"""UPDATE receipts SET state=CASE WHEN state='received' THEN 'reconciliation_required'
                            ELSE state END,reason=?
                        WHERE {KEY_FILTER} AND state IN ('received','settlement_pending')""", (reason, *args),
                )
                return None

            previous_claim = db.execute('SELECT provider,merchant,receipt FROM order_claims WHERE order_num=?',
                                        (order_num,)).fetchone()
            reason = observation.reason or ('another_receipt' if previous_claim else None)
            if previous_claim:
                db.execute(
                    f"""UPDATE receipts SET state=CASE WHEN state='received' THEN 'reconciliation_required'
                            ELSE state END,reason='another_receipt'
                        WHERE {KEY_FILTER} AND state IN ('received','settlement_pending')""", tuple(previous_claim),
                )
            order = observation.order
            now = int(self.clock())
            state = 'reconciliation_required' if reason else 'settled' if observation.historical else 'received'
            db.execute(
                'INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (*args, order_num, order.channel if order else None, order.product if order else None,
                 order.snapshot if order else None, observation.entitlement, observation.fingerprint,
                 now, state, reason, now if state == 'settled' else None, int(observation.historical and not reason)),
            )
            if not previous_claim:
                db.execute('INSERT INTO order_claims VALUES (?,?,?,?)', (order_num, *args))
            if reason:
                self._issue(db, reference, order_num, reason, observation.fingerprint, **details)
            return state

        return await self._run(reserve)

    @staticmethod
    def _execution(db, reference):
        row = db.execute(f'SELECT * FROM receipts WHERE {KEY_FILTER}', key(reference)).fetchone()
        if row is None:
            return None
        result = dict(row)
        approved = db.execute(
            f'''SELECT order_num,channel,product,snapshot,entitlement FROM operator_decisions
                WHERE {KEY_FILTER} AND action='settle' ''', key(reference),
        ).fetchone()
        if approved:
            result.update(dict(approved))
        return result

    async def begin_settlement(self, reference):
        def start(db, _):
            args = key(reference)
            db.execute(f"UPDATE receipts SET state='settlement_pending' WHERE {KEY_FILTER} AND state='received'", args)
            row = self._execution(db, reference)
            return row if row and row['state'] == 'settlement_pending' else None

        return await self._run(start)

    async def finish(self, reference, *, reason=None):
        def settle(db, _):
            state = 'reconciliation_required' if reason else 'settled'
            changed = db.execute(
                f"""UPDATE receipts SET state=?, reason=?, completed_at=?
                    WHERE {KEY_FILTER} AND state='settlement_pending'
                    RETURNING order_num,fingerprint""",
                (state, reason, int(self.clock()) if reason is None else None, *key(reference)),
            ).fetchone()
            if changed is not None and reason:
                self._issue(db, reference, changed['order_num'], reason, changed['fingerprint'])

        await self._run(settle)

    async def order_state(self, order_num):
        def read(db, _):
            row = db.execute("""SELECT r.state FROM order_claims c JOIN receipts r
                USING(provider,merchant,receipt) WHERE c.order_num=?""", (order_num,)).fetchone()
            return row['state'] if row else None

        return await self._run(read)

    async def pending(self):
        return await self._run(lambda db, _: [
            PaymentReference(row['merchant'], row['receipt'])
            for row in db.execute("""SELECT merchant,receipt FROM receipts
                    WHERE state IN ('received','settlement_pending') ORDER BY received_at,receipt LIMIT 128""")
        ])
