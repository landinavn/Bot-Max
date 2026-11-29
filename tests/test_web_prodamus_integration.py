"""Wire protocol, cross-channel ownership and crash recovery with local fixtures."""

import asyncio
from contextlib import closing
from dataclasses import replace
import json
import multiprocessing
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlencode
from uuid import uuid4

import pytest

import database
import ded_moroz_sales
import promo1111
from payment_receipts.history import dry_run
from payment_receipts.max_rehearsal import SyntheticMAX, purchase_for as max_purchase
from payment_receipts.protocol import MockTransport, MOCK_LINK, MOCK_PAYFORM, rubles
from payment_receipts.registry import RegistryUnavailable
from prodamus import flatten_fields, sign_link_payload
from web.fixtures.account_server import make_preview
from web_api.config import APISettings
from web_api.commerce import payment as old_payment
from test_web_account_data import client, error, login
from test_web_postcard_commerce import positive_terms, package, balance

HOOK = '/api/v1/hooks/prodamus/test-shop'
COMMERCE = '/api/v1/commerce'


class Clock:
    def __init__(self):
        self.value = int(time.time())

    def __call__(self):
        return self.value


@pytest.fixture
async def app(tmp_path):
    return await make_preview(tmp_path, prodamus_mock=True)


async def ordered(app, c, package_code='one'):
    owner, headers = await login(c, app, 'empty@example.test')
    await positive_terms(c, headers)
    order = await package(c, headers, package_code)
    pay = app.state.commerce.payment
    return owner, headers, order, await pay.invoice(order['id'])


async def notify(c, adapter, body, *, path=HOOK, signature=None):
    return await c.post(path, headers={'Sign': signature or adapter.merchant.sign_fixture(body)}, json=body)


async def status(c, order):
    reply = await c.get(COMMERCE + '/checkout/' + order['id'])
    assert reply.status_code == 200, reply.text
    return reply.json()['state']


async def test_outbound_snapshot_signature_and_read_only_return(tmp_path):
    calls = []
    async def send(req):
        calls.append(req)
        return 200, json.dumps({'payment_link': MOCK_LINK})
    app = await make_preview(tmp_path, prodamus_mock=True, payment_transport=MockTransport(send))
    async with client(app) as c, client(app) as other:
        owner, headers = await login(c, app, 'empty@example.test')
        await login(other, app, 'guest@example.test')
        await positive_terms(c, headers)
        key = str(uuid4())
        a, b = await asyncio.gather(package(c, headers, 'three', key), package(c, headers, 'three', key))
        assert a['id'] == b['id'] and len(calls) == 1
        req = calls[0]
        assert req.endpoint == MOCK_PAYFORM and req.idempotency_key == 'web-link:' + a['id']
        assert req.fields['order_id'] == 'web-' + a['id']
        assert req.fields['products'][0]['price'] == '199.00'
        assert req.fields['products'][0]['sku'] == 'TEST-postcards-1-three'
        assert req.fields['callbackType'] == 'json' and req.fields['demo_mode'] == '1'
        assert 'return=success' in req.fields['urlSuccess'] and 'return=cancel' in req.fields['urlReturn']
        adapter = app.state.commerce.payment
        signature = sign_link_payload({k:v for k,v in req.fields.items() if k != 'sign'},adapter.merchant._link_key)
        assert req.fields['sign'] == signature and '%5B0%5D' in req.url
        assert all(value not in repr(req.fields) for value in (owner, 'empty@example.test', str(8201)))
        assert MOCK_LINK not in json.dumps(a)
        assert await status(c, a) == 'pending'
        assert await balance(app, owner) == 0
        error(await other.get(COMMERCE + '/checkout/' + a['id']), 404, 'not_found')
        body = adapter.fixture_notice(await adapter.invoice(a['id']))
        anonymous = await notify(other, adapter, body)
        assert anonymous.status_code == 200
        assert await status(c, a) == 'paid' and await balance(app, owner) == 3
        replay = await notify(c, adapter, {**body, 'attempt': '3'})
        assert replay.status_code == 200 and await balance(app, owner) == 3


@pytest.mark.parametrize(('change', 'expected'), [
    ('amount','purchase_mismatch'), ('currency','purchase_mismatch'), ('owner','purchase_mismatch'),
    ('products','purchase_mismatch'), ('sku','purchase_mismatch'), ('missing_sku','purchase_mismatch'),
    ('date','payment_time_unverified'),
])
async def test_verified_mismatch_holds_without_settlement(app, change, expected):
    async with client(app) as c:
        owner, _, order, invoice = await ordered(app, c)
        adapter = app.state.commerce.payment
        data = adapter.fixture_notice(invoice)
        if change == 'amount':
            data['sum'] = '1.00'
        elif change == 'currency':
            data['currency'] = 'usd'
        elif change == 'owner':
            data['_param_binding'] = '0' * 64
        elif change == 'products':
            data['products'][0]['quantity'] = '3'
        elif change == 'sku':
            data['products'][0]['sku'] = 'other'
        elif change == 'missing_sku':
            del data['products'][0]['sku']
        else:
            del data['date']
        response = await notify(c, adapter, data)
        assert response.status_code == 200, response.text
        assert await status(c, order) == 'reconciliation_required'
        assert await balance(app, owner) == 0
        [row] = await adapter.registry.read_order('web',data['order_num'])
        assert row['reason'] == expected


async def test_unknown_signed_payment_reserves_receipt_before_any_reassignment(app):
    async with client(app) as c:
        owner, _, order, invoice = await ordered(app, c)
        adapter = app.state.commerce.payment
        notice = adapter.fixture_notice(invoice)
        unknown = {**notice, 'order_num': 'web-unknown-checkout'}
        assert (await notify(c, adapter, unknown)).status_code == 200
        [receipt] = await adapter.registry.read_order('web', unknown['order_num'])
        assert (receipt['state'], receipt['reason']) == ('reconciliation_required', 'unknown_checkout')
        assert (await notify(c, adapter, notice)).status_code == 200
        assert await status(c, order) == 'reconciliation_required'
        assert await balance(app, owner) == 0


async def test_boundary_signatures_forms_limits_and_unknown_merchant(app):
    async with client(app) as c:
        owner, _, order, invoice = await ordered(app, c)
        adapter = app.state.commerce.payment
        body = adapter.fixture_notice(invoice)
        signature = adapter.merchant.sign_fixture(body)
        error(await notify(c, adapter, body, signature='0'*64),403,'invalid_payment_signature')
        error(await notify(c, adapter, body, path='/api/v1/hooks/prodamus/other'),404,'not_found')
        error(await notify(c, adapter, {**body,'domain':'outside.invalid'}),403,'invalid_payment_signature')
        error(await notify(c, adapter, {**body,'is_test':'0'}),400,'invalid_payment_notice')
        error(await c.post(HOOK, headers=[('Sign',signature),('Sign',signature)],json=body),403,'invalid_payment_signature')
        error(await c.post(HOOK,headers={'Sign':signature,'Content-Type':'text/plain'},content=b'test'),415,'unsupported_payment_content')
        error(await c.post(HOOK,headers={'Sign':signature,'Content-Type':'application/json'},
                           content=b'{"order_id":"x","order_id":"y"}'),400,'invalid_payment_notice')
        error(await c.post(HOOK,headers={'Sign':signature,'Content-Type':'application/json'},
                           content=b' '*32769),413,'body_too_large')
        flat = urlencode(flatten_fields(body))
        form = {'Sign':signature,'Content-Type':'application/x-www-form-urlencoded'}
        error(await c.post(HOOK,headers=form,content=flat+'&order_id=duplicate'),400,'invalid_payment_notice')
        assert await balance(app, owner) == 0
        assert (await c.post(HOOK,headers=form,content=flat)).status_code == 200
        assert await status(c, order) == 'paid'


async def test_late_delivery_uses_immutable_price_and_late_payment_holds(tmp_path, monkeypatch):
    clock = Clock()
    app = await make_preview(tmp_path, prodamus_mock=True, clock=clock)
    async with client(app) as c:
        owner, headers, first, invoice = await ordered(app, c, 'three')
        second = await package(c, headers, 'one')
        current_second = await app.state.commerce.payment.invoice(second['id'])
        adapter = app.state.commerce.payment
        amount = old_payment.PACKAGES['three']
        monkeypatch.setattr(old_payment, 'PACKAGES',{**old_payment.PACKAGES,'three':replace(amount, amount_kopecks=77700)})
        timely = adapter.fixture_notice(invoice, paid_at=invoice['deadline']-5)
        too_late = adapter.fixture_notice(current_second,paid_at=current_second['expires']+100)
        clock.value = current_second['expires']+200
        assert await status(c, first) == 'expired'
        assert await balance(app, owner) == 0
        assert (await notify(c, adapter, timely)).status_code == 200
        assert await status(c, first) == 'late_confirmed'
        assert await balance(app, owner) == 3
        assert (await notify(c, adapter, too_late)).status_code == 200
        assert await status(c, second) == 'reconciliation_required'
        [history] = await adapter.registry.read_order('web',too_late['order_num'])
        assert history['paid_at'] == current_second['expires']+100 and history['reason'] == 'paid_after_expiry'
        assert await balance(app, owner) == 3


async def test_unknown_link_outcome_does_not_retry_and_notice_can_settle(tmp_path):
    calls = []
    async def lost(req):
        calls.append(req)
        raise TimeoutError
    app = await make_preview(tmp_path, prodamus_mock=True, payment_transport=MockTransport(lost))
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        key = str(uuid4())
        order = await package(c, headers, key=key)
        assert order['state'] == 'link_unknown'
        assert (await package(c, headers, key=key))['id'] == order['id'] and len(calls) == 1
        assert await status(c, order) == 'link_unknown'
        assert await balance(app, owner) == 0
        adapter = app.state.commerce.payment
        doc = adapter.fixture_notice(await adapter.invoice(order['id']))
        assert (await notify(c, adapter, doc)).status_code == 200
        assert await status(c, order) == 'paid'


@pytest.mark.parametrize('point',['after_claim','after_grant'])
async def test_restart_recovers_once_after_claim_and_after_grant(app, tmp_path, monkeypatch, point):
    async with client(app) as c:
        owner, _, order, invoice = await ordered(app, c)
        adapter = app.state.commerce.payment
        grant = adapter.ledger.grant
        async def crash(*args, **kwargs):
            if point == 'after_grant':
                await grant(*args, **kwargs)
            raise sqlite3.OperationalError('synthetic SQLite fault')
        monkeypatch.setattr(adapter.ledger, 'grant', crash)
        event = adapter.fixture_notice(invoice)
        error(await notify(c, adapter, event),503,'receipt_store_unavailable')
        assert await balance(app, owner) == (1 if point == 'after_grant' else 0)
        [pending] = await adapter.registry.read_order('web',event['order_num'])
        assert pending['state'] == 'settlement_pending'
    restored = await make_preview(tmp_path, prodamus_mock=True)
    async with client(restored) as c:
        await login(c, restored, 'empty@example.test')
        assert await status(c, order) == 'paid'
        assert await balance(restored, owner) == 1
        assert (await notify(c,restored.state.commerce.payment,event)).status_code == 200
        assert await balance(restored, owner) == 1


async def test_contradictory_events_and_second_receipt_do_not_reverse_or_double(app):
    async with client(app) as c:
        owner, headers, order, invoice = await ordered(app,c)
        adapter = app.state.commerce.payment
        first = adapter.fixture_notice(invoice)
        assert (await notify(c,adapter,first)).status_code == 200
        assert (await notify(c,adapter,{**first,'payment_status':'order_canceled'})).status_code == 200
        assert (await notify(c,adapter,{**first,'order_id':'FIXTURE-SECOND-RECEIPT'})).status_code == 200
        assert await status(c,order) == 'reconciliation_required'
        assert await balance(app,owner) == 1
        second = await package(c,headers)
        assert (await notify(c,adapter,{**adapter.fixture_notice(await adapter.invoice(second['id'])),
                                        'payment_status':'order_denied'})).status_code == 200
        assert await status(c,second) == 'cancelled'
        assert (await notify(c,adapter,adapter.fixture_notice(await adapter.invoice(second['id'])))).status_code == 200
        assert await status(c,second) == 'reconciliation_required'
        assert await balance(app,owner) == 1


async def test_sqlite_lock_and_sticky_anchor_fail_closed(app,tmp_path):
    async with client(app) as c:
        owner, _, order, invoice = await ordered(app,c)
        adapter = app.state.commerce.payment
        event = adapter.fixture_notice(invoice)
        with closing(sqlite3.connect(adapter.registry.path)) as locked:
            locked.execute('BEGIN IMMEDIATE')
            error(await notify(c,adapter,event),503,'receipt_store_unavailable')
        assert await balance(app,owner)==0
        assert (await notify(c,adapter,event)).status_code==200
        assert await status(c,order)=='paid'
    with pytest.raises(ValueError,match='legacy fallback'):
        await make_preview(tmp_path)
    adapter.registry.path.rename(adapter.registry.path.with_suffix('.detached'))
    with pytest.raises(RegistryUnavailable):
        await make_preview(tmp_path,prodamus_mock=True)


async def test_default_flags_do_not_expose_new_webhook_or_live_simulator(tmp_path):
    default = await make_preview(tmp_path)
    assert HOOK not in default.openapi()['paths']
    async with client(default) as c:
        error(await c.post(HOOK,headers={'Origin':default.state.settings.origin},json={}),404,'not_found')
    prod = APISettings(tmp_path/'accounts.sqlite3',b'x'*32)
    from web_api.app import create_app

    class NeverSender:
        async def send(self, *args, **kwargs):
            pytest.fail('This test must never send real mail')

    production = create_app(prod,sender=NeverSender())
    assert '/__account-test/payments/{identifier}' not in {getattr(r,'path',None) for r in production.routes}
    with pytest.raises(ValueError,match='loopback TEST'):
        replace(prod,web_prodamus_enabled=True,payment_receipt_enforcement=True)


async def max_adapter(adapter):
    maximum = SyntheticMAX(adapter.registry,adapter.merchant)
    await maximum.initialize()
    return maximum


def seed_order(maximum, product, user=8201, **override):
    options = {
        'credits': ('payment_orders','max',9900,'1 генерация (Открытка)',{'credits':1,'package_id':'package_1'}),
        'promo3': ('payment_orders','max',14900,'3 генерации',{'credits':3,'package_id':'promo_3'}),
        'promo111': ('payment_orders','max',11100,promo1111.PACKAGES['111'][2],{
            'credits':3,'package_id':'promo1111_111','promo1111_expires_at':promo1111.DEADLINE,'promo_campaign_id':'1111_2026'}),
        'promo799': ('payment_orders','max',79900,promo1111.PACKAGES['799'][2],{
            'credits':15,'package_id':'promo1111_799','promo1111_expires_at':promo1111.DEADLINE,'promo_campaign_id':'1111_2026'}),
        'photo': ('photo_orders','photo',*database.PHOTO_TARIFFS[590],{'tariff':590}),
        'audio': ('audio_orders','audio',*database.AUDIO_TARIFFS['fun'],{
            'audio_format':'fun','scenario':'test','details':'','prompt':'','tags':'','title':'TEST'}),
        'gift_audio': ('audio_orders','audio',*database.AUDIO_TARIFFS['gift'],{
            'audio_format':'gift','scenario':'test','details':'','prompt':'','tags':'','title':'TEST'}),
        'musical': ('musical_orders','music',*database.MUSICAL_TARIFFS['direct'],{'image_url':'','audio_url':'','tariff':'direct'}),
        'upsell': ('musical_orders','music',*database.MUSICAL_TARIFFS['upsell'],{'image_url':'','audio_url':'','tariff':'upsell'}),
        'cartoon': ('cartoon_orders','cartoon',*database.CARTOON_TARIFFS['short'],{'theme':'test','tariff':'short'}),
        'animation': ('animation_orders','animate',24900,database.ANIMATION_TARIFFS['one'][2],
                      {'tariff':'one','quantity':1,'package_id':'animation_one'}),
        'ded': ('ded_moroz_payments','dm',99000,ded_moroz_sales.PRODUCT,{'package_id':'ded_moroz_990'}),
        'ded_family': ('ded_moroz_payments','dm',99000,ded_moroz_sales.FAMILY_PRODUCT,
                       {'package_id':'ded_moroz_family_990','variant':'family','children_count':2}),
    }
    table, prefix, amount, name, extra = options[product]
    row = {'order_id':prefix+'_'+uuid4().hex,'user_id':user,'amount_kopecks':amount,'product_name':name,**extra,**override}
    with closing(sqlite3.connect(maximum.path)) as db, db:
        db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
    return row['order_id']


async def max_notice(maximum, identifier, receipt):
    _, row = await maximum.order(identifier)
    assert row
    purchase = max_purchase(row)
    assert purchase.amount > 0
    from datetime import datetime, timezone
    return {'domain':maximum.merchant.form_host,'payment_status':'success','is_test':'1',
            'order_id':receipt,'order_num':identifier,'currency':'rub','sum':rubles(purchase.amount),
            'products':[{'name':purchase.name,'price':rubles(purchase.amount),'quantity':'1'}],
            'date':datetime.now(timezone.utc).isoformat(), '_param_user_id':purchase.owner}


@pytest.mark.parametrize('product',['credits','promo3','promo111','promo799','photo','audio','gift_audio',
                                   'musical','upsell','cartoon','animation','ded','ded_family'])
async def test_native_max_settlement_and_idempotence(app,product):
    adapter = app.state.commerce.payment
    maximum = await max_adapter(adapter)
    identifier = seed_order(maximum, product)
    message = await max_notice(maximum,identifier, 'FIXTURE-MAX-RECEIPT')
    signature = maximum.merchant.sign_fixture(message)
    first = await maximum.receive(message,signature)
    assert first.state == 'claimed', first
    repeat = await maximum.receive(message,signature)
    assert repeat.state == 'settled', repeat
    _, row = await maximum.order(identifier)
    assert row['status'] == 'paid' and row['provider_payment_id']=='FIXTURE-MAX-RECEIPT'
    with closing(sqlite3.connect(maximum.path)) as db:
        user = db.execute('SELECT balance,total_purchases,promo_image_balance,free_animation_count FROM users WHERE user_id=8201').fetchone()
    assert user[1] == 1
    if product=='photo':
        assert row['generation_status']=='queued'
    elif product in ('ded','ded_family'):
        assert row['claimed_id']
    elif product in ('credits','promo3','promo799'):
        assert user[0] == row['credits']
    elif product=='promo111':
        assert user[2] == 3


def race_child(root, channel, body, gate, report):
    async def main():
        new = await make_preview(Path(root),prodamus_mock=True)
        adapter = new.state.commerce.payment
        maximum = SyntheticMAX(adapter.registry,adapter.merchant) if channel == 'max' else None
        await asyncio.to_thread(gate.wait,20)
        if maximum:
            await maximum.receive(body,adapter.merchant.sign_fixture(body))
        else:
            await adapter.receive_prodamus(body,adapter.merchant.sign_fixture(body))
    try:
        asyncio.run(main())
    except Exception as error:
        report.put((channel,type(error).__name__))
    else:
        report.put((channel,'ok'))


async def test_same_receipt_max_web_competition_in_separate_processes(app,tmp_path):
    async with client(app) as c:
        owner, _, order, invoice = await ordered(app,c)
        adapter = app.state.commerce.payment
        maximum = await max_adapter(adapter)
        identifier = seed_order(maximum,'credits')
        receipt = 'FIXTURE-CONTESTED'
        web = adapter.fixture_notice(invoice,receipt=receipt)
        native = await max_notice(maximum,identifier,receipt)
        ctx = multiprocessing.get_context('spawn')
        gate, report = ctx.Barrier(2), ctx.Queue()
        children = [ctx.Process(target=race_child,args=(str(tmp_path),channel,message,gate,report))
                    for channel,message in [('web',web),('max',native)]]
        for child in children:
            child.start()
        try:
            await asyncio.gather(*(asyncio.to_thread(child.join,24) for child in children))
            assert all(child.exitcode==0 for child in children)
            assert sorted(report.get(timeout=2) for _ in children)==[('max','ok'),('web','ok')]
        finally:
            for child in children:
                if child.is_alive():
                    child.terminate()
                    child.join()
            report.close()
        _, max_order = await maximum.order(identifier)
        assert await balance(app,owner) + int(max_order['status']=='paid') == 1
        if max_order['status']=='paid':
            assert await status(c,order)=='reconciliation_required'
        else:
            assert await adapter.registry.has_conflict('max',identifier)
            assert await status(c,order)=='paid'


async def test_max_after_native_commit_reconciles_without_double_credit(app,monkeypatch):
    adapter = app.state.commerce.payment
    maximum = await max_adapter(adapter)
    identifier = seed_order(maximum,'credits')
    body = await max_notice(maximum,identifier,'FIXTURE-CRASH')
    apply = maximum.apply
    async def after(*args):
        await apply(*args)
        raise sqlite3.OperationalError('synthetic crash')
    monkeypatch.setattr(maximum,'apply',after)
    with pytest.raises(sqlite3.OperationalError):
        await maximum.receive(body,maximum.merchant.sign_fixture(body))
    [before] = await adapter.registry.read_order('max',identifier)
    assert before['state']=='settlement_pending'
    await SyntheticMAX(adapter.registry,adapter.merchant).resume()
    [after] = await adapter.registry.read_order('max',identifier)
    assert after['state']=='settled'
    with closing(sqlite3.connect(maximum.path)) as db:
        assert db.execute('SELECT balance,total_purchases FROM users WHERE user_id=8201').fetchone()==(1,1)


async def test_synthetic_history_is_readonly_and_classifies_receipts(app):
    maximum = await max_adapter(app.state.commerce.payment)
    paid = {'status':'paid','paid_at':'2026-01-01 00:00:00'}
    seed_order(maximum,'credits',provider_payment_id='FIXTURE-HISTORY-OK',**paid)
    seed_order(maximum,'credits',status='paid')
    seed_order(maximum,'credits',provider_payment_id='FIXTURE-HISTORY-WRONG',**paid)
    seed_order(maximum,'credits',provider_payment_id='FIXTURE-HISTORY-PENDING')
    seed_order(maximum,'credits',provider_payment_id='FIXTURE-HISTORY-DUPLICATE',**paid)
    seed_order(maximum,'audio',provider_payment_id='FIXTURE-HISTORY-DUPLICATE',**paid)
    seed_order(maximum,'credits',payment_link='https://fixture.invalid/prepayment')
    seed_order(maximum,'ded',provider_payment_id='FIXTURE-HISTORY-NO-FULFILMENT',**paid)
    photo = seed_order(maximum,'photo',provider_payment_id='FIXTURE-HISTORY-RECOVERY',
                       generation_status='queued',**paid)
    with closing(sqlite3.connect(maximum.path)) as db, db:
        db.execute("""INSERT INTO payment_recoveries
            (provider_payment_id,order_number,user_id,photo_order_id,bonus_credits)
            VALUES ('FIXTURE-HISTORY-RECOVERY','FIXTURE-ORDER',8201,?,1)""",(photo,))
        db.execute("""INSERT INTO payment_recoveries
            (provider_payment_id,order_number,user_id,photo_order_id,bonus_credits)
            VALUES ('FIXTURE-HISTORY-ORPHAN','FIXTURE-ORPHAN',8202,'FIXTURE-MISSING',1)""")
    before = maximum.path.read_bytes()
    found = await dry_run(maximum,verified_amounts={'FIXTURE-HISTORY-WRONG':(1,'RUB')})
    assert found['counts']=={'historical_candidate':2,'missing_receipt':1,'duplicate':2,'ambiguous':1,
        'linked_recovery':1,'amount_mismatch':1,'settlement_incomplete':2,'unconfirmed':1}
    assert maximum.path.read_bytes()==before
    assert not await maximum.registry.pending('max')
