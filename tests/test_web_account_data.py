"""Offline HTTP checks of ownership, legacy isolation, finance and media lifecycle."""
from contextlib import closing
from dataclasses import replace
import re
import sqlite3
from uuid import uuid4

import httpx
import pytest

from auth.email_sender import FakeEmailSender
from privacy.lifecycle.models import Kind, Outcome, Role, Scope, Selection
from privacy.models import Actor
from web.fixtures.account_server import MAX_ACTOR, TEST_ORIGIN, make_preview
from web_api.app import create_app


ROOT = '/api/v1/account'


@pytest.fixture
async def app(tmp_path):
    return await make_preview(tmp_path)


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_ORIGIN)


async def login(c, app, email='studio@example.test'):
    bootstrap = await c.get('/api/v1/auth/csrf')
    headers = {'Origin': TEST_ORIGIN, 'X-CSRF-Token': bootstrap.json()['csrf_token']}
    request = await c.post('/api/v1/auth/email/request', json={'email': email}, headers=headers)
    assert request.status_code == 200
    code = re.search(r'Ваш код для входа: ([0-9]{6})', app.state.auth.sender.messages[-1].body)[1]
    verify = await c.post('/api/v1/auth/email/verify', headers=headers,
                          json={'challenge_id': request.json()['challenge_id'], 'code': code})
    assert verify.status_code == 200
    data = verify.json()
    return data['account']['id'], {'Origin': TEST_ORIGIN, 'X-CSRF-Token': data['csrf_token']}


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json() == {'error': {'code': code}}
    assert response.headers['cache-control'] == 'no-store'


def database(app):
    return sqlite3.connect(app.state.settings.database)


async def test_by_session_orders_works_and_foreign_detail_are_isolated(app):
    async with client(app) as studio, client(app) as guest:
        await login(studio, app)
        await login(guest, app, 'guest@example.test')
        a = (await studio.get(ROOT + '/overview')).json()
        b = (await guest.get(ROOT + '/overview')).json()
        assert a['works'][0]['title'] == 'Тёплые слова'
        assert b['works'][0]['title'] == 'Гостевая открытка'
        assert a['history'] == b['history'] == 'verified_only'
        work_id, order_id = a['works'][0]['id'], a['works'][0]['order_id']
        for suffix in ('/works/' + work_id, '/orders/' + order_id, '/works/' + work_id + '/content'):
            error(await guest.get(ROOT + suffix), 404, 'not_found')
        for suffix in ('/overview', '/entitlements', '/orders', '/works', '/works/' + work_id):
            reply = await studio.get(ROOT + suffix)
            assert reply.status_code == 200
            assert reply.headers['cache-control'] == 'no-store'
            assert not any(word in reply.text for word in ('TEST-receipt', 'provider_payment_id', 'asset_id',
                                                           'recipient', 'object_key', 'source_ref', 'TEST-103'))
        error(await studio.get(ROOT + '/orders?owner=guest'), 422, 'invalid_request')
        error(await studio.get(ROOT + '/works/' + work_id + '?media_ref=x'), 422, 'invalid_request')
        error(await studio.get(ROOT + '/works', headers={'Origin': 'https://elsewhere.test'}), 403, 'origin_denied')


async def test_keyset_cursor_is_bounded_authenticated_and_filter_scoped(app):
    async with client(app) as a, client(app) as b:
        await login(a, app)
        await login(b, app, 'guest@example.test')
        first = (await a.get(ROOT + '/works', params={'limit': 2})).json()
        assert len(first['items']) == 2
        token = first['next_cursor']
        second = (await a.get(ROOT + '/works', params={'limit': 2, 'cursor': token})).json()
        assert len(second['items']) == 2
        assert not {row['id'] for row in first['items']} & {row['id'] for row in second['items']}
        assert (await a.get(ROOT + '/works', params={'limit': 2})).json() == first
        for c, url, params in (
            (a, '/works', {'cursor': token[:-1] + ('A' if token[-1] != 'A' else 'B')}),
            (b, '/works', {'cursor': token}),
            (a, '/orders', {'cursor': token}),
            (a, '/works', {'cursor': token, 'product': 'postcards'}),
        ):
            error(await c.get(ROOT + url, params=params), 422, 'invalid_cursor')
        error(await a.get(ROOT + '/orders?limit=21'), 422, 'invalid_request')
        error(await a.get(ROOT + '/orders?limit=2&limit=3'), 422, 'invalid_request')


async def test_media_types_single_ranges_and_revoked_cookie(app):
    async with client(app) as studio, client(app) as anon:
        _, headers = await login(studio, app)
        page = (await studio.get(ROOT + '/works')).json()
        for kind, mime in {'image': 'image/webp', 'audio': 'audio/mpeg', 'video': 'video/mp4'}.items():
            item = next(item for item in page['items'] if item['kind'] == kind and item['content_available'])
            uri = ROOT + '/works/' + item['id'] + '/content'
            error(await anon.get(uri, headers={'Range': 'bytes=0-9'}), 401, 'unauthenticated')
            whole = await studio.get(uri)
            assert whole.status_code == 200 and whole.headers['content-type'] == mime
            download = uri.removesuffix('content') + 'download'
            error(await anon.get(download), 401, 'unauthenticated')
            attachment = await studio.get(download)
            assert attachment.status_code == 200 and attachment.content == whole.content
            assert attachment.headers['content-disposition'].startswith('attachment;')
            assert whole.headers['cache-control'] == 'no-store'
            assert whole.headers['cross-origin-resource-policy'] == 'same-origin'
            part = await studio.get(uri, headers={'Range': 'bytes=0-9'})
            assert part.status_code == 206 and part.content == whole.content[:10]
            assert part.headers['content-range'] == f'bytes 0-9/{len(whole.content)}'
            suffix = await studio.get(uri, headers={'Range': 'bytes=-5'})
            assert suffix.status_code == 206 and suffix.content == whole.content[-5:]
            error(await studio.get(uri, headers={'Range': 'bytes=0-1,4-8'}), 416, 'range_not_satisfiable')
            error(await studio.get(uri, headers={'Range': 'bytes=99999999-'}), 416, 'range_not_satisfiable')
        assert (await studio.post('/api/v1/auth/logout', json={}, headers=headers)).status_code == 200
        error(await studio.get(uri), 401, 'unauthenticated')


async def test_tampered_mapping_fails_without_exposing_other_material(app):
    async with client(app) as c:
        account, _ = await login(c, app)
        overview = (await c.get(ROOT + '/overview')).json()
        order, work = overview['works'][0]['order_id'], overview['works'][0]['id']
        with closing(database(app)) as db, db:
            db.execute("""UPDATE payment_orders SET user_id=9102
                          WHERE order_id=(SELECT source_ref FROM account_data_orders WHERE public_id=?)""", (order,))
        error(await c.get(ROOT + '/orders/' + order), 409, 'ownership_unverified')
        error(await c.get(ROOT + '/works/' + work + '/content'), 409, 'ownership_unverified')
        own = next(item for item in (await c.get(ROOT + '/works')).json()['items'] if item['id'] == work)
        assert own['state'] == 'unavailable' and own['content_available'] is False
        # Missing or falsely claimed native ownership never falls back to a global search.
        assert account


async def test_lifecycle_hold_and_tombstone_both_revoke_media(app):
    async with client(app) as c:
        owner, _ = await login(c, app)
        work = (await c.get(ROOT + '/works')).json()['items']
        held, removed = [item['id'] for item in work[:2]]
        lifecycle = app.state.account_data.media.lifecycle
        actor = Actor.from_web(owner)
        staff = {operator.role: operator for operator in lifecycle._operators}
        key = lambda: str(uuid4())
        request = await lifecycle.submit(actor, Selection(Kind.RESTRICT, Scope.MATERIAL, held), key())
        await lifecycle.verify(actor, request.request_id, key())
        await lifecycle.restrict(actor, request.request_id, key())
        request = await lifecycle.submit(actor, Selection(Kind.DELETE, Scope.MATERIAL, removed), key())
        ref = request.request_id
        await lifecycle.verify(actor, ref, key())
        await lifecycle.review(staff[Role.REVIEWER], ref, key())
        await lifecycle.plan(staff[Role.REVIEWER], ref, key())
        await lifecycle.approve(staff[Role.APPROVER], ref, key())
        await lifecycle.start_simulation(staff[Role.EXECUTOR], ref, key())
        await lifecycle.record_simulation(staff[Role.EXECUTOR], ref, key(), 1,
                                          Outcome.VERIFIED_TEST_REMOVAL, proof_ref=key())
        for work_id in (held, removed):
            error(await c.get(ROOT + '/works/' + work_id + '/content'), 409, 'material_unavailable')
            detail = (await c.get(ROOT + '/works/' + work_id)).json()
            assert detail['state'] == 'unavailable'
            assert detail['content_available'] is False


async def test_entitlements_separate_units_unknown_and_revoked_max(app):
    async with client(app) as c:
        owner, headers = await login(c, app)
        before = (await c.get(ROOT + '/entitlements')).json()
        assert before['max_reference'] is None
        image = next(right for right in before['rights'] if right['unit'] == 'image_credit')
        assert set(image['products']) == {'postcards', 'vision-board'}
        assert image['source'] == 'trial' and image['available'] == 1
        assert any(right['state'] == 'needs_review' and right['available'] is None and right['reserved'] == 1
                   for right in before['rights'])
        start = (await c.post(ROOT + '/max-link/start', json={}, headers=headers)).json()
        op = start['operation']['operation_id']
        await app.state.linking.claim_from_max(MAX_ACTOR, start['code'])
        await app.state.linking.confirm_from_max(MAX_ACTOR, op)
        assert (await c.get(ROOT + '/entitlements')).json() == before
        assert (await c.post(ROOT + '/max-link/confirm', json={'operation_id': op}, headers=headers)).status_code == 200
        linked = (await c.get(ROOT + '/entitlements')).json()
        assert linked['rights'] == before['rights']
        assert linked['max_reference']['trial_granted'] is True
        legacy = next(item for item in linked['max_reference']['rights'] if item['source'] == 'mixed')
        assert legacy['available'] == 17 and legacy['state'] == 'reference_only'
        with closing(database(app)) as db, db:
            db.execute('UPDATE account_data_max_policy SET enabled=0 WHERE account_id=?', (owner,))
        assert (await c.get(ROOT + '/entitlements')).json() == before
        with closing(database(app)) as db, db:
            db.execute('UPDATE account_data_max_policy SET enabled=1 WHERE account_id=?', (owner,))
            db.execute("DELETE FROM account_identities WHERE account_id=? AND provider='max'", (owner,))
        assert (await c.get(ROOT + '/entitlements')).json() == before
        assert (await c.get(ROOT + '/overview')).json()['entitlements'] == before


async def test_order_states_do_not_reconcile_or_change_data(app):
    async with client(app) as c:
        await login(c, app)
        before = app.state.settings.database.read_bytes()
        reply = await c.get(ROOT + '/orders', params={'limit': 20})
        assert reply.status_code == 200
        states = {item['title']: item['state'] for item in reply.json()['items']}
        assert states['Тихий вечер'] == 'queued'
        assert states['Первый снег'] == 'needs_review'
        assert states['Бумажный самолёт'] == 'cancelled'
        assert states['Зимние огни'] == 'ready'
        assert states['Мелодия для близких'] == 'delivered'
        assert (await c.get(ROOT + '/entitlements')).status_code == 200
        assert app.state.settings.database.read_bytes() == before
        with closing(database(app)) as db, db:
            db.execute("UPDATE audio_orders SET submit_started=1 WHERE order_id='TEST-104'")
        rebuilt = (await c.get(ROOT + '/orders')).json()['items']
        assert next(item for item in rebuilt if item['title'] == 'Тихий вечер')['state'] == 'needs_review'


async def test_empty_unavailable_default_and_no_production_backend(app):
    async with client(app) as c:
        await login(c, app, 'empty@example.test')
        overview = (await c.get(ROOT + '/overview')).json()
        assert overview['works'] == overview['orders'] == []
        assert overview['entitlements'] == {'rights': [], 'max_reference': None, 'shared_images': None}
        with closing(database(app)) as db, db:
            db.execute("UPDATE account_data_test_format SET version='unverified'")
        error(await c.get(ROOT + '/overview'), 503, 'account_data_unavailable')
    settings = replace(app.state.settings, web_commerce_enabled=False, web_prodamus_enabled=False,
                       payment_receipt_enforcement=False, web_postcard_generation_enabled=False)
    off = create_app(replace(settings, web_account_data_enabled=False), sender=FakeEmailSender())
    absent = create_app(settings, sender=FakeEmailSender())
    for alternate in (off, absent):
        async with client(alternate) as c:
            error(await c.get(ROOT + '/overview'), 404, 'not_found')
            assert ROOT + '/overview' not in alternate.openapi()['paths']
    production = replace(settings, environment='production', origin='https://app.wish-bot.ru', secure_cookies=True)
    with pytest.raises(ValueError, match='TEST account data'):
        create_app(production, account_data_backend=app.state.account_data)


async def test_expired_session_cannot_open_existing_content(app):
    async with client(app) as c:
        await login(c, app)
        item = (await c.get(ROOT + '/works')).json()['items'][0]
        assert item['content_available']
        auth = app.state.auth
        now = auth.clock()
        auth.clock = lambda: now + auth.settings.session_lifetime
        error(await c.get(ROOT + '/works/' + item['id'] + '/content'), 401, 'unauthenticated')
        error(await c.get(ROOT + '/entitlements'), 401, 'unauthenticated')


async def test_media_stream_stops_at_next_chunk_after_revocation(tmp_path):
    from web_api.account_data.media import Asset, CHUNK, stream, version

    path = tmp_path / 'synthetic.bin'
    path.write_bytes(b'x' * (2 * CHUNK + 1))
    info = path.stat()
    asset = Asset(path, 'audio', info.st_size, version(info), 'TEST')
    allowed = True

    async def authorized():
        return allowed

    reader = stream(asset, 0, asset.size - 1, authorized)
    assert await anext(reader) == b'x' * CHUNK
    allowed = False
    with pytest.raises(StopAsyncIteration):
        await anext(reader)


async def test_common_image_capacity_requires_confirmed_link_and_shared_store(app, monkeypatch):
    from accounts.storage import connect
    from shared_image_wallet import install

    path = app.state.settings.database
    monkeypatch.setenv('BOTMAX_SHARED_IMAGE_WALLET_DB', str(path))
    async with connect(path, 3) as db:
        await install(db)
        await db.execute("CREATE TABLE postcard_requests(request_id,user_id,credit_source,status)")
        await db.execute("INSERT INTO postcard_requests VALUES ('active',?,NULL,'submitting')", (MAX_ACTOR,))
        await db.commit()
    async with client(app) as c:
        _, headers = await login(c, app)
        assert (await c.get(ROOT + '/entitlements')).json()['shared_images'] is None
        start = (await c.post(ROOT + '/max-link/start', json={}, headers=headers)).json()
        operation = start['operation']['operation_id']
        await app.state.linking.claim_from_max(MAX_ACTOR, start['code'])
        await app.state.linking.confirm_from_max(MAX_ACTOR, operation)
        assert (await c.get(ROOT + '/entitlements')).json()['shared_images'] is None
        confirmed = await c.post(ROOT + '/max-link/confirm', json={'operation_id': operation}, headers=headers)
        assert confirmed.status_code == 200
        assert (await c.get(ROOT + '/entitlements')).json()['shared_images'] == 19
