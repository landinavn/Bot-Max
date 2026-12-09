"""Rehearse the attribution schema, reads and writes on a fresh synthetic SQLite file."""

import asyncio
from datetime import datetime
import json
from pathlib import Path
import statistics
import tempfile
import time

import aiosqlite

import database
from max_web_attribution import MOSCOW, disable, install, report, schema_ready


INVOICE = 'INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name) VALUES (?,?,1,9900,\'synthetic\')'
LEGACY_PAID = 80000
STARTS = 120000
ATTRIBUTED_PAID = 24000
OWNERS = 10000


def measurements(values):
    return {'p50_ms': round(statistics.median(values) * 1000, 2),
            'p95_ms': round(statistics.quantiles(values, n=20)[18] * 1000, 2)}


async def writes(path, prefix):
    latencies = []
    async with aiosqlite.connect(path, timeout=5) as db:
        for index in range(120):
            start = time.perf_counter()
            await db.execute(INVOICE, (prefix + str(index), index + 1))
            await db.commit()
            latencies.append(time.perf_counter() - start)
    return measurements(latencies)


async def rehearse(path):
    database.DATABASE_PATH = path
    await database.init_db()
    stamp = int(datetime.now(MOSCOW).timestamp() * 1000)
    async with aiosqlite.connect(path) as db:
        await disable(db)
        await db.execute('DROP TABLE web_max_invoice_sources')
        await db.execute('DROP TABLE web_max_starts')
        await db.execute("""WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<?)
            INSERT INTO users(user_id,first_start_source) SELECT n,'legacy' FROM seq""", (OWNERS,))
        await db.execute("""WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<?)
            INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name,status,provider_payment_id,paid_at)
            SELECT 'legacy-'||n,1+(n%?),1,9900,'synthetic','paid','legacy-receipt-'||n,CURRENT_TIMESTAMP FROM seq""",
                         (LEGACY_PAID, OWNERS))
        await db.commit()
    before = await writes(path, 'before-')
    async with aiosqlite.connect(path) as db:
        started = time.perf_counter()
        await db.execute('BEGIN IMMEDIATE')
        await install(db)
        await db.commit()
        migration = round((time.perf_counter() - started) * 1000, 2)
        assert await schema_ready(db)
        await db.execute("""WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<?)
            INSERT INTO web_max_starts(user_id,started_ms,source,first_start)
            SELECT 1+(n%?),?-n*100,'direct',0 FROM seq""", (STARTS, OWNERS, stamp))
        await db.execute("""WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<?)
            INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name)
            SELECT 'source-'||n,1+(n%?),1,9900,'synthetic' FROM seq""", (ATTRIBUTED_PAID, OWNERS))
        await db.execute("""UPDATE payment_orders SET status='paid',provider_payment_id='receipt-'||order_id,
            paid_at=CURRENT_TIMESTAMP WHERE order_id LIKE 'source-%'""")
        await db.commit()
    after = await writes(path, 'after-')

    async def reports():
        timings = []
        for _ in range(12):
            started = time.perf_counter()
            rows = (await report(path, -1))['max']['total']
            timings.append(time.perf_counter() - started)
            assert rows['purchases'] == ATTRIBUTED_PAID and rows['revenue'] == ATTRIBUTED_PAID * 9900
        return measurements(timings)

    concurrent, admin = await asyncio.gather(writes(path, 'concurrent-'), reports())
    async with aiosqlite.connect(path) as db:
        await disable(db)
        await db.commit()
        assert not await schema_ready(db)
        assert await (await db.execute("SELECT COUNT(*) FROM payment_orders WHERE status='paid'")).fetchone() == (
            LEGACY_PAID + ATTRIBUTED_PAID,)
        assert await (await db.execute("PRAGMA quick_check")).fetchone() == ('ok',)
    return {'legacy_paid': LEGACY_PAID, 'starts': STARTS, 'attributed_paid': ATTRIBUTED_PAID,
            'migration_ms': migration, 'write_before': before, 'write_after': after,
            'write_with_report': concurrent, 'report': admin, 'sqlite_bytes': path.stat().st_size}


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='botmax-attribution-synthetic-') as folder:
        result = asyncio.run(rehearse(Path(folder) / 'synthetic.sqlite3'))
    print(json.dumps(result, indent=2))
