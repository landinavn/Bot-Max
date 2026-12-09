"""Website starts and their confirmed MAX sales, with no browser identifiers."""

import asyncio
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
    from web_api.public_stats import PublicStats

    path = os.getenv('WISH_PUBLIC_STATS_DATABASE')
    if not path:
        return None
    try:
        snapshot = PublicStats(path).report(start, end, 'day')
    except (ValueError, sqlite3.Error):
        return None
    values = {source: dict(opens=0, max_clicks=0) for source in LABELS}
    for row in snapshot['sources']:
        category = row['key'] if row['key'] in LABELS else 'other'
        values[category]['opens'] += row['opens']
        values[category]['max_clicks'] += row['max_clicks']
    return {**values, 'total': snapshot['total']}


def _seconds(day):
    return int(datetime.combine(day, time.min, tzinfo=MOSCOW).timestamp())


async def _max_counts(db, low, high, admin_id):
    from payment_identity_store import MAX_TABLES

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
    orders = ' UNION ALL '.join(f"""SELECT '{table}' AS ledger, order_id, user_id, amount_kopecks,
        provider_payment_id AS receipt, CAST(strftime('%s',created_at) AS INTEGER) AS created_sec
        FROM {table}
        WHERE status IN ({"'paid','manual','completed'" if table == 'cartoon_orders' else "'paid'"})
          AND provider_payment_id IS NOT NULL AND provider_payment_id!=''
          AND amount_kopecks>0 AND user_id IS NOT ?
          AND CAST(strftime('%s',paid_at) AS INTEGER)>=? AND CAST(strftime('%s',paid_at) AS INTEGER)<?
          {"AND is_admin=0" if table == 'animation_orders' else ''}""" for table in MAX_TABLES)
    bindings = (admin_id, low, high) * len(MAX_TABLES) + (WINDOW_DAYS * 86400,)
    async with db.execute(f"""WITH paid AS ({orders}), distinct_receipts AS (
        SELECT *, ROW_NUMBER() OVER (PARTITION BY receipt ORDER BY ledger,order_id) AS copy FROM paid
    ), attributed AS (
        SELECT user_id, amount_kopecks,
            (SELECT s.source FROM web_max_starts s WHERE s.user_id=p.user_id
             AND s.started_ms BETWEEN (p.created_sec - ?) * 1000 AND p.created_sec * 1000 + 999
             ORDER BY s.started_ms DESC LIMIT 1) AS source
        FROM distinct_receipts p WHERE copy=1
    )
    SELECT source, COUNT(DISTINCT user_id), COUNT(*), SUM(amount_kopecks)
      FROM attributed WHERE source IS NOT NULL GROUP BY source
    UNION ALL SELECT 'total', COUNT(DISTINCT user_id), COUNT(*), SUM(amount_kopecks)
      FROM attributed WHERE source IS NOT NULL""", bindings) as cursor:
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
            + '\n\nПокупки отнесены к последнему запуску с сайта за 30 дней до создания счёта. '
              'Выручка показана по подтверждённым оплатам до возвратов. Открытия и переходы — события.')
