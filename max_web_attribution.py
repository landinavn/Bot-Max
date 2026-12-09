"""Website starts and their confirmed MAX sales, with no browser identifiers."""

import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

import aiosqlite

_catalog = json.loads((Path(__file__).parent / 'web/content/max-attribution.json').read_text(encoding='utf-8'))
LABELS = _catalog['sources']
DESTINATIONS = frozenset(_catalog['destinations'])
# Keep new paid traffic in the historical Yandex advertising cohort as well.
FIRST_SOURCES = {source: 'yandex_ads' if source == 'yandex_paid' else f'site_{source}' for source in LABELS}
PAYLOAD = re.compile(r'site_([a-z_]{1,20})--([a-z-]{1,24})(?:--([0-9]{1,32}))?', re.ASCII)
WINDOW_DAYS = 30
RETENTION_DAYS = 210
MOSCOW = ZoneInfo('Europe/Moscow')
# Native MAX ledgers from the production webhook. Ded Moroz has two variants in one ledger.
PAID_LEDGERS = {
    'payment_orders': "status='paid'",
    'photo_orders': "status='paid'",
    'audio_orders': "status='paid'",
    'musical_orders': "status='paid'",
    'cartoon_orders': "status IN ('paid','manual','completed')",
    'animation_orders': "status='paid' AND is_admin=0 AND promo_bonus=0",
    'ded_moroz_payments': "status='paid'",
}
STATS_APP_ID = 0x57415354
NOW_MS = "(CAST(strftime('%s','now') AS INTEGER)*1000 + CAST(substr(strftime('%f','now'),4,3) AS INTEGER))"


@dataclass(frozen=True)
class SiteStart:
    source: str
    destination: str
    yclid: str | None


def parse(payload):
    match = PAYLOAD.fullmatch(payload) if isinstance(payload, str) and len(payload) <= 80 else None
    if match is None:
        return None
    source, destination, yclid = match.groups()
    if source not in LABELS or destination not in DESTINATIONS or (yclid and source != 'yandex_paid'):
        return None
    return SiteStart(source, destination, yclid)


async def install(db):
    source_values = ','.join(f"'{source}'" for source in LABELS)
    await db.execute(f"""CREATE TABLE IF NOT EXISTS web_max_starts (
        user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        started_ms INTEGER NOT NULL,
        source TEXT NOT NULL CHECK (source IN ({source_values})),
        first_start INTEGER NOT NULL CHECK (first_start IN (0,1)),
        PRIMARY KEY (user_id, started_ms)
    ) WITHOUT ROWID""")
    await db.execute('CREATE INDEX IF NOT EXISTS web_max_starts_by_time ON web_max_starts(started_ms)')
    await db.execute(f"""CREATE TABLE IF NOT EXISTS web_max_invoice_sources (
        ledger TEXT NOT NULL, order_id TEXT NOT NULL, user_id INTEGER NOT NULL,
        source TEXT NOT NULL CHECK (source IN ({source_values})),
        PRIMARY KEY (ledger,order_id)
    ) WITHOUT ROWID""")
    for ledger in PAID_LEDGERS:
        # The invoice insert and the snapshot share the writer transaction. The exact
        # timestamp also excludes a launch with a future timestamp already in SQLite.
        await db.execute(f"""CREATE TRIGGER IF NOT EXISTS web_max_source_{ledger}
            AFTER INSERT ON {ledger} WHEN NEW.status='pending' AND NEW.amount_kopecks>0 BEGIN
            INSERT INTO web_max_invoice_sources (ledger,order_id,user_id,source)
            SELECT '{ledger}',NEW.order_id,NEW.user_id,s.source FROM web_max_starts s
            WHERE s.user_id=NEW.user_id AND s.started_ms BETWEEN {NOW_MS} - {WINDOW_DAYS * 86400000} AND {NOW_MS}
            ORDER BY s.started_ms DESC LIMIT 1
            ON CONFLICT(ledger,order_id) DO NOTHING;
        END""")


async def disable(db):
    """Revert the analytics writes while keeping existing event and invoice evidence."""
    for ledger in PAID_LEDGERS:
        await db.execute(f'DROP TRIGGER IF EXISTS web_max_source_{ledger}')


async def schema_ready(db):
    async with db.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'web_max_%'") as cursor:
        names = {row[0] for row in await cursor.fetchall()}
    return {'web_max_starts', 'web_max_starts_by_time', 'web_max_invoice_sources',
            *(f'web_max_source_{ledger}' for ledger in PAID_LEDGERS)} <= names


async def record(db, user_id, moment, site, first):
    started_ms = int(moment.timestamp() * 1000)
    cutoff = int((datetime.now(MOSCOW) - timedelta(days=RETENTION_DAYS)).timestamp() * 1000)
    await db.execute('DELETE FROM web_max_starts WHERE started_ms < ?', (cutoff,))
    if started_ms >= cutoff:
        await db.execute('INSERT OR IGNORE INTO web_max_starts VALUES (?,?,?,?)',
                         (user_id, started_ms, site.source, int(first)))


def _buckets():
    return {key: dict(new_users=0, returning_users=0, repeat_starts=0, buyers=0, purchases=0, revenue=0)
            for key in (*LABELS, 'total')}


def _site_counts(start, end):
    path = os.getenv('WISH_PUBLIC_STATS_DATABASE')
    if not path:
        return None
    stats_db = Path(path)
    if not stats_db.is_absolute() or stats_db.resolve() != stats_db:
        return None
    try:
        with closing(sqlite3.connect(stats_db.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            if db.execute('PRAGMA application_id').fetchone()[0] != STATS_APP_ID:
                return None
            rows = db.execute("""SELECT source,event,SUM(count) FROM public_counts
                WHERE day BETWEEN ? AND ? GROUP BY source,event""", (start.isoformat(), end.isoformat())).fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return None
    values = {source: dict(opens=0, max_clicks=0) for source in (*LABELS, 'total')}
    for source, event, count in rows:
        category = source if source in LABELS else 'other'
        key = 'opens' if event == 'open' else 'max_clicks'
        values[category][key] += count
        values['total'][key] += count
    return values


def _seconds(day):
    return int(datetime.combine(day, time.min, tzinfo=MOSCOW).timestamp())


async def _max_counts(db, low, high, admin_id):
    result = _buckets()
    async with db.execute("SELECT 1 FROM sqlite_schema WHERE name='web_max_starts'") as cursor:
        if await cursor.fetchone() is None:
            return result
    async with db.execute("""SELECT source,
        SUM(first_start), COUNT(DISTINCT CASE WHEN first_start=0 THEN user_id END),
        SUM(1-first_start)
        FROM (
            SELECT source, user_id, first_start FROM web_max_starts
            WHERE started_ms>=? AND started_ms<? AND user_id IS NOT ?
        ) GROUP BY source UNION ALL
        SELECT 'total', SUM(first_start), COUNT(DISTINCT CASE WHEN first_start=0 THEN user_id END),
        SUM(1-first_start) FROM web_max_starts WHERE started_ms>=? AND started_ms<? AND user_id IS NOT ?
        """, (low * 1000, high * 1000, admin_id) * 2) as cursor:
        for key, new, returning, repeats in await cursor.fetchall():
            result[key].update(new_users=new or 0, returning_users=returning, repeat_starts=repeats or 0)
    async with db.execute("SELECT 1 FROM sqlite_schema WHERE name='web_max_invoice_sources'") as cursor:
        if await cursor.fetchone() is None:
            return result
    # First locate receipts worth inspecting through the small attribution table.
    # Then look up each receipt in all ledgers, including matches outside the period.
    candidates = ' UNION '.join(f"""SELECT provider_payment_id AS receipt FROM web_max_invoice_sources s
        JOIN {ledger} p ON p.order_id=s.order_id AND p.user_id=s.user_id
        WHERE s.ledger='{ledger}' AND {predicate} AND provider_payment_id!=''
          AND amount_kopecks>0 AND p.user_id IS NOT ? AND unixepoch(paid_at)>=? AND unixepoch(paid_at)<?"""
        for ledger, predicate in PAID_LEDGERS.items())
    settlements = ' UNION ALL '.join(f"""SELECT c.receipt,p.user_id,p.amount_kopecks,unixepoch(p.paid_at) AS paid_sec,s.source
        FROM candidates c JOIN {ledger} p ON p.provider_payment_id=c.receipt
        LEFT JOIN web_max_invoice_sources s ON s.ledger='{ledger}' AND s.order_id=p.order_id AND s.user_id=p.user_id
        WHERE {predicate}""" for ledger, predicate in PAID_LEDGERS.items())
    bindings = (admin_id, low, high) * len(PAID_LEDGERS) + (low, high)
    async with db.execute(f"""WITH candidates AS ({candidates}), paid AS ({settlements}), attributed AS (
        SELECT MIN(user_id) AS user_id, MIN(amount_kopecks) AS amount_kopecks, MIN(source) AS source
        FROM paid GROUP BY receipt
        HAVING MIN(user_id)=MAX(user_id) AND MIN(amount_kopecks)=MAX(amount_kopecks) AND MIN(amount_kopecks)>0
           AND COUNT(DISTINCT source)=1 AND COUNT(paid_sec)=COUNT(*) AND MIN(paid_sec)>=? AND MIN(paid_sec)<?
    ) SELECT source, COUNT(DISTINCT user_id), COUNT(*), SUM(amount_kopecks)
      FROM attributed GROUP BY source
    UNION ALL SELECT 'total', COUNT(DISTINCT user_id), COUNT(*), SUM(amount_kopecks)
      FROM attributed""", bindings) as cursor:
        for key, buyers, purchases, revenue in await cursor.fetchall():
            result[key].update(buyers=buyers, purchases=purchases, revenue=revenue or 0)
    return result


async def report(path, admin_id, *, today=None):
    end = today or datetime.now(MOSCOW).date()
    start = end - timedelta(days=WINDOW_DAYS - 1)
    web = await asyncio.to_thread(_site_counts, start, end)
    origin = Path(path).resolve().as_uri() + '?mode=ro'
    async with aiosqlite.connect(origin, uri=True, timeout=3) as db:
        await db.execute('BEGIN')
        counts = await _max_counts(db, _seconds(start), _seconds(end + timedelta(days=1)), admin_id)
    return {'start': start, 'end': end, 'site': web, 'max': counts}


def report_text(snapshot):
    def row(source):
        max_counts = snapshot['max'][source]
        web = snapshot['site'][source] if snapshot['site'] is not None else None
        site = f"Открытия сайта {web['opens']} · переходы в MAX {web['max_clicks']}" if web else 'Данные счётчика сайта недоступны'
        revenue = max_counts['revenue']
        return (f"{site}\nНовые в MAX {max_counts['new_users']} · вернувшиеся {max_counts['returning_users']} "
                f"({max_counts['repeat_starts']} повторных запусков)\n"
                f"Покупатели {max_counts['buyers']} · покупки {max_counts['purchases']} "
                f"· выручка {revenue // 100},{revenue % 100:02d} ₽")

    return (f"🌐 САЙТ → MAX · {snapshot['start']:%d.%m}–{snapshot['end']:%d.%m.%Y} (МСК)\n"
            f"{row('total')}\n\n"
            + '\n\n'.join(f'{label}\n{row(key)}' for key, label in LABELS.items())
            + '\n\nИсточник фиксируется при записи нового счёта и учитывает запуски с сайта за предшествующие 30 дней. '
              'Выручка показана по подтверждённым оплатам до возвратов. Открытия и переходы — события.')


async def _maintenance(path, action):
    async with aiosqlite.connect(path.as_uri() + ('?mode=ro' if action == 'check' else '?mode=rw'),
                                 uri=True, timeout=5) as db:
        if action == 'check':
            return await schema_ready(db)
        await db.execute('BEGIN IMMEDIATE')
        await (install(db) if action == 'enable' else disable(db))
        await db.commit()
        return True


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('check', 'enable', 'disable'))
    parser.add_argument('database', type=Path)
    args = parser.parse_args()
    if not args.database.is_absolute() or args.database.resolve() != args.database or not args.database.is_file():
        parser.exit(2, 'Use an existing canonical absolute MAX database path.\n')
    if not asyncio.run(_maintenance(args.database, args.action)):
        parser.exit(1, 'MAX website attribution schema is incomplete.\n')
    print(f'MAX website attribution {args.action}: OK')
