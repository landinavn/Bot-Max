import asyncio
from uuid import uuid4

import pytest

import black_friday as friday
import database
from accounts import AccountRepository
from accounts.migrations import migrate
from accounts.storage import connect
from entitlements import EntitlementService, GrantSpec, VerifiedGrantEvent, VerifiedOutcome
from entitlements.errors import InsufficientRights
from payment_receipts.guard import EVENTS_DDL, digest
from prodamus import sign_payload
from shared_image_wallet import SharedImageWallet
from web_payment_checkout import CheckoutConflict
from test_web_account_data import client, error, login
from test_web_postcard_commerce import positive_terms, simulate
from test_web_postcard_upload import (
    ACCOUNT, EDITOR, WISH, action, consent_all, create, declare, image_bytes, prepared, rights, status, trial, upload, url,
)
from web.fixtures.account_server import make_preview


async def test_checkout_inside_draft_resumes_after_refresh_without_reupload_or_auto_start(tmp_path):
    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c, client(app) as other:
        owner, headers = await login(c, app, 'empty@example.test')
        _, other_headers = await login(other, app, 'guest@example.test')
        await positive_terms(c, headers)
        fresh = await create(c, headers)
        error(await c.post(f"{EDITOR}/{fresh['id']}/checkout", headers=headers,
                           json={'package':'three','idempotency_key':str(uuid4())}), 409, 'draft_incomplete')
        draft = await prepared(c, headers)
        path = f"{EDITOR}/{draft['id']}"
        review = (await c.get(path + '/review')).json()
        assert review['trial_available'] and review['available'] == 0 and review['checkout'] is None
        assert [x['amount_kopecks'] for x in review['offers']] == [9900,19900,29900,79900]
        error(await other.post(path + '/checkout', headers=other_headers,
                               json={'package':'three','idempotency_key':str(uuid4())}), 404, 'not_found')
        calls = await asyncio.gather(*(c.post(path + '/checkout', headers=headers,
                                 json={'package':'three','idempotency_key':str(uuid4())}) for _ in range(3)))
        assert all(result.status_code == 200 for result in calls)
        first = calls[0].json()
        assert all(result.json() == first for result in calls)
        assert first['draft_id'] == draft['id'] and first['draft_product'] == 'postcard'
        assert (await c.get('/api/v1/commerce/checkout/' + first['id'])).json() == first
        assert (await c.get(path + '/review')).json()['checkout'] == first
        assert (await c.get(EDITOR)).json()['latest']['id'] == draft['id']
        assert not await app.state.postcard_worker.tick()
        assert await rights(app, owner) == 0
        approved = await simulate(c, headers, first)
        assert approved.status_code == 200
        assert (await simulate(c, headers, first)).status_code == 200
        assert await rights(app, owner) == 3
        assert not await app.state.postcard_worker.tick()
        report = (await c.get(path + '/review')).json()
        assert report['checkout']['state'] == 'paid' and report['after_generation'] == 2
        assert report['draft']['photo_ready'] and report['draft']['wish_ready']
        assert (await c.get(url(draft, '/preview'))).status_code == 200
        assert (await action(c, headers, draft)).status_code == 202
        assert await app.state.postcard_worker.tick()
        done = await status(c, draft)
        assert done['state'] == 'ready' and await rights(app, owner) == 2
        work = ACCOUNT + '/works/' + done['work_id'] + '/download'
        assert (await c.get(work)).content == (await c.get(work)).content
        assert await rights(app, owner) == 2


async def test_only_settled_checkout_can_resume_expired_image_draft(tmp_path):
    from contextlib import closing
    import sqlite3

    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        paid = await prepared(c, headers)
        unpaid = await prepared(c, headers)
        for draft in (paid, unpaid):
            response = await c.post(f"{EDITOR}/{draft['id']}/checkout", headers=headers,
                                    json={'package': 'three', 'idempotency_key': str(uuid4())})
            assert response.status_code == 200, response.text
            if draft == paid:
                assert (await simulate(c, headers, response.json())).status_code == 200
        with closing(sqlite3.connect(app.state.settings.database)) as db, db:
            db.execute('UPDATE web_postcards SET expires=created-1 WHERE id IN (?,?)', (paid['id'], unpaid['id']))
        assert (await status(c, unpaid))['state'] == 'expired'
        error(await action(c, headers, unpaid), 409, 'draft_unavailable')
        assert (await status(c, paid))['state'] == 'draft'
        paid_order = (await c.get(f"{ACCOUNT}/orders/{paid['id']}")).json()
        unpaid_order = (await c.get(f"{ACCOUNT}/orders/{unpaid['id']}")).json()
        assert paid_order['state'] == 'paid' and paid_order['resume_image']
        assert unpaid_order['state'] == 'cancelled' and not unpaid_order['resume_image']
        assert (await c.get(url(paid, '/preview'))).status_code == 200
        assert (await action(c, headers, paid)).status_code == 202
        assert await app.state.postcard_worker.tick()
        assert (await status(c, paid))['state'] == 'ready'
        assert await rights(app, owner) == 2


@pytest.fixture
async def wallet(tmp_path, monkeypatch):
    path = tmp_path / 'combined.sqlite3'
    path.touch()
    monkeypatch.setattr(database, 'DATABASE_PATH', path)
    monkeypatch.setenv('BOTMAX_SHARED_IMAGE_WALLET_DB', str(path))
    await migrate(path)
    await database.init_db()
    identity = (await AccountRepository(path).create_account()).id
    async with connect(path, 3) as db:
        await db.execute('INSERT INTO users(user_id,balance,free_trial_used) VALUES(?,?,?)', (42, 0, 0))
        await db.execute('INSERT INTO account_identities(id,account_id,provider,provider_subject,verified_at) VALUES(?,?,?,?,?)',
                         (str(uuid4()), identity, 'max', '42', '2026-12-03T00:00:00Z'))
        await db.execute('''INSERT INTO account_link_operations
            (operation_id,account_id,session_id,code_mac,created_at,expires_at,max_user_id,max_claimed_at,
             max_confirmed_at,completed_at,state) VALUES (?,?,?,'fixture',1,5,42,2,3,4,'completed')''',
                         (str(uuid4()),identity,str(uuid4())))
        await db.execute('CREATE TABLE web_trial_claims(owner TEXT PRIMARY KEY,verified INTEGER NOT NULL)')
        await db.execute(EVENTS_DDL)
        await db.commit()
    return path, identity, SharedImageWallet(EntitlementService(path))


async def test_max_purchase_capacity_and_competing_max_and_web_spenders(wallet):
    path, owner, shared = wallet
    await database.add_credits(42,1)
    assert await shared.get_available(owner,'image_credit','postcard') == 1
    picked = await shared.reserve(owner,'image_credit','postcard',1,generation_ref='web-job',idempotency_key='reserve')
    assert await shared.find(owner,'web-job') == picked.id
    assert not await database.deduct_credit(42,allow_promo_images=True)
    pending = await shared.mark_uncertain(owner,picked.id,idempotency_key='hold')
    assert pending.state == 'uncertain'
    assert not await database.deduct_credit(42,allow_promo_images=True)
    await shared.release(owner,picked.id,verification=VerifiedOutcome('failed','verified-failure'),idempotency_key='release')
    assert await database.deduct_credit(42,allow_promo_images=True)
    assert await shared.get_available(owner,'image_credit','postcard') == 0
    with pytest.raises(InsufficientRights):
        await shared.reserve(owner,'image_credit','postcard',1,generation_ref='another-job',idempotency_key='new-reserve')


async def test_only_verified_web_payments_are_spendable_in_max(wallet):
    path, owner, shared = wallet
    # The fixture inserts a synthetic writer witness, not a balance copied from a second account.
    paid = VerifiedGrantEvent(owner,'synthetic','receipt-a',1000,
                              (GrantSpec('image_credit',3,('postcard','vision_board'),package_ref='web-proved'),))
    await shared.ledger.grant(paid,idempotency_key='synthetic-receipt')
    assert not await database.deduct_credit(42,allow_promo_images=True)
    async with connect(path,3) as db:
        await db.execute('INSERT INTO payment_target_events VALUES (?,?,?,?)',
                         (1, digest(('web','receipt-a')), 'synthetic-write-binding', 'synthetic-chain'))
        await db.commit()
    assert (await database.get_user(42))['shared_web_image_balance'] == 3
    assert await shared.get_available(owner,'image_credit','postcard') == 3
    assert await database.deduct_credit(42,allow_promo_images=True)
    assert await shared.get_available(owner,'image_credit','postcard') == 2
    hold = await shared.reserve(owner,'image_credit','postcard',1,generation_ref='second',idempotency_key='different')
    done = await shared.commit(owner,hold.id,verification=VerifiedOutcome('success','received-file'),idempotency_key='confirm-file')
    assert done.state == 'committed'
    assert await shared.get_available(owner,'image_credit','postcard') == 1


async def test_two_sided_link_stops_duplicate_unspent_trials(wallet):
    path, owner, shared = wallet
    async with connect(path,3) as db:
        await db.execute('INSERT INTO web_trial_claims VALUES (?,?)', (owner,1))
        await db.execute('UPDATE users SET balance=1,free_trial_used=1 WHERE user_id=42')
        await db.commit()
    event = VerifiedGrantEvent(owner,'trial_policy','web-trial',1,
                               (GrantSpec('image_credit',1,('postcard','vision_board'),bucket='trial',package_ref='trial'),))
    await shared.ledger.grant(event,idempotency_key='previous-trial')
    assert await shared.get_available(owner,'image_credit','postcard') == 1
    assert await database.deduct_credit(42,allow_promo_images=True)
    assert await shared.get_available(owner,'image_credit','postcard') == 0
    assert not await database.grant_free_trial(42)


async def test_concurrent_max_debit_and_web_reserve_share_one_credit(wallet):
    import asyncio

    _, owner, shared = wallet
    await database.add_credits(42,1)

    async def web_attempt():
        try:
            await shared.reserve(owner,'image_credit','vision_board',1,generation_ref='concurrent',idempotency_key='same')
            return True
        except InsufficientRights:
            return False

    results = await asyncio.gather(web_attempt(), database.deduct_credit(42,allow_promo_images=True))
    assert sum(results) == 1 and await shared.get_available(owner,'image_credit','postcard') == 0


async def test_trial_claim_and_grant_roll_back_together(tmp_path, monkeypatch):
    from entitlements.repository import one
    from web_api.commerce.trial import claim_trial

    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c:
        owner, _ = await login(c, app, 'empty@example.test')
    commerce = app.state.commerce
    ledger = commerce.data.ledger
    grant = ledger._grant_in

    async def interrupted(*args, **kwargs):
        await grant(*args, **kwargs)
        raise RuntimeError('interrupted before commit')

    monkeypatch.setattr(ledger,'_grant_in',interrupted)
    with pytest.raises(RuntimeError,match='interrupted'):
        await claim_trial(commerce.store, ledger, owner)
    async with connect(commerce.store.path,3,readonly=True) as db:
        assert await one(db, 'SELECT 1 FROM web_trial_claims WHERE owner=?', (owner,)) is None
    monkeypatch.setattr(ledger,'_grant_in',grant)
    await claim_trial(commerce.store, ledger, owner)
    await claim_trial(commerce.store, ledger, owner)
    assert await ledger.get_available(owner,'image_credit','postcard') == 1


async def test_vision_board_reuses_checkout_right_and_owned_artifact(tmp_path):
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True)
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        options = await c.get(EDITOR + '?product=vision_board')
        assert options.status_code == 200 and 'travel' in options.json()['themes']
        result = await c.post(EDITOR, headers=headers, json={
            'theme': 'travel', 'product': 'vision_board', 'idempotency_key': str(uuid4()),
        })
        assert result.status_code == 200, result.text
        draft = await declare(c, headers, result.json())
        await consent_all(c, headers, draft)
        assert (await upload(c, headers, draft, image_bytes())).status_code == 200
        assert (await c.post(url(draft, '/wish'), headers=headers, json={'wish': WISH})).status_code == 200
        assert (await c.get(EDITOR)).json()['latest'] is None
        await trial(c, headers)
        assert await rights(app, owner) == 1
        assert (await action(c, headers, draft)).status_code == 202
        assert await app.state.postcard_worker.tick()
        result = await status(c, draft)
        assert result['state'] == 'ready', result
        work = await c.get(f"{ACCOUNT}/works/{result['work_id']}")
        assert work.status_code == 200 and work.json()['type'] == 'vision-board'
        assert (await c.get(f"{ACCOUNT}/works/{result['work_id']}/download")).status_code == 200
        assert await rights(app, owner) == 0


@pytest.mark.parametrize('mode,amount', [('direct', 29900), ('upsell', 14900)])
async def test_music_payment_records_one_order_scoped_right(tmp_path, mode, amount):
    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c, client(app) as other:
        owner, headers = await login(c, app, 'empty@example.test')
        guest, _ = await login(other, app, 'guest@example.test')
        payment = app.state.commerce.payment
        scope = payment.scope
        draft = str(uuid4())
        source = None
        if mode == 'upsell':
            source_draft = await prepared(c, headers)
            await trial(c, headers)
            assert (await action(c, headers, source_draft)).status_code == 202
            assert await app.state.postcard_worker.tick()
            source = (await status(c, source_draft))['work_id']
            with pytest.raises(CheckoutConflict):
                await scope.web.store.save_music_draft(guest, draft, mode, source_work=source)
        assert await scope.web.store.save_music_draft(owner, draft, mode, source_work=source) == draft
        if mode == 'upsell':
            with pytest.raises(CheckoutConflict):
                await scope.web.create_music(owner, mode=mode, command=str(uuid4()), draft=draft)
            assert await scope.web.store.save_music_draft(owner, str(uuid4()), mode, source_work=source) == draft
            await scope.web.store.accept_music_review(owner, draft, scope.web.clock())
        checkout = await scope.web.create_music(owner, mode=mode, command=str(uuid4()), draft=draft)
        retry = await scope.web.create_music(owner, mode=mode, command=str(uuid4()), draft=draft)
        assert retry == checkout
        intent = checkout.intent
        order = intent.order
        assert order.amount_kopecks == amount and intent.credits == 1
        assert await scope.web.return_status(guest, order.order_num) is None
        ledger = app.state.commerce.data.ledger
        assert not await ledger.get_available(owner, 'musical_order', order.product, order_ref=order.order_num)
        notice = payment.fixture_notice(checkout)
        await scope.receive(notice, 'invalid')
        assert await payment.display(checkout) == 'pending'
        signature = sign_payload(notice, scope.form.secret)
        for _ in range(2):
            decision = await scope.receive(notice, signature)
            if await payment.display(checkout) != 'paid':
                reason = await scope.registry._run(lambda db, _: db.execute(
                    'SELECT reason FROM receipts WHERE order_num=?', (order.order_num,)).fetchone()['reason'])
                pytest.fail(f"{decision.outcome}: {decision.reason}; receipt: {reason}")
        assert await ledger.get_available(owner, 'musical_order', order.product, order_ref=order.order_num) == 1
        assert await rights(app, owner) == 0
        order_view = await c.get(ACCOUNT + '/orders/' + order.order_num[4:])
        assert order_view.status_code == 200 and order_view.json()['product'] == 'musical-postcards'
        error(await c.get('/api/v1/commerce/checkout/' + order.order_num[4:]), 404, 'not_found')


async def test_seasonal_price_uses_max_rule_and_preserves_quote_after_close(tmp_path):
    clock = [friday.END - 120]
    application = await make_preview(tmp_path, upload_enabled=True, clock=lambda: clock[0])
    async with client(application) as c:
        _, headers = await login(c, application, 'empty@example.test')
        draft = await prepared(c, headers)
        await positive_terms(c, headers)
        route = f"{EDITOR}/{draft['id']}"
        assert (await c.get(route + '/review')).json()['offers'][0]['amount_kopecks'] == friday.discount(9900)
        first = await c.post(route + '/checkout', headers=headers,
                             json={'package':'one', 'idempotency_key':str(uuid4())})
        assert first.status_code == 200 and first.json()['package']['amount_kopecks'] == friday.discount(9900)
        clock[0] = friday.END
        second = (await c.get(route + '/review')).json()
        assert second['offers'][0]['amount_kopecks'] == 9900
        assert second['checkout'] == first.json()
