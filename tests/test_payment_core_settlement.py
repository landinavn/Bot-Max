"""Settlement uses one test receipt authority and the real offline target transactions."""

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from urllib.parse import urlencode

import aiosqlite
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
import pytest

import black_friday
import database
import ded_moroz_sales
import payment_recovery
import promo1111
from entitlements import GrantSpec, VerifiedGrantEvent
from payment_receipts.settlement import SyntheticSettlement
from prodamus import PACKAGES, flatten_fields, sign_payload
from test_sales_stats import make_order
from web_payment_checkout import CheckoutConflict
from webhook import create_webhook_app


SECRET = 'synthetic-prodamus-key'
NOW = 1_795_000_040
USER = 101
OWNER = '4c4a47b6-6b13-45aa-8de0-dfd567cddb25'
COMMAND = 'e65de4e6-41f9-450d-a1fa-9791e6a079ab'
RECEIPT = 'provider-test-payment'


def clock():
    return NOW


async def query(path, sql, params=()):
    async with aiosqlite.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        async with db.execute(sql, params) as cursor:
            return await cursor.fetchall()


@pytest.fixture
async def scope(tmp_path, monkeypatch):
    contour = await SyntheticSettlement.provision(tmp_path / 'payments-synthetic', SECRET, clock=clock)
    monkeypatch.setattr(database, 'DATABASE_PATH', contour.max_path)
    async with aiosqlite.connect(contour.rights_path) as db:
        await db.execute('INSERT INTO accounts VALUES (?)', (OWNER,))
        await db.commit()
    return contour


@pytest.fixture
async def client(scope):
    async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=scope))) as client:
        yield client


def max_notice(order, receipt=RECEIPT):
    amount = f"{order['amount_kopecks'] // 100}.{order['amount_kopecks'] % 100:02d}"
    return {'order_num': order['order_id'], 'order_id': receipt, 'payment_status': 'success', 'sum': amount,
            'products': [{'name': order['product_name'], 'price': amount, 'quantity': '1'}]}


async def web_notice(scope, receipt=RECEIPT):
    view = await scope.web.create(OWNER, package='three', command=COMMAND)
    order = view.intent.order
    return max_notice({'order_id': order.order_num, 'amount_kopecks': order.amount_kopecks,
                       'product_name': order.product_name}, receipt)


async def deliver(client, notice, *, signature=None, encoding='json'):
    headers = {'Sign': signature or sign_payload(notice, SECRET)}
    if encoding == 'json':
        response = await client.post('/prodamus/webhook', json=notice, headers=headers)
    elif encoding == 'urlencoded':
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
        response = await client.post('/prodamus/webhook', data=urlencode(flatten_fields(notice)), headers=headers)
    else:
        body = FormData(default_to_multipart=True)
        for key, value in flatten_fields(notice):
            body.add_field(key, value)
        response = await client.post('/prodamus/webhook', data=body, headers=headers)
    await response.read()
    return response.status


async def balance():
    user = await database.get_user(USER)
    return (user['balance'], user['total_purchases']) if user else (0, 0)


async def web_balance(scope):
    return await scope.ledger.get_available(OWNER, 'image_credit', 'postcard')


async def receipt_rows(scope):
    return await query(scope.registry.path, 'SELECT receipt,channel,state FROM receipts ORDER BY receipt')


@pytest.mark.parametrize('encoding', ['json', 'urlencoded', 'multipart'])
async def test_authentication_and_legacy_formats(scope, client, encoding):
    notice = max_notice(await make_order(database, 'credit', 3))
    assert await deliver(client, notice, signature='a' * 64, encoding=encoding) == 403
    assert await receipt_rows(scope) == []
    assert await deliver(client, notice, encoding=encoding) == 200
    assert await balance() == (3, 1)
    assert await receipt_rows(scope) == [(RECEIPT, 'max', 'settled')]


async def test_one_hundred_retries_use_the_same_receipt(scope, client):
    notice = max_notice(await make_order(database, 'credit', 3))
    for index in range(100):
        assert await deliver(client, dict(notice, attempt=str(index))) == 200
    assert await balance() == (3, 1)
    assert await receipt_rows(scope) == [(RECEIPT, 'max', 'settled')]
    assert await web_balance(scope) == 0
    assert len(await query(scope.registry.path, 'SELECT * FROM order_claims')) == 1


@pytest.mark.parametrize(('kind', 'tariff', 'table'), [
    ('credit', 1, 'payment_orders'), ('credit_promo', 3, 'payment_orders'),
    ('promo1111', '111', 'payment_orders'), ('black_friday', 3, 'payment_orders'),
    ('photo', 590, 'photo_orders'), ('photo_repeat', 590, 'photo_orders'),
    ('audio', 'fun', 'audio_orders'), ('gift_discount', 'gift', 'audio_orders'),
    ('musical', 'direct', 'musical_orders'), ('musical', 'upsell', 'musical_orders'),
    ('cartoon', 'short', 'cartoon_orders'), ('cartoon', 'long', 'cartoon_orders'),
    ('animation', 'three', 'animation_orders'),
    ('ded_moroz', 'single', 'ded_moroz_payments'), ('ded_moroz', 'family', 'ded_moroz_payments'),
])
async def test_all_max_settlement_paths(scope, client, monkeypatch, kind, tariff, table):
    if kind == 'animation':
        order = await database.create_animation_order(USER, tariff)
    elif kind == 'ded_moroz':
        monkeypatch.setattr(ded_moroz_sales, 'enabled', lambda: True)
        monkeypatch.setattr(ded_moroz_sales, 'price_at', lambda: 99000)
        monkeypatch.setattr(ded_moroz_sales, 'family_price_at', lambda: 149000)
        order = await ded_moroz_sales.checkout(USER, variant=tariff, children_count=3 if tariff == 'family' else None)
    elif kind == 'promo1111':
        monkeypatch.setattr(promo1111, 'now', lambda: promo1111.DEADLINE - 1)
        await promo1111.progress(USER, 1, activate=True)
        order = await promo1111.create_order(USER, tariff)
    elif kind == 'black_friday':
        monkeypatch.setattr(black_friday, 'now', lambda: black_friday.END - 1)
        order = await make_order(database, 'credit', tariff)
    elif kind == 'photo_repeat':
        await database.set_promo(USER, 'photo')
        key = await database.create_photo_order('photo_synthetic_promo', USER, tariff)
        order = await database.get_photo_order(key)
    else:
        order = await make_order(database, kind, tariff)
    expected = await balance()
    notice = max_notice(order)
    assert await deliver(client, notice) == 200
    first = await balance()
    assert first[1] == expected[1] + 1
    assert await deliver(client, notice) == 200
    assert await balance() == first
    assert await query(
        scope.max_path, f'SELECT status,provider_payment_id FROM {table} WHERE order_id=?', (order['order_id'],),
    ) == [('paid', RECEIPT)]
    assert await receipt_rows(scope) == [(RECEIPT, 'max', 'settled')]
    if table == 'ded_moroz_payments':
        assert len(await query(scope.max_path, 'SELECT id FROM ded_moroz_orders WHERE payment_order_id=?',
                               (order['order_id'],))) == 1
    if table == 'photo_orders':
        assert len(await database.get_pending_photo_jobs()) == 1
    assert await web_balance(scope) == 0


@pytest.mark.parametrize('encoding', ['json', 'urlencoded', 'multipart'])
async def test_web_settlement_uses_canonical_order_with_links_paused(scope, client, encoding):
    await scope.ledger.grant(
        VerifiedGrantEvent(OWNER, 'synthetic', 'existing-package', NOW, (
            GrantSpec('image_credit', 2, ('postcard',), package_ref='web-historical'),
        )), idempotency_key='previous-synthetic-payment',
    )
    data = await web_notice(scope, 'web-paid')
    max_data = max_notice(await make_order(database, 'credit', 3), 'max-paid')
    assert data['sum'] == max_data['sum'] == '199.00'
    paused = SyntheticSettlement(scope.root, SECRET, clock=clock, web_links=False)
    with pytest.raises(CheckoutConflict):
        await paused.web.create(OWNER, package='five', command=COMMAND)
    assert (await paused.web.return_status(OWNER, data['order_num'])).state == 'link_ready'
    async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=paused))) as paused_client:
        assert await deliver(paused_client, data, signature='a' * 64, encoding=encoding) == 403
        assert await receipt_rows(scope) == []
        assert await deliver(paused_client, data, encoding=encoding) == 200
        assert await deliver(paused_client, data, encoding=encoding) == 200
    assert await balance() == (0, 0)
    assert await web_balance(scope) == 5
    assert await deliver(client, max_data) == 200
    assert await balance() == (3, 1)
    assert await web_balance(scope) == 5
    assert await query(scope.rights_path, 'SELECT package_ref FROM entitlement_grants ORDER BY quantity') == [
        ('web-historical',), (data['order_num'],),
    ]


async def test_web_retry_without_date_stays_idempotent_after_expiry(scope, client, monkeypatch):
    notice = await web_notice(scope)
    assert await deliver(client, notice) == 200
    view = await scope.web.return_status(OWNER, notice['order_num'])
    monkeypatch.setattr(scope, 'clock', lambda: view.intent.deadline + 1)
    assert await deliver(client, dict(notice, currency='rub')) == 200
    assert await receipt_rows(scope) == [(RECEIPT, 'web', 'settled')]
    assert await query(scope.registry.path, 'SELECT reason FROM reconciliation_required') == []
    assert await web_balance(scope) == 3


@pytest.mark.parametrize('include_date', [False, True])
async def test_first_late_web_notice_needs_verified_payment_time(scope, client, monkeypatch, include_date):
    notice = await web_notice(scope)
    view = await scope.web.return_status(OWNER, notice['order_num'])
    monkeypatch.setattr(scope, 'clock', lambda: view.intent.deadline + 1)
    if include_date:
        notice['date'] = datetime.fromtimestamp(view.intent.deadline - 1, timezone.utc).isoformat()
    assert await deliver(client, notice) == 200
    held = [] if include_date else [('web_payment_time_unverified',)]
    assert await query(scope.registry.path, 'SELECT reason FROM reconciliation_required') == held
    assert await web_balance(scope) == (3 if include_date else 0)


@pytest.mark.parametrize('legacy_echo', [False, True])
async def test_web_unknown_link_requires_independent_evidence(scope, client, monkeypatch, legacy_echo):
    async def lost_response(url):
        raise TimeoutError('synthetic payment form reply lost')

    monkeypatch.setattr(scope.web.transport, 'respond', lost_response)
    notice = await web_notice(scope)
    view = await scope.web.return_status(OWNER, notice['order_num'])
    assert view.state == 'link_unknown'
    if legacy_echo:
        notice['_param_binding'] = scope.web._signed_binding(view.intent)
    assert await deliver(client, notice) == 200
    held = [] if legacy_echo else [('web_entitlement_unverified',)]
    assert await query(scope.registry.path, 'SELECT reason FROM reconciliation_required') == held
    assert await web_balance(scope) == (3 if legacy_echo else 0)


async def test_web_notice_cannot_grant_changed_package_terms(scope, client):
    notice = await web_notice(scope)
    async with aiosqlite.connect(scope.web.store.path) as db:
        await db.execute('UPDATE web_checkout_terms SET credits=99 WHERE order_num=?', (notice['order_num'],))
        await db.commit()
    assert await deliver(client, notice) == 200
    assert await query(scope.registry.path, 'SELECT reason FROM reconciliation_required') == [('web_entitlement_unverified',)]
    assert await web_balance(scope) == 0


async def test_historical_native_receipt_is_not_reapplied_or_reused(scope, client):
    original = await make_order(database, 'credit', 3)
    await database.add_credits(USER, 3, payment_order_id=original['order_id'], provider_payment_id=RECEIPT)
    web = await web_notice(scope)
    assert await deliver(client, max_notice(original)) == 200
    assert await deliver(client, web) == 200
    assert await balance() == (3, 1)
    assert await web_balance(scope) == 0
    assert await receipt_rows(scope) == [(RECEIPT, 'max', 'settled')]
    assert await query(scope.registry.path, 'SELECT reason FROM reconciliation_required') == [('receipt_reused',)]


@pytest.mark.parametrize(('changes', 'reason'), [
    ({'order_num': 'order-missing'}, 'unknown_order'),
    ({'sum': '1.00'}, 'amount_mismatch'),
    ({'currency': 'usd'}, 'currency_mismatch'),
    ({'_param_binding': 'x' * 64}, 'web_entitlement_unverified'),
    ({'date': 'bad-date'}, 'web_payment_time_unverified'),
    ({'date': '2020-01-01T12:00:00+00:00'}, 'web_entitlement_unverified'),
    ({'payment_status': 'order_canceled'}, 'provider_termination'),
])
async def test_authenticated_disputes_persist_without_rights(scope, client, changes, reason):
    data = dict(await web_notice(scope), **changes, customer_phone='fixture-phone',
                customer_email='fixture@example.invalid')
    assert await deliver(client, data) == 200
    assert await deliver(client, data) == 200
    assert await query(scope.registry.path, 'SELECT reason FROM reconciliation_required') == [(reason,)]
    assert await web_balance(scope) == 0
    assert await balance() == (0, 0)
    assert b'fixture@example.invalid' not in scope.registry.path.read_bytes()


async def test_conflicting_notifications_cannot_double_pay(scope, client):
    order = await make_order(database, 'credit', 3)
    notice = max_notice(order)
    assert await deliver(client, notice) == 200
    assert await deliver(client, dict(notice, order_id='other-payment')) == 200
    assert await deliver(client, dict(notice, payment_status='order_denied')) == 200
    assert {row[0] for row in await query(scope.registry.path, 'SELECT reason FROM reconciliation_required')} == {
        'another_receipt', 'contradictory_status',
    }
    assert await balance() == (3, 1)


async def test_manual_recovery_and_webhook_share_the_receipt_fence(scope, client, monkeypatch):
    monkeypatch.setattr(payment_recovery, 'RECOVERY_NUMBER', 'test-operator')
    monkeypatch.setattr(payment_recovery, 'PROVIDER_PAYMENT_ID', RECEIPT)
    monkeypatch.setattr(payment_recovery, 'PHOTO_ORDER_ID', 'photo-test-recovery')
    monkeypatch.setattr(payment_recovery, 'EMAIL_DIGEST', sha256(b'fixture@example.invalid').hexdigest())
    order = await make_order(database, 'credit', 3)

    async def recover(authority):
        with pytest.raises(payment_recovery.RecoveryUnavailable):
            await payment_recovery.claim_photo_recovery(
                USER, 'test-operator', 'fixture@example.invalid', payment_authority=authority,
            )

    await asyncio.gather(recover(scope), deliver(client, max_notice(order)))
    await recover(None)
    assert await query(scope.max_path, 'SELECT * FROM payment_recoveries') == []
    assert await balance() in ((0, 0), (3, 1))
    assert len(await receipt_rows(scope)) == 1
    reasons = {row[0] for row in await query(scope.registry.path, 'SELECT reason FROM reconciliation_required')}
    assert 'manual_recovery_required' in reasons
    assert reasons <= {'manual_recovery_required', 'contradictory_notice'}
    assert await web_balance(scope) == 0


async def test_two_channels_racing_for_one_receipt(scope, client):
    max_data = max_notice(await make_order(database, 'credit', 3))
    web_data = await web_notice(scope)
    assert await asyncio.gather(deliver(client, max_data), deliver(client, web_data)) == [200, 200]
    assert (await balance())[0] + await web_balance(scope) in (0, 3)
    assert len(await receipt_rows(scope)) == 1
    assert await query(scope.registry.path, 'SELECT 1 FROM reconciliation_required')


async def test_cancellation_before_success_is_held(scope, client):
    data = await web_notice(scope)
    assert await deliver(client, dict(data, payment_status='order_canceled')) == 200
    assert await deliver(client, data) == 200
    assert await receipt_rows(scope) == [(RECEIPT, 'web', 'reconciliation_required')]
    assert await web_balance(scope) == 0


async def test_503_before_first_commit_can_be_replayed(scope, client):
    data = max_notice(await make_order(database, 'credit', 3))
    checkpoint = scope.registry.checkpoint
    retained = checkpoint.with_name('retained.sqlite3')
    checkpoint.rename(retained)
    assert await deliver(client, data) == 503
    assert await receipt_rows(scope) == []
    assert await balance() == (0, 0)
    assert not checkpoint.exists()
    retained.rename(checkpoint)
    assert await deliver(client, data) == 200
    assert await balance() == (3, 1)



def copy_snapshot(source, destination):
    with sqlite3.connect(source) as source_db, sqlite3.connect(destination) as backup:
        source_db.backup(backup)


async def test_missing_corrupt_and_stale_registry_fail_closed(scope, client, tmp_path):
    notice = max_notice(await make_order(database, 'credit', 3))
    path = scope.registry.path
    snapshot = tmp_path / 'old.sqlite3'
    latest = tmp_path / 'latest.sqlite3'
    copy_snapshot(path, snapshot)
    assert await deliver(client, notice) == 200
    copy_snapshot(path, latest)
    for problem in ('missing', 'corrupt', 'stale'):
        if problem == 'missing':
            path.unlink()
        elif problem == 'corrupt':
            path.write_bytes(b'not a database')
        else:
            shutil.copyfile(snapshot, path)
        assert await deliver(client, notice) == 503
        if problem == 'missing':
            assert not path.exists()
            path.touch(mode=0o600)
        assert await balance() == (3, 1)
        shutil.copyfile(latest, path)
        assert await deliver(client, notice) == 200
    assert await receipt_rows(scope) == [(RECEIPT, 'max', 'settled')]


PROCESS = """
import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from multidict import CIMultiDict

import database
from payment_receipts.settlement import SyntheticSettlement
from prodamus import sign_payload
from webhook import create_webhook_app

root, payload, gate, stage, channel = sys.argv[1:]
SECRET = 'synthetic-prodamus-key'
NOW = 1795000040

class Body:
    def __init__(self, value):
        self.data = value

    async def iter_chunked(self, size):
        yield self.data

async def main():
    scope = SyntheticSettlement(Path(root), SECRET, clock=lambda: NOW)
    notice = json.loads(Path(payload).read_text())
    content = json.dumps(notice).encode()
    request = SimpleNamespace(
        headers=CIMultiDict({'Content-Type': 'application/json', 'Sign': sign_payload(notice, SECRET)}),
        content_length=len(content), content=Body(content),
    )
    if stage == 'before_record':
        async def fail(*args, **kwargs):
            os._exit(73)
        scope.registry.accept = fail
    if stage == 'after_record':
        original = scope.registry.accept
        async def fail(*args, **kwargs):
            await original(*args, **kwargs)
            os._exit(73)
        scope.registry.accept = fail
    if stage == 'during_target':
        original = (database.increment_purchases if channel == 'max'
                    else scope.ledger._remember)
        async def fail(*args, **kwargs):
            await original(*args, **kwargs)
            os._exit(73)
        if channel == 'max':
            database.increment_purchases = fail
        else:
            scope.ledger._remember = fail
    if stage == 'after_target':
        async def fail(*args, **kwargs):
            os._exit(73)
        scope.registry.finish = fail
    if stage == 'before_ack':
        original = scope.receive
        async def fail(*args, **kwargs):
            await original(*args, **kwargs)
            os._exit(73)
        scope.receive = fail

    app = create_webhook_app(None, synthetic_settlement=scope)
    handler = next(route.handler for route in app.router.routes() if route.method == 'POST')
    print('ready', flush=True)
    while not Path(gate).exists():
        await asyncio.sleep(.02)
    print((await handler(request)).status, flush=True)

asyncio.run(main())
"""


async def subprocess_deliver(scope, tmp_path, notice, stages, *, channel='max'):
    gate = tmp_path / 'fixture-start'
    payload = tmp_path / 'synthetic-notice.json'
    payload.write_text(json.dumps(notice))
    processes = []
    try:
        for stage in stages:
            processes.append(await asyncio.create_subprocess_exec(
                sys.executable, '-c', PROCESS, str(scope.root), str(payload), str(gate), stage, channel,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=Path(__file__).resolve().parent.parent,
            ))
        assert await asyncio.gather(*(child.stdout.readline() for child in processes)) == [b'ready\n'] * len(stages)
        gate.touch()
        outputs = await asyncio.gather(*(child.communicate() for child in processes))
        return [(child.returncode, *output) for child, output in zip(processes, outputs)]
    finally:
        for child in processes:
            if child.returncode is None:
                child.kill()
                await child.wait()


@pytest.mark.parametrize('channel', ['max', 'web'])
async def test_multiple_processes_use_one_grant(scope, tmp_path, channel):
    notice = (max_notice(await make_order(database, 'credit', 3)) if channel == 'max'
              else await web_notice(scope))
    assert await subprocess_deliver(scope, tmp_path, notice, ('normal', 'normal'), channel=channel) == [
        (0, b'200\n', b''), (0, b'200\n', b''),
    ]
    assert await receipt_rows(scope) == [(RECEIPT, channel, 'settled')]
    assert await balance() == ((3, 1) if channel == 'max' else (0, 0))
    assert await web_balance(scope) == (3 if channel == 'web' else 0)


@pytest.mark.parametrize('channel', ['max', 'web'])
@pytest.mark.parametrize(('stage', 'expected_state', 'credited'), [
    ('before_record', None, False),
    ('after_record', 'received', False),
    ('during_target', 'settlement_pending', False),
    ('after_target', 'settlement_pending', True),
    ('before_ack', 'settled', True),
])
async def test_abrupt_exit_is_restart_safe(scope, tmp_path, channel, stage, expected_state, credited):
    notice = (max_notice(await make_order(database, 'credit', 3)) if channel == 'max'
              else await web_notice(scope))
    assert await subprocess_deliver(scope, tmp_path, notice, (stage,), channel=channel) == [(73, b'', b'')]
    assert await receipt_rows(scope) == ([(RECEIPT, channel, expected_state)] if expected_state else [])
    assert await balance() == ((3, 1) if credited and channel == 'max' else (0, 0))
    assert await web_balance(scope) == (3 if credited and channel == 'web' else 0)
    restarted = SyntheticSettlement(scope.root, SECRET, clock=clock, web_links=False)
    await restarted.recover_pending()
    async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=restarted))) as client:
        for _ in range(2):
            assert await deliver(client, notice) == 200
    assert await receipt_rows(scope) == [(RECEIPT, channel, 'settled')]
    assert await balance() == ((3, 1) if channel == 'max' else (0, 0))
    assert await web_balance(scope) == (3 if channel == 'web' else 0)


@pytest.mark.parametrize('channel', ['max', 'web'])
@pytest.mark.parametrize('credited', [False, True])
async def test_dispute_after_interruption_checks_target_without_reapplying(scope, tmp_path, client, channel, credited):
    notice = (max_notice(await make_order(database, 'credit', 3)) if channel == 'max'
              else await web_notice(scope))
    stage = 'after_target' if credited else 'during_target'
    assert await subprocess_deliver(scope, tmp_path, notice, (stage,), channel=channel) == [(73, b'', b'')]
    assert await deliver(client, dict(notice, payment_status='order_denied')) == 200
    await scope.recover_pending()
    assert await receipt_rows(scope) == [(RECEIPT, channel, 'settled' if credited else 'reconciliation_required')]
    assert await balance() == ((3, 1) if channel == 'max' and credited else (0, 0))
    assert await web_balance(scope) == (3 if channel == 'web' and credited else 0)
