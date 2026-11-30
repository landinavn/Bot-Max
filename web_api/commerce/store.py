"""Durable TEST workflow facts, independent of the entitlement accounting journal."""
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, timezone
import time
import sqlite3

from accounts.errors import AccountStoreBusy
from accounts.storage import connect, transaction
from web_api.account_data.repository import SNAPSHOT_VERSION, one
from web_api.security import APIError

SCHEMA_VERSION = 'TEST-web-commerce-3'
EDITOR_VERSION = 'TEST-web-commerce-2'
PREVIOUS_VERSION = 'TEST-web-commerce-1'
SCHEMA = """
CREATE TABLE web_commerce_format(version TEXT PRIMARY KEY) STRICT;
CREATE TABLE web_checkouts(
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL REFERENCES accounts(id),
    command TEXT NOT NULL, package TEXT NOT NULL, version TEXT NOT NULL,
    credits INTEGER NOT NULL CHECK(credits IN (1,3,5,15)),
    amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks > 0), currency TEXT NOT NULL CHECK(currency='RUB'),
    created INTEGER NOT NULL, expires INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','confirmed','paid','declined','cancelled','expired')),
    receipt TEXT UNIQUE, verified INTEGER,
    UNIQUE(owner,command)
) STRICT;
CREATE INDEX web_checkout_recovery ON web_checkouts(state,created);
CREATE TABLE web_trial_claims(
    owner TEXT PRIMARY KEY REFERENCES accounts(id), verified INTEGER NOT NULL
) STRICT;
CREATE TABLE web_postcards(
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL REFERENCES accounts(id),
    command TEXT NOT NULL,
    theme TEXT NOT NULL, photo TEXT NOT NULL, wish TEXT NOT NULL,
    material_id TEXT NOT NULL UNIQUE, work_id TEXT NOT NULL UNIQUE, asset_id TEXT NOT NULL UNIQUE,
    created INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('draft','running','blocked','unknown','ready')),
    reservation_id TEXT UNIQUE,
    corrected TEXT, result_hash TEXT, result_size INTEGER, ready_at INTEGER,
    UNIQUE(owner,command)
) STRICT;
CREATE INDEX web_postcard_owner ON web_postcards(owner,created DESC,id DESC);
"""
EDITOR_SCHEMA = """
ALTER TABLE web_postcards ADD COLUMN editor INTEGER NOT NULL DEFAULT 0 CHECK(editor IN (0,1));
ALTER TABLE web_postcards ADD COLUMN expires INTEGER;
ALTER TABLE web_postcards ADD COLUMN subject TEXT CHECK(subject='own_adult');
ALTER TABLE web_postcards ADD COLUMN photo_sha256 TEXT;
ALTER TABLE web_postcards ADD COLUMN photo_size INTEGER;
ALTER TABLE web_postcards ADD COLUMN cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1));
CREATE TABLE web_postcard_jobs(
    draft_id TEXT PRIMARY KEY REFERENCES web_postcards(id),
    owner TEXT NOT NULL REFERENCES accounts(id),
    binding TEXT NOT NULL,
    queued INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','done','cancelled')),
    error TEXT
) STRICT;
CREATE INDEX web_postcard_jobs_pending ON web_postcard_jobs(state,queued);
"""

SCHEMA_ACTIONS = tuple(part.strip() for part in SCHEMA.split(';') if part.strip())
PROVIDER_SCHEMA = (
    'ALTER TABLE web_postcards ADD COLUMN private_provider INTEGER NOT NULL DEFAULT 0 CHECK(private_provider IN (0,1))',
    'ALTER TABLE web_postcard_jobs ADD COLUMN failures INTEGER NOT NULL DEFAULT 0',
    'ALTER TABLE web_postcard_jobs ADD COLUMN retry_after INTEGER NOT NULL DEFAULT 0',
    """CREATE TABLE web_postcard_materials(
        slot TEXT PRIMARY KEY, draft_id TEXT NOT NULL REFERENCES web_postcards(id), created INTEGER NOT NULL
    ) STRICT""",
    """INSERT INTO web_postcard_materials
        SELECT material_id,id,created FROM web_postcards WHERE editor=1 AND subject IS NOT NULL""",
)


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='seconds')


class Store:
    def __init__(self, path, *, clock=time.time):
        self.path = path
        self.clock = clock

    def now(self):
        return int(self.clock())

    @asynccontextmanager
    async def write(self):
        async with connect(self.path, 3) as db, transaction(db):
            yield db

    @contextmanager
    def write_in_privacy_executor(self):
        """Short local compare-and-set, serialized with synthetic consent decisions."""
        with closing(sqlite3.connect(self.path.as_uri()+'?mode=rw', uri=True, timeout=0)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            yield db

    async def after_privacy(self, backend, operation):
        # Do not wait on a contended business database inside the Privacy
        # executor. Each retry repeats the consent/lifecycle checks from scratch.
        for delay in (0.015, 0.03, 0.06, 0.12, None):
            try:
                return await backend.run(operation)
            except sqlite3.OperationalError as error:
                if (getattr(error, 'sqlite_errorcode', 0) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise APIError(503, 'store_unavailable') from None
                if delay is None:
                    raise AccountStoreBusy('TEST commerce write is busy') from None
                await asyncio.sleep(delay)
            except sqlite3.DatabaseError:
                raise APIError(503, 'store_unavailable') from None

    async def install(self):
        async with self.write() as db:
            if await one(db, 'SELECT version FROM account_data_test_format') != {'version': SNAPSHOT_VERSION}:
                raise ValueError('The commerce adapter requires a detached Account Data TEST store.')
            found = await one(db, "SELECT name FROM sqlite_schema WHERE name='web_commerce_format'")
            if not found:
                for ddl in SCHEMA_ACTIONS:
                    await db.execute(ddl)
                await db.execute('INSERT INTO web_commerce_format VALUES (?)', (PREVIOUS_VERSION,))
            marker = await one(db, 'SELECT version FROM web_commerce_format')
            if marker == {'version': PREVIOUS_VERSION}:
                for ddl in EDITOR_SCHEMA.split(';'):
                    if ddl.strip():
                        await db.execute(ddl)
                await db.execute('UPDATE web_commerce_format SET version=?', (EDITOR_VERSION,))
                marker = {'version': EDITOR_VERSION}
            if marker == {'version': EDITOR_VERSION}:
                for ddl in PROVIDER_SCHEMA:
                    await db.execute(ddl)
                await db.execute('UPDATE web_commerce_format SET version=?', (SCHEMA_VERSION,))
            elif marker != {'version': SCHEMA_VERSION}:
                raise ValueError('Unexpected TEST commerce schema.')

    async def read(self, table, owner, identifier):
        async with connect(self.path, 3, readonly=True) as db:
            return await owned(db, table, owner, identifier)


async def owned(db, table, owner, identifier):
    table = {'checkout': 'web_checkouts', 'postcard': 'web_postcards'}[table]
    row = await one(db, f'SELECT * FROM {table} WHERE owner=? AND id=?', (owner, identifier))
    if row is None:
        raise APIError(404, 'not_found')
    return row


async def index_order(db, owner, identifier, source, title, created):
    await db.execute('''INSERT INTO account_data_orders
        (public_id,account_id,ordinal,source,source_ref,product,title,created_at)
        VALUES (?,?,?,?,?,'postcards',?,?)''', (identifier, owner, created, source, identifier, title, timestamp(created)))
