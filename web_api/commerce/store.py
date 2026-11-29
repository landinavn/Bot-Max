"""Durable TEST workflow facts, independent of the entitlement accounting journal."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import time

from accounts.storage import connect, transaction
from web_api.account_data.repository import SNAPSHOT_VERSION, one
from web_api.security import APIError

SCHEMA_VERSION = 'TEST-web-commerce-1'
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
SCHEMA_ACTIONS = tuple(part.strip() for part in SCHEMA.split(';') if part.strip())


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

    async def install(self):
        async with self.write() as db:
            if await one(db, 'SELECT version FROM account_data_test_format') != {'version': SNAPSHOT_VERSION}:
                raise ValueError('The commerce adapter requires a detached Account Data TEST store.')
            found = await one(db, "SELECT name FROM sqlite_schema WHERE name='web_commerce_format'")
            if found:
                if await one(db, 'SELECT version FROM web_commerce_format') != {'version': SCHEMA_VERSION}:
                    raise ValueError('Unexpected TEST commerce schema.')
                return
            for ddl in SCHEMA_ACTIONS:
                await db.execute(ddl)
            await db.execute('INSERT INTO web_commerce_format VALUES (?)', (SCHEMA_VERSION,))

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
