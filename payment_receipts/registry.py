"""Single SQLite receipt authority. State never grants financial rights by itself."""

from contextlib import closing
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4

from accounts.storage import connect, transaction
from entitlements.repository import one, rows

APPLICATION_ID = 0x42505231
TOKEN = re.compile(r'[A-Za-z0-9_.:-]{1,200}')
ANCHOR = 'payment-receipts-test.required'
DATABASE = 'payment-receipts-test.sqlite3'
SCHEMA = """
CREATE TABLE identity(id TEXT PRIMARY KEY) STRICT;
CREATE TABLE receipts(
    merchant TEXT NOT NULL, provider TEXT NOT NULL, receipt TEXT NOT NULL,
    channel TEXT NOT NULL CHECK(channel IN ('max','web')), product TEXT NOT NULL,
    order_id TEXT NOT NULL, owner TEXT, purchase TEXT,
    amount INTEGER NOT NULL, currency TEXT NOT NULL, paid_at INTEGER, received_at INTEGER NOT NULL,
    binding TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('verified','claimed','settlement_pending','settled','reconciliation_required')),
    reason TEXT, settled_at INTEGER,
    PRIMARY KEY(provider,merchant,receipt)
) STRICT;
CREATE INDEX receipt_order_lookup ON receipts(channel,order_id);
CREATE INDEX receipt_pending_lookup ON receipts(channel,state,received_at);
CREATE TABLE order_claims(
    channel TEXT NOT NULL, order_id TEXT NOT NULL, provider TEXT NOT NULL, merchant TEXT NOT NULL, receipt TEXT NOT NULL,
    PRIMARY KEY(channel,order_id),
    FOREIGN KEY(provider,merchant,receipt) REFERENCES receipts(provider,merchant,receipt)
) STRICT;
CREATE TABLE receipt_conflicts(
    provider TEXT NOT NULL, merchant TEXT NOT NULL, receipt TEXT NOT NULL,
    binding TEXT NOT NULL, channel TEXT NOT NULL, order_id TEXT NOT NULL,
    amount INTEGER NOT NULL, currency TEXT NOT NULL, paid_at INTEGER, reason TEXT NOT NULL, received_at INTEGER NOT NULL,
    PRIMARY KEY(provider,merchant,receipt,binding,reason)
) STRICT;
CREATE INDEX conflict_order_lookup ON receipt_conflicts(channel,order_id);
"""


def fingerprint(*values):
    return sha256(json.dumps(values, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()).hexdigest()


class RegistryUnavailable(RuntimeError):
    pass


def technical(value):
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise ValueError('Invalid technical payment identifier')
    return value


@dataclass(frozen=True)
class Notice:
    merchant: str
    receipt: str
    order_id: str
    amount: int
    currency: str
    paid_at: int | None
    status: str
    evidence: str | None = None

    def __post_init__(self):
        for value in (self.merchant, self.receipt, self.order_id, self.currency, self.status):
            technical(value)
        if (type(self.amount) is not int or not 0 < self.amount < 10**12 or
                (self.paid_at is not None and (type(self.paid_at) is not int or self.paid_at < 1))):
            raise ValueError('Invalid amount or payment date')

    @property
    def key(self):
        return ('prodamus', self.merchant, self.receipt)


@dataclass(frozen=True)
class Purchase:
    channel: str
    product: str
    order_id: str
    owner: str
    amount: int
    currency: str
    name: str
    package: str
    version: str
    units: int

    @property
    def binding(self):
        return fingerprint(asdict(self))


@dataclass(frozen=True)
class Claim:
    key: tuple[str, str, str]
    state: str
    reason: str | None = None


def private_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
        raise RegistryUnavailable('Invalid TEST authority file')


def assert_root(root):
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RegistryUnavailable('Invalid TEST authority directory')


class ReceiptRegistry:
    def __init__(self, directory: Path, *, clock=time.time):
        assert_root(directory)
        self.root = directory
        self.path = directory / DATABASE
        self.clock = clock

    @classmethod
    def initialize(cls, directory, *, clock=time.time):
        registry = cls(directory, clock=clock)
        anchor = directory / ANCHOR
        if os.path.lexists(anchor):
            registry.authority()
            return registry
        if os.path.lexists(registry.path):
            raise RegistryUnavailable('TEST receipt anchor is missing')
        identifier = str(uuid4())
        fd = os.open(anchor, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as file:
            file.write(identifier)
            file.flush()
            os.fsync(file.fileno())
        fd = os.open(registry.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(registry.path)) as db, db:
            db.executescript(f'PRAGMA application_id={APPLICATION_ID};' + SCHEMA)
            db.execute('INSERT INTO identity VALUES (?)', (identifier,))
        registry.authority()
        directory_fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return registry

    def authority(self):
        try:
            assert_root(self.root)
            anchor = self.root / ANCHOR
            private_file(anchor)
            private_file(self.path)
            return technical(anchor.read_text())
        except (OSError, ValueError) as error:
            raise RegistryUnavailable('TEST receipt authority is unavailable') from error

    @staticmethod
    async def _verify(db, identity):
        if await one(db, 'PRAGMA application_id') != {'application_id': APPLICATION_ID}:
            raise RegistryUnavailable('Wrong TEST receipt authority')
        if await one(db, 'SELECT id FROM identity') != {'id': identity}:
            raise RegistryUnavailable('Wrong TEST receipt authority')

    async def check_available(self):
        identity = self.authority()
        async with connect(self.path, 5, readonly=True) as db:
            await self._verify(db, identity)

    async def _conflict(self, db, notice, channel, binding, reason):
        await db.execute("""INSERT OR IGNORE INTO receipt_conflicts VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                         (*notice.key, binding, channel, notice.order_id, notice.amount, notice.currency,
                          notice.paid_at, reason, int(self.clock())))
        return Claim(notice.key, 'conflict', reason)

    async def accept(self, notice, channel, purchase=None, *, reason=None):
        if (type(notice) is not Notice or channel not in ('max', 'web') or notice.status != 'success' or
                (purchase is not None and (purchase.channel, purchase.order_id) != (channel, notice.order_id)) or
                (reason is None and (purchase is None or notice.paid_at is None or notice.amount != purchase.amount or
                                     notice.currency != purchase.currency))):
            raise ValueError('Expected a verified receipt and authoritative binding or review reason')
        purchase_hash = purchase.binding if purchase else None
        binding = fingerprint(channel, purchase_hash, notice.order_id, notice.amount, notice.currency, notice.paid_at, notice.evidence)
        identity = self.authority()
        async with connect(self.path, 5) as db, transaction(db):
            await self._verify(db, identity)
            previous = await one(db, 'SELECT * FROM receipts WHERE provider=? AND merchant=? AND receipt=?', notice.key)
            if previous:
                if previous['binding'] != binding:
                    return await self._conflict(db, notice, channel, binding, 'receipt_reused')
                return Claim(notice.key, previous['state'], previous['reason'])
            other = await one(db, 'SELECT 1 FROM order_claims WHERE channel=? AND order_id=?',
                              (channel, notice.order_id))
            cancelled = await one(db, """SELECT 1 FROM receipt_conflicts WHERE channel=? AND order_id=?
                AND reason='provider_cancelled' LIMIT 1""", (channel, notice.order_id))
            reason = reason or ('another_receipt' if other else 'success_after_cancellation' if cancelled else None)
            await db.execute("""INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'verified',?,NULL)""",
                (notice.merchant, notice.key[0], notice.receipt, channel, purchase.product if purchase else 'unknown',
                 notice.order_id, purchase.owner if purchase else None, purchase_hash, notice.amount,
                 notice.currency, notice.paid_at, int(self.clock()), binding, reason))
            state = 'reconciliation_required' if reason else 'claimed'
            await db.execute('UPDATE receipts SET state=? WHERE provider=? AND merchant=? AND receipt=?',
                             (state, *notice.key))
            # A signed success under review also fences the order until independently reconciled.
            if not other:
                await db.execute('INSERT INTO order_claims VALUES (?,?,?,?,?)', (channel, notice.order_id, *notice.key))
            return Claim(notice.key, state, reason)

    async def observe_termination(self, notice, channel):
        identity = self.authority()
        async with connect(self.path, 5) as db, transaction(db):
            await self._verify(db, identity)
            existing = await one(db, 'SELECT 1 FROM order_claims WHERE channel=? AND order_id=?',
                                 (channel, notice.order_id))
            reason = 'contradictory_status' if existing else 'provider_cancelled'
            return await self._conflict(db, notice, channel, fingerprint(asdict(notice)), reason)

    async def set_state(self, key, channel, current, target, *, reason=None):
        if ((current, target) not in {('claimed', 'settlement_pending'), ('settlement_pending', 'settled'),
                                      ('settlement_pending', 'reconciliation_required')}):
            raise ValueError('Invalid receipt transition')
        identity = self.authority()
        async with connect(self.path, 5) as db, transaction(db):
            await self._verify(db, identity)
            await db.execute("""UPDATE receipts SET state=?,reason=?,settled_at=?
                WHERE provider=? AND merchant=? AND receipt=? AND channel=? AND state=?""",
                (target, reason, int(self.clock()) if target == 'settled' else None, *key, channel, current))
            return await one(db, 'SELECT * FROM receipts WHERE provider=? AND merchant=? AND receipt=? AND channel=?',
                             (*key, channel))

    async def read_order(self, channel, order_id):
        identity = self.authority()
        async with connect(self.path, 5, readonly=True) as db:
            await self._verify(db, identity)
            return await rows(db, """SELECT * FROM receipts WHERE channel=? AND order_id=?
                ORDER BY received_at,receipt""", (channel, order_id))

    async def has_conflict(self, channel, order_id):
        identity = self.authority()
        async with connect(self.path, 5, readonly=True) as db:
            await self._verify(db, identity)
            return bool(await one(db, 'SELECT 1 FROM receipt_conflicts WHERE channel=? AND order_id=? AND reason!=? LIMIT 1',
                                  (channel, order_id, 'provider_cancelled')))

    async def pending(self, channel):
        identity = self.authority()
        async with connect(self.path, 5, readonly=True) as db:
            await self._verify(db, identity)
            return await rows(db, """SELECT * FROM receipts WHERE channel=?
                AND state IN ('claimed','settlement_pending') ORDER BY received_at,receipt LIMIT 128""", (channel,))
