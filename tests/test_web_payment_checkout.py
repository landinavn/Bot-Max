"""Exercise Web checkout and the shared Payform contract with synthetic responses only."""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, parse_qsl, urlsplit
from uuid import uuid4

from aiohttp import ClientError
import aiosqlite
import pytest

from payment_identity_store import WebOrderStore
from prodamus import PACKAGES, parse_form_fields, sign_link_payload, sign_payload
from web_payment_checkout import (
    BROWSER_RETURN, FORM, NOTIFICATION, CheckoutConflict, SyntheticPayform,
    WebCheckoutService, WebCheckoutStore,
)
from webhook import create_webhook_app


OWNER = '32d44b3c-aef0-4b05-bf75-15123381c27d'
OTHER = '0b5bd138-7a63-482a-af66-ec3628a69b13'
COMMAND = '9625923e-2b63-4161-b55e-5e8b9a609f69'
KEY = 'synthetic-web-payform-secret'
NOW = 1_795_000_040
LINK = FORM + 'payment/synthetic'


@pytest.fixture
async def store(tmp_path):
    store = WebCheckoutStore(tmp_path / 'checkouts.sqlite3')
    await store.install()
    return store


def service(store, respond=None, *, now=NOW):
    return WebCheckoutService(store, SyntheticPayform(respond), KEY, clock=lambda: now)


async def count(store, table):
    async with aiosqlite.connect(store.path.as_uri() + '?mode=ro', uri=True) as db:
        async with db.execute(f'SELECT count(*) FROM {table}') as cursor:
            return (await cursor.fetchone())[0]


def wire_fields(url):
    return parse_form_fields(parse_qsl(urlsplit(str(url)).query))


@pytest.mark.parametrize(('package', 'amount', 'credits'), [
    ('one', '99.00', 1), ('three', '199.00', 3), ('five', '299.00', 5), ('fifteen', '799.00', 15),
])
async def test_server_snapshot_is_used_for_wire_and_product_right(store, package, amount, credits):
    async def respond(url):
        fields = wire_fields(url)
        saved = await WebOrderStore(store.path).get(fields['order_id'])
        assert saved.owner == OWNER and saved.amount_kopecks == int(amount.split('.')[0]) * 100
        assert await count(store, 'web_payment_link_attempts') == 1
        assert (await checkout.return_status(OWNER, saved.order_num)).state == 'link_unknown'
        signature = fields.pop('sign')
        assert sign_link_payload(fields, KEY) == signature
        assert fields.keys() == {
            'do', 'order_id', 'products', 'urlNotification', 'urlReturn', 'urlSuccess',
            'payments_limit', 'link_expired',
        }
        assert fields['products'] == [{
            'name': saved.product_name, 'price': amount, 'quantity': '1',
        }]
        assert fields['do'] == 'link' and fields['payments_limit'] == '1'
        assert OWNER not in str(url) and KEY not in str(url)
        assert fields['urlNotification'] == NOTIFICATION
        assert urlsplit(fields['urlSuccess'])._replace(query='').geturl() == BROWSER_RETURN
        assert fields['urlSuccess'] == fields['urlReturn']
        assert parse_qs(urlsplit(fields['urlSuccess']).query) == {'checkout': [saved.order_num]}
        return 200, '{"payment_link":"' + LINK + '"}'

    checkout = service(store, respond)
    view = await checkout.create(OWNER, package=package, command=COMMAND)
    assert view.state == 'link_ready' and view.payment_link == LINK
    assert view.intent.credits == credits and view.intent.products == ('postcard', 'vision_board')
    echo = checkout._signed_binding(view.intent)
    assert await checkout.match_checkout_binding(view.intent.order.order_num, echo) == view.intent
    assert await checkout.match_checkout_binding(view.intent.order.order_num, '0' * 64) is None
    assert await checkout.match_checkout_binding('web-' + str(uuid4()), echo) is None


async def test_browser_cannot_supply_price_sku_owner_or_quantity(store):
    call = AsyncMock(return_value=(200, LINK))
    checkout = service(store, call)
    for field in ('amount_kopecks', 'sku', 'currency', 'quantity', 'product_name'):
        with pytest.raises(TypeError):
            await checkout.create(OWNER, package='three', command=COMMAND, **{field: 'forged'})
    with pytest.raises(ValueError, match='Unknown Web package'):
        await checkout.create(OWNER, package='compromised', command=COMMAND)
    with pytest.raises(ValueError, match='Canonical checkout command'):
        await checkout.create(OWNER, package='three', command='not-a-uuid')
    assert await count(store, 'web_payment_orders') == 0
    call.assert_not_awaited()


async def test_restart_recovers_same_link_and_detects_idempotency_conflict(store):
    call = AsyncMock(return_value=(200, LINK))
    original = await service(store, call).create(OWNER, package='three', command=COMMAND)
    reopened = service(WebCheckoutStore(store.path), call)
    assert await reopened.create(OWNER, package='three', command=COMMAND) == original
    with pytest.raises(CheckoutConflict):
        await reopened.create(OWNER, package='five', command=COMMAND)
    call.assert_awaited_once()
    assert await count(store, 'web_payment_orders') == 1


async def test_lost_response_never_replays_and_preserves_product_binding(store):
    sent = []

    async def respond(url):
        sent.append(wire_fields(url))
        raise TimeoutError('synthetic Payform created a link before timing out')

    first = await service(store, respond).create(OWNER, package='three', command=COMMAND)
    order_num = first.intent.order.order_num
    assert first.state == 'link_unknown' and first.payment_link is None
    assert await count(store, 'web_payment_link_attempts') == 1
    reopened = service(WebCheckoutStore(store.path), respond)
    assert await reopened.create(OWNER, package='three', command=COMMAND) == first
    assert await reopened.issue_link(OWNER, order_num) == first
    assert await reopened.store.issued_intent(order_num) == first.intent
    assert await reopened.store.issued_intent(order_num, require_ready=True) is None
    assert len(sent) == 1


@pytest.mark.parametrize(('status', 'body'), [
    (302, LINK), (307, 'https://outside.invalid/pay'), (500, LINK), (200, None),
    (200, 'http://fixture.payform.invalid/pay'),
    (200, 'https://fixture.payform.invalid.evil.invalid/pay'),
    (200, 'https://evil.invalid@fixture.payform.invalid/pay'),
    (200, 'https://fixture.payform.invalid:444/pay'),
    (200, 'https://fixture.payform.invalid/pay#section'),
    (200, 'https://fixture.payform.invalid/pay\\fragment'),
    (200, 'https://fixture.payform.invalid/pay\nnow'),
    (200, 'https://fixture.payform.invalid'),
    (200, '{"link":"https://wrong.invalid/","link":"' + LINK + '"}'),
    (200, '{"payment_link":"https://wrong.invalid/","link":"' + LINK + '"}'),
])
async def test_bad_link_or_provider_status_is_held_without_redirection_or_retry(store, status, body):
    call = AsyncMock(return_value=(status, body))
    checkout = service(store, call)
    first = await checkout.create(OWNER, package='three', command=COMMAND)
    assert (first.state, first.payment_link) == ('link_unknown', None)
    assert await checkout.create(OWNER, package='three', command=COMMAND) == first
    call.assert_awaited_once()


async def test_client_error_is_uncertain(store):
    checkout = service(store, AsyncMock(side_effect=ClientError('transport interrupted')))
    assert (await checkout.create(OWNER, package='three', command=COMMAND)).state == 'link_unknown'


async def test_owner_only_status_issue_and_expiry(store):
    call = AsyncMock(return_value=(200, LINK))
    checkout = service(store, call)
    view = await checkout.create(OWNER, package='three', command=COMMAND)
    order_num = view.intent.order.order_num
    assert await checkout.return_status(OTHER, order_num) is None
    assert await checkout.issue_link(OTHER, order_num) is None
    assert (await checkout.return_status(OWNER, order_num)).payment_link == LINK
    expired = await service(store, call, now=view.intent.deadline).issue_link(OWNER, order_num)
    assert (expired.state, expired.payment_link) == ('expired', None)
    call.assert_awaited_once()
    second = await checkout.create(OTHER, package='three', command=COMMAND)
    assert second.intent.order.order_num != order_num and second.intent.order.owner == OTHER


async def test_changed_terms_cannot_reuse_attempt_link_or_grant_binding(store):
    checkout = service(store)
    view = await checkout.create(OWNER, package='three', command=COMMAND)
    order_num = view.intent.order.order_num
    async with aiosqlite.connect(store.path) as db:
        await db.execute("UPDATE web_checkout_terms SET credits=99 WHERE order_num=?", (order_num,))
        await db.commit()

    status = await checkout.return_status(OWNER, order_num)
    assert (status.state, status.payment_link) == ('link_unknown', None)
    assert await checkout.store.issued_intent(order_num, require_ready=True) is None
    assert await checkout.match_checkout_binding(order_num, checkout._signed_binding(view.intent)) is None


async def test_same_canonical_store_and_rc1_checkout_conflict(tmp_path):
    existing = WebOrderStore(tmp_path / 'identity.sqlite3')
    await existing.install()
    old = await existing.create(OWNER, product='postcards', sku='fixture', offer_version='fixture',
                                amount_kopecks=100, currency='RUB', product_name='Синтетический заказ')
    checkout_store = WebCheckoutStore(existing.path)
    await checkout_store.install()
    assert await checkout_store.get(old.order_num) == old
    assert await service(checkout_store).issue_link(OWNER, old.order_num) is None

    old_rc1 = WebCheckoutStore(tmp_path / 'rc1.sqlite3')
    async with aiosqlite.connect(old_rc1.path) as db:
        await db.execute('CREATE TABLE web_checkouts(id TEXT PRIMARY KEY)')
    with pytest.raises(CheckoutConflict, match='RC1'):
        await old_rc1.install()


async def test_return_is_read_only_and_existing_webhook_handles_only_max(store, credit_db):
    await credit_db.create_payment_order('max-fixture', 101, 3, 19900, PACKAGES[3][1])
    checkout = service(store)
    issued = await checkout.create(OWNER, package='three', command=COMMAND)
    order = issued.intent.order

    async def deliver(payment, **flags):
        payload = {
            'order_num': payment, 'order_id': 'fixture-provider-payment', 'payment_status': 'success',
            'sum': '199.00', 'currency': 'rub',
            'products': [{'name': PACKAGES[3][1], 'price': '199.00', 'quantity': '1'}], **flags,
        }
        payments = SimpleNamespace(secret=KEY, validate_payment=validator.validate_payment)
        app = create_webhook_app(payments)
        handler = next(route.handler for route in app.router.routes() if route.method == 'POST')
        request = SimpleNamespace(content_type='application/json', text=AsyncMock(return_value=json.dumps(payload)),
                                  headers={'Sign': sign_payload(payload, KEY)})
        return await handler(request)

    from prodamus import ProdamusPayments

    validator = object.__new__(ProdamusPayments)
    validator.domain = 'https://fixture.payform.invalid/'
    assert await checkout.return_status(OWNER, order.order_num) == issued
    assert await credit_db.get_user(101) is None
    assert (await deliver(order.order_num, is_test='1')).status == 200
    assert (await deliver(order.order_num)).status == 400
    assert await credit_db.get_user(101) is None
    assert (await deliver('max-fixture')).status == 200
    assert (await credit_db.get_user(101))['balance'] == 3
    assert await checkout.return_status(OWNER, order.order_num) == issued
    async with aiosqlite.connect(store.path) as db:
        async with db.execute('SELECT name FROM sqlite_schema WHERE type="table" ORDER BY name') as cursor:
            assert await cursor.fetchall() == [
                ('web_checkout_drafts',), ('web_checkout_terms',), ('web_payment_link_attempts',),
                ('web_payment_music_drafts',), ('web_payment_orders',),
            ]


PROCESS = """
import asyncio
import os
from pathlib import Path
import sys
from web_payment_checkout import FORM, SyntheticPayform, WebCheckoutService, WebCheckoutStore

db, gate, calls, owner, command, action = sys.argv[1:]

async def respond(url):
    with Path(calls).open('a') as events:
        events.write('sent\\n')
    if action == 'die':
        os._exit(73)
    await asyncio.sleep(0.35)
    return 200, FORM + 'payment/concurrent'

async def main():
    checkout = WebCheckoutService(WebCheckoutStore(Path(db)), SyntheticPayform(respond), 'fixture-key',
                                  clock=lambda: 1795000040)
    print('ready', flush=True)
    while not Path(gate).is_file():
        await asyncio.sleep(0.02)
    view = await checkout.create(owner, package='three', command=command)
    print(view.intent.order.order_num, view.state, flush=True)

asyncio.run(main())
"""


async def run_processes(store, directory, actions):
    gate, calls = directory / 'go', directory / 'outbound'
    processes = []
    try:
        for action in actions:
            processes.append(await asyncio.create_subprocess_exec(
                sys.executable, '-c', PROCESS, str(store.path), str(gate), str(calls), OWNER, COMMAND, action,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=Path(__file__).resolve().parent.parent,
            ))
        assert await asyncio.gather(*(child.stdout.readline() for child in processes)) == [b'ready\n'] * len(actions)
        gate.touch()
        results = await asyncio.gather(*(child.communicate() for child in processes))
        return [(child.returncode, *result) for child, result in zip(processes, results)], calls.read_text()
    finally:
        for child in processes:
            if child.returncode is None:
                child.kill()
                await child.wait()


async def test_cross_process_double_click_sends_one_request(store, tmp_path):
    results, sent = await run_processes(store, tmp_path, ('normal', 'normal'))
    assert all(code == 0 and not stderr for code, _, stderr in results)
    assert sent == 'sent\n'
    orders = {stdout.decode().split()[0] for _, stdout, _ in results}
    assert len(orders) == 1
    assert (await service(store).return_status(OWNER, orders.pop())).state == 'link_ready'
    assert await count(store, 'web_payment_orders') == await count(store, 'web_payment_link_attempts') == 1


async def test_dead_process_after_send_leaves_one_durable_unknown_attempt(store, tmp_path):
    results, sent = await run_processes(store, tmp_path, ('die',))
    assert results[0][0] == 73 and sent == 'sent\n'
    never = AsyncMock(return_value=(200, LINK))
    result = await service(WebCheckoutStore(store.path), never).create(OWNER, package='three', command=COMMAND)
    never.assert_not_awaited()
    assert (result.state, result.payment_link) == ('link_unknown', None)
    assert await count(store, 'web_payment_link_attempts') == 1
