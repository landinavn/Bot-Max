"""One guarded receipt authority for the Web cabinet and the native MAX writer."""

import asyncio
from contextlib import closing
from io import BytesIO
import sqlite3
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import database
from prodamus import sign_payload
from payment_receipts.operator import OperatorService, VerifiedEvidence, evidence_tag
from webhook import create_webhook_app
from web.fixtures.account_server import make_preview
from test_payment_core_settlement import max_notice, query
from test_sales_stats import make_order
from test_web_account_data import client, error, login
from test_web_postcard_commerce import package, positive_terms
from test_web_postcard_upload import ACCOUNT, action, prepared, rights, status, url


async def deliver(webhook, scope, notice):
    signature = sign_payload(notice, scope.form.secret)
    reply = await webhook.post('/prodamus/webhook', json=notice, headers={'Sign': signature})
    await reply.read()
    return reply.status


async def test_registered_customer_checkout_webhook_editor_and_private_download(tmp_path, monkeypatch):
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True)
    scope = app.state.payment_scope
    monkeypatch.setattr(database, 'DATABASE_PATH', scope.max_path)
    async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=scope))) as webhook:
        async with client(app) as own, client(app) as other:
            with closing(sqlite3.connect(scope.rights_path)) as db:
                assert db.execute('SELECT count(*) FROM accounts').fetchone() == (3,)
            owner, headers = await login(own, app, 'new@example.test')
            assert (await own.get(ACCOUNT + '/overview')).json()['entitlements']['rights'] == []
            await positive_terms(own, headers)
            checkout = await package(own, headers, 'three')
            assert checkout['payment_url'].startswith('https://fixture.payform.invalid/')
            assert await rights(app, owner) == 0
            assert (await own.post('/api/v1/auth/logout', headers=headers, json={})).status_code == 200
            assert (await own.get(ACCOUNT + '/entitlements')).status_code == 401
            # Reopen the stored account through an independent browser session.
            await asyncio.sleep(app.state.auth.settings.resend_interval + 0.1)
            resumed, headers = await login(own, app, 'new@example.test')
            assert resumed == owner
            payment = app.state.commerce.payment
            view = await payment.read(owner, checkout['id'])
            web = payment.fixture_notice(view)
            max_order = await make_order(database, 'credit', 3)
            native = max_notice(max_order, 'candidate-max-receipt')
            assert web['sum'] == native['sum'] == '199.00'
            assert await asyncio.gather(deliver(webhook, scope, native), deliver(webhook, scope, web)) == [200, 200]
            assert await deliver(webhook, scope, web) == 200
            assert await deliver(webhook, scope, dict(web, payment_status='order_canceled')) == 200
            assert (await database.get_user(max_order['user_id']))['balance'] == 3
            assert await rights(app, owner) == 3
            assert await query(scope.registry.path, 'SELECT channel,state FROM receipts ORDER BY channel') == [
                ('max', 'settled'), ('web', 'settled')]
            assert (await own.get(ACCOUNT + '/orders/' + checkout['id'])).json()['state'] == 'paid'
            assert len((await own.get(ACCOUNT + '/orders')).json()['items']) == 1

            draft = await prepared(own, headers)
            assert (await action(own, headers, draft)).status_code == 202
            assert await app.state.postcard_worker.tick()
            finished = await status(own, draft)
            assert finished['state'] == 'ready' and await rights(app, owner) == 2
            path = f"{ACCOUNT}/works/{finished['work_id']}/download"
            reply = await own.get(path)
            assert reply.headers['content-disposition'] == 'attachment; filename="postcard.webp"'
            assert reply.headers['cache-control'] == 'no-store'
            with Image.open(BytesIO(reply.content)) as card:
                assert card.size == (1024, 1536)
            await login(other, app, 'guest@example.test')
            error(await other.get(url(draft, '/preview')), 404, 'not_found')
            error(await other.get(path), 404, 'not_found')
            assert (await database.get_user(max_order['user_id']))['balance'] == 3
            with closing(sqlite3.connect(scope.rights_path)) as db:
                assert db.execute("SELECT name FROM sqlite_schema WHERE name='web_checkouts'").fetchall() == []


async def test_paused_reopened_cabinet_keeps_existing_orders_payable(tmp_path):
    app = await make_preview(tmp_path)
    async with client(app) as own:
        owner, headers = await login(own, app, 'empty@example.test')
        await positive_terms(own, headers)
        existing = await package(own, headers)

    paused = await make_preview(tmp_path, sales_open=False)
    scope = paused.state.payment_scope
    async with client(paused) as own:
        _, headers = await login(own, paused, 'empty@example.test')
        assert (await own.get('/api/v1/commerce/packages')).json()['sales_open'] is False
        error(await own.post('/api/v1/commerce/checkout', headers=headers, json={
            'package': 'three', 'idempotency_key': '6b716204-5054-4798-bfcd-c4b99e3511a8',
        }), 409, 'web_sales_paused')
        read = await own.get('/api/v1/commerce/checkout/' + existing['id'])
        assert read.json()['state'] == 'pending'
        assert (await own.post('/api/v1/commerce/checkout/' + existing['id'] + '/reconcile',
                               headers=headers, json={})).json()['state'] == 'pending'
        assert await rights(paused, owner) == 0
        payment = paused.state.commerce.payment
        view = await payment.read(owner, existing['id'])
        async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=scope))) as webhook:
            assert await deliver(webhook, scope, payment.fixture_notice(view)) == 200
        assert (await own.get(ACCOUNT + '/orders/' + existing['id'])).json()['state'] == 'paid'
        assert await rights(paused, owner) == 1


async def test_integrated_operator_can_resolve_unknown_link_once(tmp_path, monkeypatch):
    operator = 'fixture'
    token = 'independent-test-operator-token'
    app = await make_preview(tmp_path, operators={operator: token})
    scope = app.state.payment_scope

    async def lost_response(url):
        raise TimeoutError('synthetic form response lost')

    monkeypatch.setattr(scope.web.transport, 'respond', lost_response)
    async with client(app) as own:
        owner, headers = await login(own, app, 'empty@example.test')
        await positive_terms(own, headers)
        checkout = await package(own, headers)
        assert checkout['state'] == 'link_unknown'
        assert checkout['payment_url'] is None
        payment = app.state.commerce.payment
        view = await payment.read(owner, checkout['id'])
        notice = payment.fixture_notice(view)
        async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=scope))) as webhook:
            assert await deliver(webhook, scope, notice) == 200
        assert await rights(app, owner) == 0
        service = OperatorService(scope)
        [held] = await service.pending(operator, token)
        assert held['reason'] == 'web_entitlement_unverified'
        paid_at = int(scope.clock())
        evidence = VerifiedEvidence(held['event_key'], held['receipt'], 'paid', held['order_num'],
                                    owner, 9900, 'RUB', paid_at)
        decision = {'decision_id': str(uuid4()), 'action': 'settle', 'reason': 'fixture_confirmed',
                    'evidence': evidence, 'tag': evidence_tag(scope.witness, evidence)}
        await service.decide(operator, token, **decision)
        await service.decide(operator, token, **decision)
        assert await rights(app, owner) == 1
        assert (await own.get(ACCOUNT + '/orders/' + checkout['id'])).json()['state'] == 'paid'
