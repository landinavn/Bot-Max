from uuid import uuid4

import pytest

from test_web_account_data import client, error, login
from test_web_postcard_commerce import positive_terms, simulate
from web.fixtures.account_server import make_preview

ROOT = '/api/v1/commerce/services'
PRIVACY = '/api/v1/account/privacy'


async def personal_data(c, headers):
    documents = (await c.get(PRIVACY + '/documents')).json()['documents']
    policy = next(item for item in documents if item['permission'] == 'personal_data_processing')
    challenge = await c.post(PRIVACY + '/challenge', headers=headers, json={
        'document': {key: policy[key] for key in ('id', 'version', 'sha256')},
        'permission': 'personal_data_processing', 'action': 'grant',
    })
    assert challenge.status_code == 200, challenge.text
    result = await c.post(PRIVACY + '/decision', headers=headers, json={'challenge': challenge.json()['challenge']})
    assert result.status_code == 200, result.text


async def purchase(c, headers, product='song_short'):
    await positive_terms(c, headers)
    await personal_data(c, headers)
    payload = {'idempotency_key': str(uuid4()), 'product': product,
               'offer': 'fun' if product == 'song_short' else 'gift',
               'details': 'Синтетический герой любит весну', 'occasion': 'Подарок', 'voice': 'female'}
    draft = await c.post(ROOT, headers=headers, json=payload)
    assert draft.status_code == 200, draft.text
    path = ROOT + '/' + draft.json()['id']
    error(await c.post(path + '/checkout', headers=headers, json={'idempotency_key':str(uuid4())}),
          409, 'checkout_unavailable')
    lyric = await c.post(path + '/lyrics', headers=headers, json={})
    assert lyric.status_code == 200 and '[Chorus]' in lyric.json()['lyrics']
    approve = await c.post(path + '/approve', headers=headers, json={'lyrics': lyric.json()['lyrics']})
    assert approve.status_code == 200, approve.text
    first = await c.post(path + '/checkout', headers=headers, json={'idempotency_key':str(uuid4())})
    assert first.status_code == 200, first.text
    checkout = first.json()['checkout']
    assert checkout['payment_flow'] == 'prodamus_mock'
    duplicate = await c.post(path + '/checkout', headers=headers, json={'idempotency_key':str(uuid4())})
    assert duplicate.json()['checkout'] == checkout
    error(await c.post(path + '/start', headers=headers, json={}), 409, 'payment_required')
    assert (await simulate(c, headers, checkout)).json()['state'] == 'paid'
    assert (await simulate(c, headers, checkout)).json()['state'] == 'paid'
    order_id = draft.json()['id']
    saved = await c.get('/api/v1/account/orders/' + order_id)
    assert saved.status_code == 200 and saved.json()['resume_service'] is True
    assert saved.json()['state'] == 'paid'
    returned = await c.get(ROOT + '/checkout/' + checkout['id'])
    assert returned.json()['id'] == order_id and returned.json()['checkout']['payment_url'] is None
    assert (await c.post(path + '/start', headers=headers, json={})).status_code == 202
    return path, checkout


@pytest.mark.parametrize('product,amount', [('song_short', 15900), ('song_full', 29000)])
async def test_song_purchase_review_worker_and_private_download(tmp_path, product, amount):
    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c, client(app) as other:
        _, headers = await login(c, app, 'empty@example.test')
        _, other_headers = await login(other, app, 'guest@example.test')
        path, checkout = await purchase(c, headers, product)
        assert checkout['amount_kopecks'] == amount
        error(await other.get(path), 404, 'not_found')
        error(await other.get('/api/v1/account/orders/' + path.rsplit('/',1)[1]), 404, 'not_found')
        error(await other.post(path + '/start', headers=other_headers, json={}), 404, 'not_found')
        jobs = app.state.commerce.service_orders
        assert await jobs.tick()
        assert (await c.get(path)).json()['stage'] == 'polling'
        assert await jobs.tick()
        result = (await c.get(path)).json()
        assert result['stage'] == 'ready' and result['lyrics'] is None
        assert result['available_until'] - jobs.store.now() <= 72 * 3600
        file_path = '/api/v1/account/works/' + result['work_id'] + '/download'
        reply = await c.get(file_path)
        assert reply.status_code == 200 and reply.headers['content-type'] == 'audio/mpeg'
        assert reply.content == (await c.get(file_path)).content
        error(await other.get(file_path), 404, 'not_found')
        app.state.account_data.media_clock = lambda: result['available_until']
        error(await c.get(file_path), 409, 'material_unavailable')
        work = await c.get(file_path.removesuffix('/download'))
        assert work.status_code == 200 and work.json()['state'] == 'unavailable'
        assert work.json()['content_available'] is False
        expired = (await c.get(path)).json()
        assert expired['checkout']['id'] == checkout['id'] and expired['checkout']['state'] == 'paid'
        assert not await jobs.tick()


async def test_unknown_provider_submission_is_not_replayed(tmp_path):
    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        path, _ = await purchase(c, headers)
        jobs = app.state.commerce.service_orders
        calls = 0

        async def submit(*args):
            nonlocal calls
            calls += 1
            raise TimeoutError

        jobs.provider.submit = submit
        assert await jobs.tick()
        assert (await c.get(path)).json()['stage'] == 'held'
        assert (await c.post(path + '/start', headers=headers, json={})).status_code == 202
        assert not await jobs.tick()
        assert calls == 1


async def test_song_reuses_durable_audio_after_interrupted_publication(tmp_path, monkeypatch):
    now = [1796385600]
    app = await make_preview(tmp_path, upload_enabled=True, clock=lambda: now[0])
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        path, checkout = await purchase(c, headers)
        jobs = app.state.commerce.service_orders
        assert await jobs.tick()
        finish = jobs._finish

        async def interrupted(*args):
            raise OSError('synthetic interruption after saving')

        monkeypatch.setattr(jobs, '_finish', interrupted)
        with pytest.raises(OSError, match='synthetic interruption'):
            await jobs.tick()
        monkeypatch.setattr(jobs, '_finish', finish)

        async def no_provider_calls(*args):
            pytest.fail('A verified saved file must be reused')

        monkeypatch.setattr(jobs.provider, 'poll', no_provider_calls)
        monkeypatch.setattr(jobs.provider, 'submit', no_provider_calls)
        now[0] += 4
        assert await jobs.tick()
        result = (await c.get(path)).json()
        assert result['stage'] == 'ready' and result['checkout']['id'] == checkout['id']
        assert (await c.get('/api/v1/account/works/' + result['work_id'] + '/download')).status_code == 200


@pytest.mark.parametrize('mode,amount,expiry', [('direct', 29900, None), ('upsell', 14900, None),
                                               ('upsell', 14900, 'legacy'), ('upsell', 14900, 'retained')])
async def test_musical_card_owned_input_and_paid_video(tmp_path, monkeypatch, mode, amount, expiry):
    from test_web_postcard_upload import action, prepared, status, trial, rights

    if expiry == 'retained':
        monkeypatch.setenv('BOTMAX_MINIMAL_MEDIA_START_UTC', '2026-01-01T00:00:00Z')
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True)
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        await personal_data(c, headers)
        photo = await prepared(c, headers)
        params = {}
        if mode == 'upsell':
            await trial(c, headers)
            assert (await action(c, headers, photo)).status_code == 202
            assert await app.state.postcard_worker.tick()
            params['source_work'] = (await status(c, photo))['work_id']
        available = await rights(app, owner)
        response = await c.post(ROOT, headers=headers, json={
            'idempotency_key':str(uuid4()), 'product': 'musical_' + mode, 'offer': mode, 'voice':'mixed',
            'occasion':'Поздравление', 'details':'Герой синтетического теста', **params,
        })
        assert response.status_code == 200, response.text
        path = ROOT + '/' + response.json()['id']

        async def checkout():
            first = await c.post(path + '/checkout', headers=headers, json={'idempotency_key':str(uuid4())})
            assert first.status_code == 200, first.text
            order = first.json()['checkout']
            assert order['amount_kopecks'] == amount
            assert (await simulate(c, headers, order)).json()['state'] == 'paid'
            returned = await c.get(ROOT + '/checkout/' + order['id'])
            assert returned.json()['id'] == response.json()['id']
            return order['id']

        if mode == 'direct':
            error(await c.post(path + '/media', headers=headers, json={'source_draft':photo['id']}),
                  409, 'payment_required')
            await checkout()
            attach = await c.post(path + '/media', headers=headers, json={'source_draft':photo['id']})
            assert attach.status_code == 200, attach.text
        lyric = await c.post(path + '/lyrics', headers=headers, json={})
        assert lyric.status_code == 200, lyric.text
        approved = await c.post(path + '/approve', headers=headers, json={'lyrics':lyric.json()['lyrics']})
        assert approved.status_code == 200, approved.text
        if mode == 'upsell':
            checkout_id = await checkout()
        queued = await c.post(path + '/start', headers=headers, json={})
        assert queued.status_code == 202, queued.text
        jobs = app.state.commerce.service_orders
        assert await jobs.tick()
        if expiry == 'legacy':
            async def no_second_song(*args):
                pytest.fail('A replacement photo must not submit another song job')

            jobs.provider.submit = no_second_song
            async with jobs.store.write() as db:
                await db.execute('UPDATE web_postcards SET ready_at=? WHERE id=? AND owner=?',
                                 (jobs.store.now() - 86401, photo['id'], owner))
            assert await jobs.tick()
            resumed = (await c.get(path)).json()
            assert resumed['stage'] == 'checkout' and not resumed['source_ready']
            assert resumed['checkout']['id'] == checkout_id and resumed['checkout']['state'] == 'paid'
            jobs.provider.poll = no_second_song
            replacement = await prepared(c, headers)
            attach = await c.post(path + '/media', headers=headers, json={'source_draft':replacement['id']})
            assert attach.status_code == 200 and attach.json()['source_ready'], attach.text
            assert (await c.post(path + '/start', headers=headers, json={})).status_code == 202
        if expiry == 'retained':
            source = '/api/v1/account/works/' + params['source_work'] + '/download'
            app.state.account_data.media_clock = lambda: jobs.store.now() + 86401
            error(await c.get(source), 409, 'material_unavailable')
        assert await jobs.tick()
        result = (await c.get(path)).json()
        assert result['stage'] == 'ready', result
        app.state.account_data.media_clock = jobs.store.now
        file = await c.get('/api/v1/account/works/' + result['work_id'] + '/download')
        assert file.status_code == 200 and file.headers['content-type'] == 'video/mp4'
        assert file.content[4:8] == b'ftyp' and await rights(app, owner) == available


async def test_new_web_notice_keeps_one_day_window_and_never_extends_it(tmp_path, monkeypatch):
    from media_retention_policy import MINIMAL_MEDIA_START, RESULT_WINDOW

    monkeypatch.setenv(MINIMAL_MEDIA_START, '2026-01-01T00:00:00Z')
    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        path, checkout = await purchase(c, headers)
        jobs = app.state.commerce.service_orders
        assert (await c.get(path)).json()['available_until'] is None
        assert await jobs.tick() and await jobs.tick()
        served = (await c.get(path)).json()
        async with jobs.store.write() as db:
            entry = await (await db.execute('SELECT processed_at,notice_available_at,available_until FROM web_media_delivery WHERE owner=?',
                                             (owner,))).fetchone()
        assert entry['processed_at'] == entry['notice_available_at']
        assert served['available_until'] == entry['notice_available_at'] + RESULT_WINDOW == entry['available_until']
        file_path = '/api/v1/account/works/' + served['work_id'] + '/download'
        monkeypatch.setenv(MINIMAL_MEDIA_START, '2027-01-01T00:00:00Z')
        app.state.account_data.media_clock = lambda: served['available_until'] - 1
        ready = await c.get(file_path)
        assert ready.status_code == 200 and 'no-store' in ready.headers['cache-control']
        app.state.account_data.media_clock = lambda: served['available_until']
        error(await c.get(file_path), 409, 'material_unavailable')
        assert (await c.get(path)).json()['checkout']['id'] == checkout['id']


async def test_old_new_policy_service_draft_expires_and_cannot_create_a_late_charge(tmp_path, monkeypatch):
    from media_lifecycle_web import UNPAID_SERVICE_WINDOW, minimize_unpaid_drafts

    monkeypatch.setenv('BOTMAX_MINIMAL_MEDIA_START_UTC', '2026-01-01T00:00:00Z')
    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        await personal_data(c, headers)
        seed = {'product':'song_short','offer':'fun','details':'Synthetic only','occasion':'Тест','voice':'female'}

        async def make():
            response = await c.post(ROOT, headers=headers, json={**seed, 'idempotency_key':str(uuid4())})
            assert response.status_code == 200, response.text
            identifier = response.json()['id']
            path = ROOT + '/' + identifier
            review = await c.post(path + '/lyrics', headers=headers, json={})
            assert (await c.post(path + '/approve', headers=headers, json={'lyrics':review.json()['lyrics']})).status_code == 200
            return identifier, path

        unpaid, draft = await make()
        bound, sent = await make()
        earlier = await c.post(sent + '/checkout', headers=headers, json={'idempotency_key':str(uuid4())})
        assert earlier.status_code == 200
        store = app.state.commerce.service_orders.store
        async with store.write() as db:
            await db.execute('UPDATE web_service_drafts SET updated=? WHERE owner=?', (store.now()-UNPAID_SERVICE_WINDOW, owner))
        result = (await c.get(draft)).json()
        assert result['stage'] == 'expired' and result['lyrics'] is None
        error(await c.post(draft + '/checkout', headers=headers, json={'idempotency_key':str(uuid4())}), 409, 'draft_unavailable')
        assert (await c.get(sent)).json()['checkout'] == earlier.json()['checkout']
        registry = app.state.commerce.data.media.registry.path
        assert minimize_unpaid_drafts(store.path, registry, now=store.now(), products={'postcards'}, held=set()) == 0
        assert minimize_unpaid_drafts(store.path, registry, now=store.now(), products={'song'}, held=set()) == 1
        async with store.write() as db:
            rows = {r['id']: (r['details'],r['discarded_at']) for r in await (await db.execute(
                'SELECT id,details,discarded_at FROM web_service_drafts WHERE owner=?', (owner,))).fetchall()}
        assert rows[unpaid][0] == '' and rows[unpaid][1] is not None
        assert rows[bound] == ('Synthetic only', None)


async def test_musical_card_can_approve_saved_song_without_another_provider_request(tmp_path):
    from unittest.mock import AsyncMock

    from test_web_postcard_upload import prepared, rights

    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True)
    async with client(app) as customer, client(app) as guest:
        owner, headers = await login(customer, app, 'empty@example.test')
        _, guest_headers = await login(guest, app, 'guest@example.test')
        song_path, _ = await purchase(customer, headers)
        jobs = app.state.commerce.service_orders
        assert await jobs.tick() and await jobs.tick()
        song = (await customer.get(song_path)).json()['work_id']
        initial_balance = await rights(app, owner)
        photo = await prepared(customer, headers)
        body = dict(idempotency_key=str(uuid4()), product='musical_direct', offer='direct',
                    details='Музыкальная открытка с готовой песней', occasion='Поздравление', voice='female')
        musical = (await customer.post(ROOT, headers=headers, json=body)).json()
        path = ROOT + '/' + musical['id']
        checkout = (await customer.post(path + '/checkout', headers=headers, json={
            'idempotency_key': str(uuid4()),
        })).json()['checkout']
        assert (await simulate(customer, headers, checkout)).json()['state'] == 'paid'
        error(await guest.post(path + '/approve-audio', headers=guest_headers, json={'audio_work': song}), 404, 'not_found')
        error(await customer.post(path + '/approve-audio', headers=headers, json={'audio_work': song}),
              409, 'material_unavailable')
        media = await customer.post(path + '/media', headers=headers, json={'source_draft':photo['id'], 'audio_work':song})
        assert media.status_code == 200 and media.json()['audio_work'] == song
        error(await customer.post(path + '/approve-audio', headers=headers, json={'audio_work': str(uuid4())}),
              409, 'material_unavailable')

        unexpected = AsyncMock(side_effect=AssertionError('A saved song must not request another paid generation'))
        jobs.provider.review = jobs.provider.submit = jobs.provider.poll = unexpected
        for _ in range(2):
            confirmed = await customer.post(path + '/approve-audio', headers=headers, json={'audio_work': song})
            assert confirmed.status_code == 200 and confirmed.json()['stage'] == 'checkout'
            assert confirmed.json()['checkout']['id'] == checkout['id']
        assert (await customer.post(path + '/start', headers=headers, json={})).status_code == 202
        assert await jobs.tick() and await jobs.tick()
        result = (await customer.get(path)).json()
        assert result['stage'] == 'ready'
        assert result['checkout']['id'] == checkout['id']
        download = await customer.get('/api/v1/account/works/' + result['work_id'] + '/download')
        assert download.status_code == 200 and download.content[4:8] == b'ftyp'
        assert await rights(app, owner) == initial_balance
        unexpected.assert_not_awaited()
