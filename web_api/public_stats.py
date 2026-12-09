"""Bounded, first-party counters for the public storefront."""

import asyncio
from collections import Counter, defaultdict
from contextlib import asynccontextmanager, closing, suppress
from datetime import date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

INGRESS = '/api/public/site-stats'
ORIGIN = 'https://app.wish-bot.ru'
RETENTION_DAYS = 180
MAX_BODY = 256
APP_ID = 0x57415354
MOSCOW = ZoneInfo('Europe/Moscow')
CATALOG = json.loads((Path(__file__).resolve().parents[1] / 'web/content/public-stats.json').read_text())
PAGES = frozenset(CATALOG['pages'].values()) | {'legal'}
SOURCES = frozenset(CATALOG['sources'])
CAMPAIGNS = CATALOG['campaigns']
SERVICES = frozenset(CATALOG['pages'].values()) - {'home', 'gallery', 'prices', 'articles', 'photosessions-new-year'}
TARGETS = SERVICES | {'general'}
SCHEMA = """CREATE TABLE IF NOT EXISTS public_counts (
    day TEXT NOT NULL, page TEXT NOT NULL, source TEXT NOT NULL, campaign TEXT NOT NULL,
    target TEXT NOT NULL, event TEXT NOT NULL CHECK (event IN ('open','max')),
    count INTEGER NOT NULL CHECK (count > 0),
    PRIMARY KEY (day,page,source,campaign,target,event)
) WITHOUT ROWID"""
UPSERT = """INSERT INTO public_counts VALUES (?,?,?,?,?,?,1)
    ON CONFLICT(day,page,source,campaign,target,event) DO UPDATE SET count=count+1"""


def moscow_today():
    return datetime.now(MOSCOW).date()


def keep_since(today):
    return today - timedelta(days=RETENTION_DAYS - 1)


def validate_event(data):
    if not isinstance(data, dict) or set(data) != {'event', 'page', 'source', 'campaign', 'target'}:
        raise ValueError('invalid_dimensions')
    if any(not isinstance(value, str) for value in data.values()):
        raise ValueError('invalid_dimensions')
    event, page, source, campaign, target = (data[key] for key in ('event', 'page', 'source', 'campaign', 'target'))
    if (page not in PAGES or source not in SOURCES
            or campaign not in {'none', 'other'} and CAMPAIGNS.get(campaign) != source
            or event not in {'open', 'max'}
            or event == 'open' and target != ''
            or event == 'max' and target not in TARGETS):
        raise ValueError('invalid_dimensions')
    return page, source, campaign, target, event


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate_dimension')
    return result


def period_start(day, period):
    if period == 'week':
        return day - timedelta(days=day.weekday())
    if period == 'month':
        return day.replace(day=1)
    return day


def metrics(counts):
    opens, clicks = counts['open'], counts['max']
    return {'opens': opens, 'max_clicks': clicks, 'click_rate': clicks / opens if opens else None}


class PublicStats:
    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_absolute() or self.path.resolve() != self.path:
            raise ValueError('Use a dedicated absolute statistics path without symlinks')

    def connect(self, mode):
        return sqlite3.connect(f'{self.path.as_uri()}?mode={mode}', uri=True, timeout=1)

    def initialize(self):
        with closing(self.connect('rwc')) as db, db:
            db.execute('BEGIN IMMEDIATE')
            app_id = db.execute('PRAGMA application_id').fetchone()[0]
            if app_id != APP_ID and (app_id or db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone()):
                raise sqlite3.DatabaseError('not_statistics_database')
            db.execute(SCHEMA)
            db.execute(f'PRAGMA application_id={APP_ID}')

    def prune(self):
        with closing(self.connect('rw')) as db, db:
            db.execute('PRAGMA secure_delete=ON')
            db.execute('DELETE FROM public_counts WHERE day<?', (keep_since(moscow_today()).isoformat(),))

    def record(self, dimensions):
        with closing(self.connect('rw')) as db, db:
            db.execute(UPSERT, (moscow_today().isoformat(), *dimensions))

    def report(self, start: date, end: date, period: str):
        if period not in {'day', 'week', 'month'} or not keep_since(moscow_today()) <= start <= end <= moscow_today():
            raise ValueError('invalid_period')
        keysets = {name: defaultdict(Counter) for name in ('periods', 'services', 'sources', 'campaigns', 'destinations')}
        totals = Counter()
        with closing(self.connect('ro')) as db:
            if db.execute('PRAGMA application_id').fetchone()[0] != APP_ID:
                raise sqlite3.DatabaseError('not_statistics_database')
            for day, page, source, campaign, target, event, count in db.execute(
                'SELECT * FROM public_counts WHERE day BETWEEN ? AND ?', (start.isoformat(), end.isoformat()),
            ):
                totals[event] += count
                keysets['periods'][period_start(date.fromisoformat(day), period).isoformat()][event] += count
                keysets['sources'][source][event] += count
                keysets['campaigns'][campaign][event] += count
                if page in SERVICES or page == 'photosessions-new-year':
                    keysets['services'][page][event] += count
                if event == 'max':
                    keysets['destinations'][target][event] += count
        return {'start': start.isoformat(), 'end': end.isoformat(), 'period': period, 'total': metrics(totals),
                **{name: [{'key': key, **metrics(counts)} for key, counts in sorted(groups.items())]
                   for name, groups in keysets.items()}}


class BodyTooLarge(Exception):
    pass


async def read_event(request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            raise BodyTooLarge
        data.extend(chunk)
    return validate_event(json.loads(data, object_pairs_hook=unique_fields))


def create_collector(path=None):
    from starlette.applications import Starlette
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import ClientDisconnect, Request
    from starlette.responses import Response
    from starlette.routing import Route

    store = PublicStats(path or os.environ['WISH_PUBLIC_STATS_DATABASE'])

    def response(status):
        return Response(status_code=status, headers={'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex, nofollow'})

    async def accept(request: Request):
        if (request.headers.getlist('origin') != [ORIGIN]
                or request.headers.getlist('sec-fetch-site') not in ([], ['same-origin'])):
            return response(403)
        if request.scope.get('query_string'):
            return response(400)
        if request.headers.getlist('content-type') != ['application/json'] or 'content-encoding' in request.headers:
            return response(415)
        try:
            event = await read_event(request)
        except BodyTooLarge:
            return response(413)
        except (ValueError, RecursionError, ClientDisconnect):
            return response(400)
        try:
            await run_in_threadpool(store.record, event)
        except sqlite3.Error:
            return response(503)
        return response(204)

    async def expire():
        while True:
            await asyncio.sleep(3600)
            try:
                await run_in_threadpool(store.prune)
            except sqlite3.Error:
                logging.getLogger(__name__).warning('public_statistics_prune_failed')

    @asynccontextmanager
    async def lifespan(_app):
        await run_in_threadpool(store.initialize)
        await run_in_threadpool(store.prune)
        cleanup = asyncio.create_task(expire())
        try:
            yield
        finally:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup

    return Starlette(lifespan=lifespan, routes=[Route(INGRESS, accept, methods=['POST'])])
