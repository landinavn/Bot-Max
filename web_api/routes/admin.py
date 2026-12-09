"""Allowlisted commercial reporting over the existing payment and order ledgers."""

import csv
import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from io import StringIO
from typing import Annotated

from fastapi import APIRouter, Query, Request
from starlette.responses import Response

from accounts.storage import connect
from entitlements.repository import rows
from max_web_attribution import FIRST_SOURCES
from payment_identity_store import MAX_TABLES
from web_api.dependencies import current_account
from web_api.security import APIError


router = APIRouter(prefix='/api/v1/admin', tags=['Commercial reporting'])
PERIODS = 31 * 86400
MAX_ACQUISITION = frozenset({'vk_ads', 'yandex_ads', 'yandex_newyear', 'vk_posts', 'dzen_posts', 'youtube', 'unmarked',
                             *FIRST_SOURCES.values()})


async def administrator(request):
    account = await current_account(request, query_keys={'start', 'end'})
    if account.id not in request.app.state.settings.admin_accounts:
        raise APIError(404, 'not_found')
    return request.app.state.commerce.payment, account.id


@asynccontextmanager
async def read(path):
    async with connect(path, 3, readonly=True) as db:
        await db.execute('BEGIN')
        yield db


async def snapshot(scope, start, end):
    await scope._verify_scope()
    amounts = defaultdict(lambda: {'sales': 0, 'amount_kopecks': 0, 'buyers': set()})
    buyers = defaultdict(lambda: defaultdict(int))
    paid_max = set()
    max_orders = []
    max_studio_costs = None
    refunds = None
    max_sources = defaultdict(lambda: {'sales': 0, 'amount_kopecks': 0})
    image_authority = getattr(scope, 'image_authority', None)

    def add(channel, product, owner, amount):
        entry = amounts[channel, product]
        entry['sales'] += 1
        entry['amount_kopecks'] += amount
        entry['buyers'].add(owner)
        buyers[channel][owner] += 1

    async with read(scope.max_path) as db:
        user_fields = {item['name'] for item in await rows(db, 'PRAGMA table_info(users)')}
        sources = 'u.first_start_source' if 'first_start_source' in user_fields else 'NULL'
        for table, product in MAX_TABLES.items():
            max_orders.extend(dict(product=product, **item) for item in await rows(db, f'''SELECT
                CASE WHEN status IN ('pending','paid','manual','completed','cancelled') THEN status ELSE 'other' END AS stage,
                COUNT(*) AS count FROM {table} GROUP BY stage ORDER BY stage'''))
            items = await rows(db, f"""SELECT p.provider_payment_id,p.amount_kopecks,p.user_id,{sources} AS acquisition
                FROM {table} p LEFT JOIN users u ON u.user_id=p.user_id
                WHERE p.status IN ('paid','manual','completed') AND p.provider_payment_id IS NOT NULL
                  AND CAST(strftime('%s',p.paid_at) AS INTEGER)>=? AND CAST(strftime('%s',p.paid_at) AS INTEGER)<?
                ORDER BY p.provider_payment_id LIMIT 50001""", (start,end))
            if len(items) > 50000:
                raise APIError(422, 'report_period_too_large')
            for item in items:
                receipt = item['provider_payment_id']
                if receipt in paid_max or not isinstance(item['amount_kopecks'], int) or item['amount_kopecks'] <= 0:
                    raise APIError(409, 'report_reconciliation_required')
                paid_max.add(receipt)
                add('max', product, item['user_id'], item['amount_kopecks'])
                source = item['acquisition'] if item['acquisition'] in MAX_ACQUISITION else 'unknown'
                max_sources[source]['sales'] += 1
                max_sources[source]['amount_kopecks'] += item['amount_kopecks']
        registered_max = (await rows(db, 'SELECT COUNT(*) AS count FROM users'))[0]['count']
        if await rows(db, "SELECT 1 FROM sqlite_schema WHERE name='cartoon_jobs'"):
            max_studio_costs = (await rows(db, '''SELECT COUNT(*) AS jobs, COUNT(actual) AS reconciled,
                SUM(actual) AS usd_micros FROM cartoon_jobs WHERE status IN ('done','manual','failed')
                AND CAST(strftime('%s',created_at) AS INTEGER)>=? AND CAST(strftime('%s',created_at) AS INTEGER)<?''',
                                          (start,end)))[0]

    def receipt_snapshot(db, _):
        paid = [tuple(item) for item in db.execute('''SELECT order_num,receipt,product FROM receipts
            WHERE channel='web' AND state='settled' AND received_at>=? AND received_at<?
            ORDER BY receipt LIMIT 50001''', (start, end))]
        reviews = [dict(item) for item in db.execute('''SELECT
            CASE WHEN q.channel IN ('max','web') THEN q.channel ELSE 'unknown' END AS source,
            COUNT(*) AS count FROM reconciliation_required q
            LEFT JOIN operator_decisions d USING(event_key) WHERE d.id IS NULL
            GROUP BY source ORDER BY source''')]
        return paid, reviews

    settled, reviews = await scope.registry._run(receipt_snapshot)
    if len(settled) > 50000:
        raise APIError(422, 'report_period_too_large')

    async with read(scope.rights_path) as db:
        registered_web = (await rows(db, 'SELECT COUNT(*) AS count FROM accounts'))[0]['count']
        links = await rows(db, """SELECT i.account_id,i.provider_subject FROM account_identities i
            WHERE i.provider='max' AND i.verified_at IS NOT NULL AND EXISTS (
              SELECT 1 FROM account_link_operations o WHERE o.account_id=i.account_id
              AND CAST(o.max_user_id AS TEXT)=i.provider_subject AND o.state='completed'
              AND o.completed_at IS NOT NULL AND o.max_confirmed_at IS NOT NULL)
            ORDER BY i.id LIMIT 50001""")
        if len(links) > 50000:
            raise APIError(422, 'report_period_too_large')
        linked_max = {item['provider_subject']: item['account_id'] for item in links}
        for order, receipt, product in settled:
            saved = await rows(db, 'SELECT owner,amount_kopecks,product FROM web_payment_orders WHERE order_num=?',
                               (order,))
            if receipt in paid_max or len(saved) != 1 or saved[0]['product'] != product:
                raise APIError(409, 'report_reconciliation_required')
            add('web', product, saved[0]['owner'], saved[0]['amount_kopecks'])
        jobs = await rows(db, '''SELECT product,stage,COUNT(*) AS count FROM web_service_drafts
            GROUP BY product,stage ORDER BY product,stage''')
        if await rows(db, "SELECT 1 FROM sqlite_schema WHERE name='web_fulfillment_orders'"):
            jobs.extend(await rows(db, '''SELECT product,stage,COUNT(*) AS count FROM web_fulfillment_orders
                GROUP BY product,stage ORDER BY product,stage'''))
        if await rows(db, "SELECT 1 FROM sqlite_schema WHERE name='web_postcards'"):
            jobs.extend(await rows(db, '''SELECT product,state AS stage,COUNT(*) AS count FROM web_postcards
                WHERE cancelled=0 GROUP BY product,state ORDER BY product,state'''))
        if await rows(db, "SELECT 1 FROM sqlite_schema WHERE name='web_verified_refunds'"):
            refunds = (await rows(db, '''SELECT
                COUNT(CASE WHEN f.state='held' THEN 1 END) AS pending,
                COUNT(CASE WHEN f.state='confirmed' AND f.resolved>=? AND f.resolved<? THEN 1 END) AS confirmed,
                COALESCE(SUM(CASE WHEN f.state='confirmed' AND f.resolved>=? AND f.resolved<? THEN f.amount END),0) AS amount_kopecks
                FROM web_verified_refunds f JOIN entitlement_grants g ON g.id=f.grant_id
                WHERE (? OR g.kind!='image_credit')''', (start,end,start,end,image_authority is None)))[0]
    image_refunds = await image_authority.refund_summary(start, end) if image_authority is not None else None
    combined = defaultdict(int)
    for channel, owners in buyers.items():
        for owner, number in owners.items():
            account = owner if channel == 'web' else linked_max.get(str(owner))
            key = ('web', account) if account is not None else ('max', owner)
            combined[key] += number
    revenue = {channel: sum(entry['amount_kopecks'] for (source, _), entry in amounts.items()
                            if source == channel) for channel in buyers}
    confirmed_refunds = {'max': 0, 'web': refunds['amount_kopecks'] if refunds else 0}
    for refund in image_refunds or ():
        confirmed_refunds[refund['channel']] += refund['amount_kopecks']
    return {'start': start, 'end': end, 'currency': 'RUB', 'max_users': registered_max,
            'web_accounts': registered_web, 'linked': len(links), 'service_jobs': jobs,
            'max_orders': max_orders, 'open_payment_reviews': reviews, 'web_refunds':refunds,
            'max_studio_costs':max_studio_costs, 'image_refunds':image_refunds,
            'after_confirmed_refunds': [dict(channel=channel, amount_kopecks=revenue.get(channel, 0) - amount)
                                        for channel, amount in confirmed_refunds.items()],
            'max_acquisition': [dict(source=source, **values) for source, values in sorted(max_sources.items())],
            'totals': purchase_summary(combined, sum(revenue.values())),
            'channels': [dict(channel=channel, **purchase_summary(owners, revenue[channel]))
                         for channel, owners in sorted(buyers.items())],
            'sales': [dict(channel=channel, product=product, sales=data['sales'],
                           amount_kopecks=data['amount_kopecks'], buyers=len(data['buyers']))
                      for (channel, product), data in sorted(amounts.items())]}


def purchase_summary(owners, amount):
    sales = sum(owners.values())
    return dict(buyers=len(owners), repeat_buyers=sum(number > 1 for number in owners.values()),
                sales=sales, amount_kopecks=amount,
                average_kopecks=(amount + sales // 2) // sales if sales else None)


def period(scope, start, end):
    if start is None and end is None:
        now = datetime.fromtimestamp(scope.clock(), ZoneInfo('Europe/Moscow'))
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(midnight.timestamp()), int((midnight + timedelta(days=1)).timestamp())
    if start is None or end is None or not 0 < end - start <= PERIODS:
        raise APIError(422, 'invalid_report_period')
    return start, end


Epoch = Annotated[int | None, Query(ge=0, le=4102444800)]


async def report_for(payment, owner, start, end):
    if payment.scope is not None:
        return await snapshot(payment.scope, *period(payment.scope, start, end))
    from payment_receipts.guard import PaymentAuthorizationError
    from payment_receipts.registry import RegistryUnavailable

    if (start is not None or end is not None) and (start is None or end is None or not 0 < end - start <= PERIODS):
        raise APIError(422, 'invalid_report_period')
    try:
        return await payment.web.commercial_report(owner, start, end)
    except (PaymentAuthorizationError, RegistryUnavailable):
        raise APIError(503, 'payment_report_unavailable') from None


@router.get('/commerce')
async def overview(request: Request, start: Epoch = None, end: Epoch = None):
    from media_lifecycle_runtime import operator_summary

    payment, account = await administrator(request)
    report = await report_for(payment, account, start, end)
    return {**report, 'media_lifecycle': await asyncio.to_thread(operator_summary),
            'can_fulfill': account in request.app.state.settings.fulfillment_operators}


@router.get('/commerce.csv')
async def export(request: Request, start: Epoch = None, end: Epoch = None):
    payment, account = await administrator(request)
    report = await report_for(payment, account, start, end)
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=('channel', 'product', 'sales', 'amount_kopecks', 'buyers'))
    writer.writeheader()
    for entry in report['sales']:
        # Product values come from the trusted catalog or fixed legacy table map.
        writer.writerow(entry)
    return Response(content=output.getvalue(), media_type='text/csv',
                    headers={'Content-Disposition': 'attachment; filename="botmax-sales.csv"'})
