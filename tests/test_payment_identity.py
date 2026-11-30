"""Synthetic coverage for the detached MAX/Web identity contract."""

from dataclasses import replace
from urllib.parse import urlencode
from uuid import UUID

import aiosqlite
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
import pytest

import black_friday
import ded_moroz_sales
import promo1111
from payment_identity import PaymentIdentifier, ProdamusForm
from payment_identity_http import identify_request
from payment_identity_store import SqliteOrderSource, WebOrderStore
from prodamus import PACKAGES, flatten_fields, sign_payload
from test_sales_stats import make_order


OWNER = '32d44b3c-aef0-4b05-bf75-15123381c27d'
FORM = ProdamusForm('fixture-merchant', 'checkout.fixture.invalid', 'fixture-secret')
CREDIT = 'max-101-fixture'


class History:
    bindings = ()

    async def bindings_for(self, reference, order_num):
        return tuple(
            binding for binding in self.bindings
            if binding.reference.merchant_id == reference.merchant_id
            and (binding.reference == reference or binding.order_num == order_num)
        )


@pytest.fixture
async def inputs(credit_db, tmp_path):
    store = WebOrderStore(tmp_path / 'web orders.sqlite3')
    await store.install()
    web_order = await store.create(
        OWNER, product='postcards', sku='postcards-3', offer_version='catalog-1',
        amount_kopecks=19900, currency='RUB', product_name='Пакет открыток · 3',
    )
    history = History()
    identifier = PaymentIdentifier(FORM, SqliteOrderSource(credit_db.DATABASE_PATH, store), history)
    return store, web_order, identifier, history


def receipt(order_num, amount, title, *, sku=None, payment_id='provider-receipt-17'):
    rubles = f'{amount // 100}.{amount % 100:02d}'
    product = {'name': title, 'price': rubles, 'quantity': '1'}
    if sku is not None:
        product['sku'] = sku
    return {'order_num': order_num, 'order_id': payment_id, 'payment_status': 'success',
            'sum': rubles, 'products': [product]}


def web_receipt(order):
    return dict(receipt(order.order_num, order.amount_kopecks, order.product_name, sku=order.sku),
                domain=FORM.hostname, currency='rub')


async def identify(identifier, data):
    return await identifier.identify(data, sign_payload(data, FORM.secret))


async def test_same_amount_is_resolved_from_saved_orders_only(inputs, credit_db):
    store, web_order, identifier, _ = inputs
    await credit_db.create_payment_order(CREDIT, 101, 3, 19900, PACKAGES[3][1])
    animation = await credit_db.create_animation_order(102, 'one')
    assert animation['amount_kopecks'] == web_order.amount_kopecks
    cases = (
        (receipt(CREDIT, 19900, PACKAGES[3][1]), 'max', 'credits', '101'),
        (receipt(animation['order_id'], 19900, animation['product_name']), 'max', 'animation', '102'),
        (web_receipt(web_order), 'web', 'postcards', OWNER),
    )
    for data, channel, product, owner in cases:
        decision = await identify(identifier, data)
        assert decision.outcome == 'identified'
        assert (decision.order.channel, decision.order.product, decision.order.owner) == (channel, product, owner)
        assert decision.evidence.order_num == data['order_num']
        assert decision.evidence.reference.provider_payment_id == data['order_id']
    assert await WebOrderStore(store.path).get(web_order.order_num) == web_order
    assert UUID(web_order.order_num.removeprefix('web-')).version == 4
    assert (await credit_db.get_payment_order(CREDIT))['status'] == 'pending'
    assert await credit_db.get_user(101) is None
    assert await credit_db.get_user(102) is None


@pytest.mark.parametrize('collision', ['web_max', 'two_max_tables'])
async def test_collision_is_held_even_when_claimed_channel_matches(inputs, credit_db, collision):
    _, order, identifier, _ = inputs
    if collision == 'two_max_tables':
        musical = await make_order(credit_db, 'musical', 'direct')
        order_num = musical['order_id']
    else:
        order_num = order.order_num
    await credit_db.create_payment_order(order_num, 101, 3, 19900, PACKAGES[3][1])
    data = dict(receipt(order_num, 19900, PACKAGES[3][1]), channel='max')
    decision = await identify(identifier, data)
    assert (decision.outcome, decision.reason, decision.order) == (
        'reconciliation_required', 'ambiguous_order', None,
    )


@pytest.mark.parametrize(('field', 'value', 'reason'), [
    ('channel', 'max', 'channel_mismatch'),
    ('_param_channel', 'max', 'channel_mismatch'),
    ('owner', 'other-owner', 'owner_mismatch'),
    ('_param_user_id', '101', 'owner_mismatch'),
    ('customer_extra', '{"user_id":101}', 'owner_mismatch'),
    ('customer_extra', '{"channel":"max"}', 'channel_mismatch'),
    ('_param_offer_version', 'different-version', 'offer_version_mismatch'),
    ('sum', '99.00', 'amount_mismatch'),
    ('amount', '99.00', 'amount_mismatch'),
    ('currency', 'usd', 'currency_mismatch'),
    ('domain', 'other.fixture.invalid', 'form_mismatch'),
])
async def test_signed_but_contradictory_web_fields_are_held(inputs, field, value, reason):
    _, order, identifier, _ = inputs
    data = web_receipt(order)
    data[field] = value
    decision = await identify(identifier, data)
    assert (decision.outcome, decision.reason, decision.order) == ('reconciliation_required', reason, None)


@pytest.mark.parametrize(('field', 'reason'), [
    ('sku', 'sku_mismatch'), ('name', 'product_mismatch'), ('sum', 'product_mismatch'),
])
async def test_wrong_product_line_is_held(inputs, field, reason):
    _, order, identifier, _ = inputs
    data = web_receipt(order)
    data['products'][0][field] = '1.00' if field == 'sum' else 'unknown'
    decision = await identify(identifier, data)
    assert (decision.outcome, decision.reason) == ('reconciliation_required', reason)


@pytest.mark.parametrize(('field', 'reason'), [
    ('sum', 'amount_mismatch'), ('products', 'product_mismatch'),
])
async def test_missing_web_evidence_is_held(inputs, field, reason):
    _, order, identifier, _ = inputs
    data = web_receipt(order)
    data.pop(field)
    decision = await identify(identifier, data)
    assert (decision.outcome, decision.reason) == ('reconciliation_required', reason)


async def test_web_order_identifies_without_provider_echo_fields(inputs):
    _, order, identifier, _ = inputs
    data = receipt(order.order_num, order.amount_kopecks, order.product_name)
    decision = await identify(identifier, data)
    assert (decision.outcome, decision.order) == ('identified', order)


async def test_unknown_or_swapped_identifiers_and_invalid_signature(inputs):
    _, order, identifier, _ = inputs
    data = web_receipt(order)
    assert (await identifier.identify(data, 'a' * 64)).outcome == 'rejected'
    fake = dict(data, order_num='web-87afae15-fe37-43b0-887b-721892e35c29', channel='web')
    assert (await identify(identifier, fake)).reason == 'unknown_order'
    swapped = dict(data, order_num=data['order_id'], order_id=data['order_num'])
    assert (await identify(identifier, swapped)).reason == 'unknown_order'
    assert (await identify(identifier, {key: value for key, value in data.items() if key != 'order_num'})).reason == (
        'invalid_identifiers'
    )


async def test_replays_and_conflicts_with_registry_evidence(inputs, credit_db):
    _, order, identifier, history = inputs
    data = web_receipt(order)
    first = await identify(identifier, data)
    assert first.outcome == 'identified'
    history.bindings = (first.evidence,)
    replay = await identify(identifier, dict(data, attempt='3', customer_email='ignored@example.invalid'))
    assert replay.outcome == 'duplicate' and replay.evidence == first.evidence
    assert (await identify(identifier, dict(data, order_id='second-receipt'))).reason == 'another_receipt'
    assert (await identify(identifier, dict(data, payment_status='order_denied'))).reason == 'contradictory_status'
    history.bindings = (replace(first.evidence, order_snapshot='older-snapshot'),)
    assert (await identify(identifier, data)).reason == 'order_snapshot_changed'
    history.bindings = (replace(first.evidence, status='order_canceled'),)
    assert (await identify(identifier, dict(data, order_id='second-receipt'))).reason == 'contradictory_status'
    history.bindings = (first.evidence,)
    await credit_db.create_payment_order(CREDIT, 101, 3, 19900, PACKAGES[3][1])
    reused = receipt(CREDIT, 19900, PACKAGES[3][1], payment_id=data['order_id'])
    assert (await identify(identifier, reused)).reason == 'receipt_reused'
    assert (await credit_db.get_payment_order(CREDIT))['status'] == 'pending'


async def test_conflicting_native_order_state_is_held(inputs, credit_db):
    _, _, identifier, _ = inputs
    await credit_db.create_payment_order(CREDIT, 101, 3, 19900, PACKAGES[3][1])
    data = receipt(CREDIT, 19900, PACKAGES[3][1])
    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        await db.execute('UPDATE payment_orders SET provider_payment_id=? WHERE order_id=?',
                         (data['order_id'], CREDIT))
        await db.commit()
    result = await identify(identifier, data)
    assert (result.outcome, result.reason) == ('reconciliation_required', 'legacy_receipt_unverified')


async def test_historical_max_receipt_cannot_be_assigned_to_web(inputs, credit_db):
    _, order, identifier, _ = inputs
    await credit_db.create_payment_order(CREDIT, 101, 3, 19900, PACKAGES[3][1])
    balance_data = web_receipt(order)
    reference = balance_data['order_id']
    await credit_db.add_credits(101, 3, payment_order_id=CREDIT, provider_payment_id=reference)
    assert (await identify(identifier, balance_data)).reason == 'receipt_reused'
    exact = receipt(CREDIT, 19900, PACKAGES[3][1], payment_id=reference)
    assert (await identify(identifier, exact)).outcome == 'duplicate'
    assert (await identify(identifier, dict(exact, order_id='new-id'))).reason == 'another_receipt'
    assert (await credit_db.get_user(101))['balance'] == 3


@pytest.mark.parametrize(('kind', 'tariff', 'historical'), [
    ('photo', 590, (59000, 'Фотосессия Попробовать')),
    ('photo', 990, (99000, 'Фотосессия Стандарт')),
    ('photo', 1490, (149000, 'Фотосессия Премиум')),
    ('audio', 'fun', (19900, 'Песня по фану')),
    ('audio', 'gift', (39200, 'Песня в подарок (Скидка 20%)')),
    ('audio', 'gift', (49000, 'Песня в подарок')),
    ('musical', 'direct', None), ('musical', 'upsell', None),
    ('cartoon', 'short', (59000, 'Мульт-открытка (10-15 сек)')),
    ('cartoon', 'long', None),
    ('animation', 'three', None),
    ('ded_moroz', 'single', None), ('ded_moroz', 'family', None),
])
async def test_existing_max_families_without_optional_fields(inputs, credit_db, monkeypatch, kind, tariff, historical):
    _, _, identifier, _ = inputs
    if kind == 'animation':
        saved = await credit_db.create_animation_order(101, tariff)
    elif kind == 'ded_moroz':
        monkeypatch.setattr(ded_moroz_sales, 'enabled', lambda: True)
        monkeypatch.setattr(ded_moroz_sales, 'price_at', lambda: 99000)
        monkeypatch.setattr(ded_moroz_sales, 'family_price_at', lambda: 149000)
        saved = await ded_moroz_sales.checkout(101, variant=tariff, children_count=3 if tariff == 'family' else None)
    else:
        saved = await make_order(credit_db, kind, tariff)
    order_num = saved['order_id']
    amount, name = historical or (saved['amount_kopecks'], saved['product_name'])
    if historical:
        table = {'photo': 'photo_orders', 'audio': 'audio_orders', 'cartoon': 'cartoon_orders'}[kind]
        async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
            await db.execute(f'UPDATE {table} SET amount_kopecks=?,product_name=? WHERE order_id=?',
                             (amount, name, order_num))
            await db.commit()
    decision = await identify(identifier, receipt(order_num, amount, name))
    assert decision.outcome == 'identified'
    assert (decision.order.product, decision.order.offer_version, decision.order.amount_kopecks) == (
        kind, 'max-legacy', amount,
    )


async def test_legacy_promos_and_package_without_saved_sku(inputs, credit_db, monkeypatch):
    _, _, identifier, _ = inputs
    await credit_db.create_payment_order(CREDIT, 101, 3, 19900, PACKAGES[3][1])
    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        await db.execute('UPDATE payment_orders SET package_id=NULL WHERE order_id=?', (CREDIT,))
        await db.commit()
    decision = await identify(identifier, receipt(CREDIT, 19900, PACKAGES[3][1]))
    assert decision.order.sku == 'package_3'

    monkeypatch.setattr(black_friday, 'now', lambda: black_friday.END - 1)
    key = await credit_db.create_payment_order('max-101-friday', 101, 3, 19900, PACKAGES[3][1])
    saved = await credit_db.get_payment_order(key)
    assert saved['amount_kopecks'] != 19900
    assert (await identify(identifier, receipt(key, saved['amount_kopecks'], saved['product_name']))).outcome == (
        'identified'
    )
    monkeypatch.setattr(promo1111, 'now', lambda: promo1111.DEADLINE - 1)
    await promo1111.progress(101, 1, activate=True)
    saved = await promo1111.create_order(101, '111')
    decision = await identify(identifier, receipt(saved['order_id'], saved['amount_kopecks'], saved['product_name']))
    assert decision.order.sku == 'promo1111_111'


@pytest.mark.parametrize('encoding', ['json', 'urlencoded', 'multipart'])
async def test_wire_formats_identify_both_channels_equally(inputs, credit_db, encoding):
    _, order, identifier, _ = inputs
    await credit_db.create_payment_order(CREDIT, 101, 3, 19900, PACKAGES[3][1])

    async def isolated_handler(request):
        decision = await identify_request(request, identifier)
        return web.json_response([decision.outcome, decision.order.channel if decision.order else None])

    app = web.Application()
    app.router.add_post('/fixture', isolated_handler)
    async with TestClient(TestServer(app)) as client:
        for payload, channel in [(web_receipt(order), 'web'), (receipt(CREDIT, 19900, PACKAGES[3][1]), 'max')]:
            headers = CIMultiDict({'Sign': sign_payload(payload, FORM.secret)})
            if encoding == 'json':
                response = await client.post('/fixture', json=payload, headers=headers)
            elif encoding == 'urlencoded':
                headers['Content-Type'] = 'application/x-www-form-urlencoded'
                response = await client.post('/fixture', data=urlencode(flatten_fields(payload)), headers=headers)
            else:
                form = FormData(default_to_multipart=True)
                for field, value in flatten_fields(payload):
                    form.add_field(field, value)
                response = await client.post('/fixture', data=form, headers=headers)
            assert await response.json() == ['identified', channel]


@pytest.mark.parametrize(('wire', 'content_type'), [
    ('{"order_num":"one","order_num":"two"}', 'application/json'),
    ('order_num=one&order_num=two', 'application/x-www-form-urlencoded'),
    ('--broken\r\n', 'multipart/form-data; boundary=broken'),
])
async def test_malformed_wire_is_rejected_before_lookup(inputs, wire, content_type):
    _, _, identifier, _ = inputs

    async def isolated_handler(request):
        decision = await identify_request(request, identifier)
        return web.json_response([decision.outcome, decision.reason])

    app = web.Application()
    app.router.add_post('/fixture', isolated_handler)
    async with TestClient(TestServer(app)) as client:
        headers = {'Sign': 'a' * 64, 'Content-Type': content_type}
        response = await client.post('/fixture', data=wire, headers=headers)
        assert await response.json() == ['rejected', 'malformed_payload']
