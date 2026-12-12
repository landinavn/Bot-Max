"""Owner-scoped commercial order and work index."""

from accounts.storage import connect, transaction
from entitlements.repository import one

WORKING_FORMAT = 'account-data-working-v1'
WORKSPACE_SCHEMA = """CREATE TABLE account_data_orders(
  public_id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
  ordinal INTEGER NOT NULL, source TEXT NOT NULL, source_ref TEXT NOT NULL, product TEXT NOT NULL,
  title TEXT NOT NULL, created_at TEXT, UNIQUE(source,source_ref), UNIQUE(account_id,public_id));
CREATE INDEX data_orders_page ON account_data_orders(account_id,ordinal DESC,public_id DESC);
CREATE TABLE account_data_works(
  public_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, order_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
  product TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL, kind TEXT NOT NULL, created_at TEXT,
  asset_id TEXT UNIQUE, FOREIGN KEY(account_id,order_id) REFERENCES account_data_orders(account_id,public_id));
CREATE INDEX data_works_page ON account_data_works(account_id,ordinal DESC,public_id DESC);
CREATE INDEX data_works_filtered_page ON account_data_works(account_id,product,ordinal DESC,public_id DESC);"""


async def install_working_index(path):
    async with connect(path, 5) as db, transaction(db):
        known = await one(db, """SELECT name FROM sqlite_schema
            WHERE name IN ('account_data_test_format','account_data_working_format','account_data_orders')
            ORDER BY name='account_data_test_format' DESC LIMIT 1""")
        if known and known['name'] == 'account_data_test_format':
            raise ValueError('TEST account data cannot be used in the working cabinet')
        marker = await one(db, "SELECT 1 FROM sqlite_schema WHERE name='account_data_working_format'")
        if marker is not None:
            if await one(db, 'SELECT version FROM account_data_working_format') != {'version': WORKING_FORMAT}:
                raise ValueError('Unsupported account workspace format')
            return
        if known:
            raise ValueError('Existing data has no verified working format')
        await db.execute('CREATE TABLE account_data_working_format(version TEXT PRIMARY KEY) STRICT')
        await db.execute('INSERT INTO account_data_working_format VALUES(?)', (WORKING_FORMAT,))
        for statement in WORKSPACE_SCHEMA.split(';'):
            if statement.strip():
                await db.execute(statement)
