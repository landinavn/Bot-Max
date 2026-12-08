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

BASE_VERSION = 'TEST-web-commerce-core-1'
SCHEMA_VERSION = 'web-commerce-core-4'
CARD_DESIGN_VERSION = 'web-commerce-core-3'
IMAGE_PRODUCT_VERSION = 'TEST-web-commerce-core-2'
EDITOR_VERSION = 'TEST-web-commerce-2'
PREVIOUS_VERSION = 'TEST-web-commerce-1'
SCHEMA = """
CREATE TABLE web_commerce_format(version TEXT PRIMARY KEY) STRICT;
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
    def __init__(self, path, *, clock=time.time, working=False):
        self.path = path
        self.clock = clock
        self.working = working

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
        from media_lifecycle_web import DELIVERY_SCHEMA

        async with self.write() as db:
            if self.working:
                from web_api.account_data.workspace import WORKING_FORMAT

                marker = await one(db, 'SELECT version FROM account_data_working_format')
                expected = WORKING_FORMAT
            else:
                marker = await one(db, 'SELECT version FROM account_data_test_format')
                expected = SNAPSHOT_VERSION
            if marker != {'version': expected}:
                raise ValueError('The commerce adapter requires its own account workspace')
            if await one(db, "SELECT 1 FROM sqlite_schema WHERE name='web_checkouts'"):
                raise ValueError('RC1 checkout data requires offline reconciliation')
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
                await db.execute('UPDATE web_commerce_format SET version=?', (BASE_VERSION,))
                marker = {'version': BASE_VERSION}
            if marker == {'version': BASE_VERSION}:
                await db.execute("ALTER TABLE web_postcards ADD COLUMN product TEXT NOT NULL DEFAULT 'postcard' CHECK(product IN ('postcard','vision_board'))")
                await db.execute('UPDATE web_commerce_format SET version=?', (IMAGE_PRODUCT_VERSION,))
                marker = {'version': IMAGE_PRODUCT_VERSION}
            if marker == {'version': IMAGE_PRODUCT_VERSION}:
                await db.execute('ALTER TABLE web_postcards ADD COLUMN card_design TEXT')
                await db.execute('UPDATE web_commerce_format SET version=?', (CARD_DESIGN_VERSION,))
                marker = {'version': CARD_DESIGN_VERSION}
            if marker == {'version': CARD_DESIGN_VERSION}:
                await db.execute('ALTER TABLE web_postcards ADD COLUMN blank_caption INTEGER NOT NULL DEFAULT 0 CHECK(blank_caption IN (0,1))')
                await db.execute('ALTER TABLE web_postcard_materials ADD COLUMN position INTEGER CHECK(position BETWEEN 1 AND 6)')
                await db.execute("ALTER TABLE web_postcard_materials ADD COLUMN kind TEXT NOT NULL DEFAULT 'own_adult' "
                                 "CHECK(kind IN ('own_adult','third_party','child','group_adults','group_children'))")
                await db.execute('ALTER TABLE web_postcard_materials ADD COLUMN checksum TEXT')
                await db.execute('ALTER TABLE web_postcard_materials ADD COLUMN size INTEGER')
                await db.execute('CREATE UNIQUE INDEX web_card_material_position ON web_postcard_materials(draft_id,position)')
                await db.execute('''UPDATE web_postcard_materials AS m SET position=1,
                    checksum=(SELECT photo_sha256 FROM web_postcards p WHERE p.id=m.draft_id),
                    size=(SELECT photo_size FROM web_postcards p WHERE p.id=m.draft_id)
                    WHERE EXISTS(SELECT 1 FROM web_postcards p WHERE p.id=m.draft_id
                        AND p.card_design IS NOT NULL AND p.material_id=m.slot)''')
                await db.execute('UPDATE web_commerce_format SET version=?', (SCHEMA_VERSION,))
            elif marker != {'version': SCHEMA_VERSION}:
                raise ValueError('Unexpected TEST commerce schema.')
            delivery = await one(db, "SELECT sql FROM sqlite_schema WHERE name='web_media_delivery'")
            if delivery and "'multstudio'" not in delivery['sql']:
                await db.execute('ALTER TABLE web_media_delivery RENAME TO web_media_delivery_old')
                await db.execute(DELIVERY_SCHEMA)
                await db.execute('INSERT INTO web_media_delivery SELECT * FROM web_media_delivery_old')
                await db.execute('DROP TABLE web_media_delivery_old')
            else:
                await db.execute(DELIVERY_SCHEMA)


    async def admit_media_retention(self, db, identifier, owner, now, product):
        from media_retention_policy import minimal_media_applies

        if minimal_media_applies(now):
            await db.execute('INSERT INTO web_media_delivery(order_id,owner,product) VALUES(?,?,?)', (identifier, owner, product))

    async def read(self, table, owner, identifier):
        async with connect(self.path, 3, readonly=True) as db:
            return await owned(db, table, owner, identifier)


async def owned(db, table, owner, identifier):
    from .card_materials import load

    table = {'postcard': 'web_postcards'}[table]
    row = await one(db, f'SELECT * FROM {table} WHERE owner=? AND id=?', (owner, identifier))
    if row is None:
        raise APIError(404, 'not_found')
    return await load(db, row)


async def index_order(db, owner, identifier, source, title, created, *, product='postcards'):
    await db.execute('''INSERT INTO account_data_orders
        (public_id,account_id,ordinal,source,source_ref,product,title,created_at)
        VALUES (?,?,?,?,?,?,?,?)''', (identifier, owner, created, source, identifier, product, title, timestamp(created)))
