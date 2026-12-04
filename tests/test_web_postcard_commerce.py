"""End-to-end detached TEST checkout, settlement and private postcard media."""

import asyncio
from dataclasses import replace
import hashlib
from io import BytesIO
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
from prodamus import sign_payload
from webhook import create_webhook_app
import pytest

from accounts.models import VerifiedIdentity
from accounts.repository import AccountRepository
from datetime import datetime, timezone
from entitlements.repository import rows
from privacy.lifecycle.models import Kind, Outcome, Role, Scope, Selection
from privacy.models import Actor
from web.fixtures.account_server import make_preview
from web_api.app import create_app
from web_api.security import APIError
from test_web_account_data import client, error, login

ROOT = '/api/v1/commerce'
POSTCARD = ROOT + '/postcards'
PRIVACY = '/api/v1/account/privacy'
ACCOUNT = '/api/v1/account'


@pytest.fixture
async def app(tmp_path):
    return await make_preview(tmp_path)


async def positive_terms(c, headers):
    documents = (await c.get(PRIVACY + '/documents')).json()['documents']
    terms = next(item for item in documents if item['permission'] == 'terms_acceptance')
    document = {key: terms[key] for key in ('id', 'version', 'sha256')}
    reply = await c.post(PRIVACY + '/challenge', headers=headers, json={
        'document': document, 'permission': 'terms_acceptance', 'action': 'accept',
    })
    assert reply.status_code == 200, reply.text
    result = await c.post(PRIVACY + '/decision', headers=headers, json={'challenge': reply.json()['challenge']})
    assert result.status_code == 200, result.text


async def package(c, headers, code='one', key=None):
    result = await c.post(ROOT + '/checkout', headers=headers, json={
        'package': code, 'idempotency_key': key or str(uuid4()),
    })
    assert result.status_code == 200, result.text
    return result.json()


async def simulate(c, headers, checkout, scenario='approve'):
    return await c.post('/__account-test/payments/' + checkout['id'], headers=headers,
                        json={'token': checkout['simulator'], 'scenario': scenario})


async def draft(c, headers, *, theme='winter', key=None):
    result = await c.post(POSTCARD, headers=headers,
                          json={'theme': theme, 'photo': 'snow', 'wish': 'warm', 'idempotency_key': key or str(uuid4())})
    assert result.status_code == 200, result.text
    return result.json()


async def consent(c, headers, identifier, permission, action):
    path = POSTCARD + '/' + identifier + '/permissions'
    response = await c.get(path)
    assert response.status_code == 200, response.text
    record = next(item for item in response.json()['items'] if item['permission'] == permission)
    document = record['withdrawal_document' if action == 'revoke' else 'document']
    payload = {'permission': permission, 'action': action,
               'document': {key: document[key] for key in ('id', 'version', 'sha256')}}
    response = await c.post(path + '/challenge', headers=headers, json=payload)
    assert response.status_code == 200, response.text
    body = {'challenge': response.json()['challenge']}
    return await c.post(path + ('/withdraw' if action == 'revoke' else '/decision'), headers=headers, json=body)


async def consent_all(c, headers, identifier):
    for permission, action in [('personal_data_processing', 'grant'), ('photo_processing', 'grant'),
                               ('terms_acceptance', 'accept')]:
        reply = await consent(c, headers, identifier, permission, action)
        assert reply.status_code == 200, reply.text


async def run(c, headers, identifier, *, action='start'):
    return await c.post(f'{POSTCARD}/{identifier}/{action}', headers=headers, json={})


async def balance(app, owner):
    return await app.state.commerce.data.ledger.get_available(owner, 'image_credit', 'postcard')


async def make_paid(app, c, headers, code='one'):
    await positive_terms(c, headers)
    order = await package(c, headers, code)
    result = await simulate(c, headers, order)
    assert result.status_code == 200, result.text
    assert result.json()['state'] == 'paid'
    return order


async def test_checkout_to_gallery_and_reopen_after_restart(app, tmp_path):
    async with client(app) as own, client(app) as other:
        owner, headers = await login(own, app, 'empty@example.test')
        _, other_headers = await login(other, app, 'guest@example.test')
        order = await make_paid(app, own, headers, 'three')
        assert await balance(app, owner) == 3
        identifier = (await draft(own, headers))['id']
        await consent_all(own, headers, identifier)
        result = await run(own, headers, identifier)
        assert result.status_code == 200, result.text
        ready = result.json()
        assert ready['state'] == 'ready'
        work = ready['work_id']
        assert await balance(app, owner) == 2
        gallery = (await own.get(ACCOUNT + '/works')).json()['items']
        assert gallery[0]['id'] == work and gallery[0]['order_id'] == identifier
        assert (await own.get(ACCOUNT + '/orders/' + identifier)).json()['state'] == 'ready'
        assert (await own.get(ACCOUNT + '/orders/' + order['id'])).json()['state'] == 'paid'
        content = await own.get(ACCOUNT + f'/works/{work}/content')
        assert content.status_code == 200, content.text[:100]
        assert content.headers['content-type'] == 'image/webp'
        assert Image.open(BytesIO(content.content)).size == (720, 900)
        partial = await own.get(ACCOUNT + f'/works/{work}/content', headers={'Range': 'bytes=0-20'})
        assert partial.status_code == 206 and partial.content == content.content[:21]
        for location in (ACCOUNT + f'/works/{work}', ACCOUNT + f'/works/{work}/content',
                         ROOT + '/checkout/' + order['id'], POSTCARD + '/' + identifier):
            error(await other.get(location), 404, 'not_found')
        error(await run(other, other_headers, identifier), 404, 'not_found')

    restored = await make_preview(tmp_path)
    async with client(restored) as c:
        restored_owner, headers = await login(c, restored, 'empty@example.test')
        assert restored_owner == owner
        assert (await run(c, headers, identifier)).json() == ready
        assert await balance(restored, owner) == 2
        assert (await c.get(ACCOUNT + f'/works/{work}/content')).content == content.content
        assert (await c.get(ROOT + '/checkout')).json()['checkout']['id'] == order['id']


async def test_catalogue_and_checkout_require_session_origin_csrf_and_exact_input(app):
    async with client(app) as c:
        error(await c.get(ROOT + '/packages'), 401, 'unauthenticated')
        _, headers = await login(c, app, 'empty@example.test')
        offers = (await c.get(ROOT + '/packages')).json()['items']
        assert [(item['credits'], item['amount_kopecks']) for item in offers] == [(1, 9900), (3, 19900), (5, 29900), (15, 79900)]
        body = {'package': 'one', 'idempotency_key': str(uuid4())}
        error(await c.post(ROOT + '/checkout', headers=headers, json=body), 409, 'terms_required')
        for field, value in [('owner', str(uuid4())), ('credits', 15), ('amount_kopecks', 1), ('paid', True)]:
            error(await c.post(ROOT + '/checkout', headers=headers, json={**body, field: value}), 422, 'invalid_request')
        error(await c.post(ROOT + '/checkout', json=body, headers={**headers, 'Origin': 'https://not-example.test'}), 403, 'origin_denied')
        error(await c.post(ROOT + '/checkout', json=body, headers={'Origin': headers['Origin']}), 403, 'csrf_denied')
        await positive_terms(c, headers)
        first, second = await asyncio.gather(*(package(c, headers, key=body['idempotency_key']) for _ in range(2)))
        assert first == second
        error(await c.post(ROOT + '/checkout', headers=headers, json={**body, 'package': 'three'}), 409, 'idempotency_conflict')


async def test_concurrent_checkout_waits_for_the_first_link_attempt(app, monkeypatch):
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        entered, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def respond(url):
            requests.append(url)
            entered.set()
            await release.wait()
            return 200, 'https://fixture.payform.invalid/payment/double-click'

        monkeypatch.setattr(app.state.payment_scope.web.transport, 'respond', respond)
        key = str(uuid4())
        first = asyncio.create_task(package(c, headers, key=key))
        await asyncio.wait_for(entered.wait(), 3)
        second = asyncio.create_task(package(c, headers, key=key))
        try:
            done, _ = await asyncio.wait({second}, timeout=.25)
            assert not done
        finally:
            release.set()
            a, b = await asyncio.gather(first, second)
        assert a == b and a['state'] == 'pending'
        assert a['payment_url'].endswith('/double-click')
        assert len(requests) == 1


async def test_payment_signature_receipt_binding_replay_and_checkout_ownership(app):
    async with client(app) as c, client(app) as x:
        owner, headers = await login(c, app, 'empty@example.test')
        other, other_headers = await login(x, app, 'guest@example.test')
        await positive_terms(c, headers)
        order = await package(c, headers)
        payment = app.state.commerce.payment
        scope = payment.scope
        view = await payment.read(owner, order['id'])
        notice = payment.fixture_notice(view)
        error(await simulate(x, other_headers, order), 404, 'not_found')
        error(await simulate(c, headers, {**order, 'simulator': 'a' * 64}), 403, 'access_denied')
        error(await c.post('/__account-test/payments/' + order['id'], headers=headers,
                           json={'token': order['simulator'], 'paid': True}), 422, 'invalid_request')
        assert await balance(app, owner) == 0
        async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=scope))) as webhook:
            async def submit(payload, signature=None):
                response = await webhook.post('/prodamus/webhook', json=payload, headers={
                    'Sign': signature or sign_payload(payload, scope.form.secret),
                })
                return response.status

            assert await submit(notice, 'f' * 64) == 403
            for changes in ({'owner': other}, {'sum': '1.00'}, {'currency': 'EUR'},
                            {'products': [dict(notice['products'][0], sku='other')]}):
                different = await package(c, headers)
                different_view = await payment.read(owner, different['id'])
                assert await submit(dict(payment.fixture_notice(different_view), **changes)) == 200
                held = await c.get(ROOT + '/checkout/' + different['id'])
                assert held.json()['state'] == 'reconciliation_required'
            assert await balance(app, owner) == 0
            assert await asyncio.gather(*(submit(notice) for _ in range(3))) == [200, 200, 200]
        assert (await simulate(c, headers, order, 'replay')).json()['state'] == 'paid'
        assert await balance(app, owner) == 1
        async with app.state.commerce.store.write() as db:
            assert len(await rows(db, 'SELECT * FROM payment_target_events')) == 1


@pytest.mark.parametrize('scenario', ['cancel', 'decline', 'expire'])
async def test_terminal_synthetic_payments_cannot_grant(app, monkeypatch, scenario):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        order = await package(c, headers)
        if scenario == 'expire':
            monkeypatch.setattr(app.state.payment_scope.web, 'clock', lambda: order['expires_at'] + 1)
            assert (await c.get(ROOT + '/checkout/' + order['id'])).json()['state'] == 'expired'
        else:
            response = await simulate(c, headers, order, scenario)
            assert response.status_code == 200
            assert response.json()['state'] == 'reconciliation_required'
        error(await simulate(c, headers, order), 409, 'payment_conflict')
        assert await balance(app, owner) == 0


@pytest.mark.parametrize('grant_committed', [False, True])
async def test_checkout_lost_response_and_recovery_of_confirmed_payment(app, monkeypatch, tmp_path, grant_committed):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        first = await package(c, headers)
        error(await simulate(c, headers, first, 'lost_response'), 503, 'payment_response_unknown')
        assert (await c.get(ROOT + '/checkout/' + first['id'])).json()['state'] == 'paid'
        payment = app.state.commerce.payment
        second = await package(c, headers, 'three')
        grant = payment.scope.ledger.grant

        async def interrupt_grant(*args, **kwargs):
            if grant_committed:
                await grant(*args, **kwargs)
            raise OSError('Simulated process interruption')

        monkeypatch.setattr(payment.scope.ledger, 'grant', interrupt_grant)
        error(await simulate(c, headers, second), 503, 'service_unavailable')
        assert (await c.get(ROOT + '/checkout/' + second['id'])).json()['state'] == 'confirmed'
        assert await balance(app, owner) == (4 if grant_committed else 1)

    restored = await make_preview(tmp_path)
    async with client(restored) as c:
        await login(c, restored, 'empty@example.test')
        assert (await c.get(ROOT + '/checkout/' + second['id'])).json()['state'] == 'paid'
    assert await balance(restored, owner) == 4


async def test_trial_concurrent_after_restart_and_verified_max_exclusion(app, tmp_path):
    async with client(app) as empty, client(app) as studio, client(app) as other:
        owner, headers = await login(empty, app, 'empty@example.test')
        _, studio_headers = await login(studio, app)
        linked, other_headers = await login(other, app, 'guest@example.test')
        results = await asyncio.gather(*(empty.post(POSTCARD + '/trial', headers=headers, json={}) for _ in range(4)))
        assert all(r.status_code == 200 for r in results)
        assert await balance(app, owner) == 1
        error(await studio.post(POSTCARD + '/trial', headers=studio_headers, json={}), 409, 'trial_unavailable')
        repo = AccountRepository(app.state.settings.database)
        await repo._add_verified_identity(linked, verification=VerifiedIdentity('max', '8201', datetime.now(timezone.utc)))
        error(await other.post(POSTCARD + '/trial', headers=other_headers, json={}), 409, 'trial_unavailable')
        ledger = app.state.commerce.data.ledger
        assert await ledger.get_available(owner, 'image_credit', 'vision_board') == 1
        identifier = (await draft(empty, headers))['id']
        await consent_all(empty, headers, identifier)
        assert (await run(empty, headers, identifier)).json()['state'] == 'ready'
        assert await ledger.get_available(owner, 'image_credit', 'vision_board') == 0
    restored = await make_preview(tmp_path)
    async with client(restored) as c:
        _, headers = await login(c, restored, 'empty@example.test')
        assert (await c.post(POSTCARD + '/trial', headers=headers, json={})).status_code == 200
        assert await balance(restored, owner) == 0


async def test_decline_and_revoke_after_text_before_image_releases_credit(app, monkeypatch):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await make_paid(app, c, headers)
        identifier = (await draft(c, headers))['id']
        assert (await consent(c, headers, identifier, 'photo_processing', 'decline')).status_code == 200
        blocked = await run(c, headers, identifier)
        assert blocked.json()['state'] == 'blocked'
        assert await balance(app, owner) == 1
        await consent_all(c, headers, identifier)
        renderer = app.state.commerce.postcards.renderer
        original = renderer.correct
        withdrawals, image_calls = [], []
        generate = renderer.generate

        async def revoke(wish):
            response = await consent(c, headers, identifier, 'photo_processing', 'revoke')
            withdrawals.append(response)
            return await original(wish)

        async def inspect_image_call(*args):
            image_calls.append(True)
            return await generate(*args)

        monkeypatch.setattr(renderer, 'correct', revoke)
        monkeypatch.setattr(renderer, 'generate', inspect_image_call)
        blocked = await run(c, headers, identifier)
        assert blocked.status_code == 200, blocked.text
        assert withdrawals and withdrawals[0].status_code == 200, [response.text for response in withdrawals]
        assert not image_calls
        assert blocked.json()['state'] == 'blocked' and blocked.json()['requires_new_draft']
        assert await balance(app, owner) == 1


async def test_concurrent_generation_one_credit_and_unknown_never_reposts(app, monkeypatch, tmp_path):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await make_paid(app, c, headers)
        a, b = (await draft(c, headers))['id'], (await draft(c, headers, theme='lights'))['id']
        await consent_all(c, headers, a)
        await consent_all(c, headers, b)
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def missing(*args):
            calls.append(args)
            entered.set()
            await release.wait()
            raise TimeoutError('Synthetic response lost')

        monkeypatch.setattr(app.state.commerce.postcards.renderer, 'generate', missing)
        running = asyncio.create_task(run(c, headers, a))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            error(await run(c, headers, b), 429, 'generation_busy')
            assert (await run(c, headers, a)).json()['state'] == 'running'
        finally:
            release.set()
        assert (await running).json()['state'] == 'unknown'
        assert await balance(app, owner) == 0
        assert (await run(c, headers, a)).json()['state'] == 'unknown'
        assert len(calls) == 1
        error(await run(c, headers, b), 409, 'insufficient_image_credits')
    restored = await make_preview(tmp_path)
    async with client(restored) as c:
        _, headers = await login(c, restored, 'empty@example.test')
        assert (await run(c, headers, a, action='reconcile')).json()['state'] == 'unknown'
        assert await balance(restored, owner) == 0


@pytest.mark.parametrize('point', ['saved', 'commit'])
async def test_result_saved_or_debited_recovers_without_new_post(app, tmp_path, monkeypatch, point):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await make_paid(app, c, headers)
        identifier = (await draft(c, headers))['id']
        await consent_all(c, headers, identifier)
        generator = app.state.commerce.postcards
        if point == 'saved':
            async def interrupted(*args, **kwargs):
                raise OSError('Simulated interruption after registry write')
            monkeypatch.setattr(generator, '_settle', interrupted)
        else:
            commit = generator.ledger.commit
            async def interrupted(*args, **kwargs):
                await commit(*args, **kwargs)
                raise OSError('Simulated interruption after ledger commit')
            monkeypatch.setattr(generator.ledger, 'commit', interrupted)
        error(await run(c, headers, identifier), 503, 'service_unavailable')
        assert (await c.get(ACCOUNT + '/works')).json()['items'] == []

    restored = await make_preview(tmp_path)
    async def forbidden(*args):
        pytest.fail('Recovery must not call a renderer')
    monkeypatch.setattr(restored.state.commerce.postcards.renderer, 'generate', forbidden)
    monkeypatch.setattr(restored.state.commerce.postcards.renderer, 'correct', forbidden)
    async with client(restored) as c:
        _, headers = await login(c, restored, 'empty@example.test')
        reply = await run(c, headers, identifier, action='reconcile')
        assert reply.status_code == 200, reply.text
        assert reply.json()['state'] == 'ready'
        assert await balance(restored, owner) == 0
        work = (await c.get(ACCOUNT + '/works')).json()['items'][0]
        assert work['order_id'] == identifier


async def test_integrity_binding_fixed_size_tamper_and_lifecycle(app):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await make_paid(app, c, headers)
        identifier = (await draft(c, headers))['id']
        await consent_all(c, headers, identifier)
        response = await run(c, headers, identifier)
        assert response.status_code == 200, response.text
        work = response.json()['work_id']
        path = ACCOUNT + '/works/' + work + '/content'
        pristine = (await c.get(path)).content
        generator = app.state.commerce.postcards
        row = await generator.store.read('postcard', owner, identifier)
        assert row['result_hash'] == hashlib.sha256(pristine).hexdigest()
        file = generator.media.directory / row['asset_id']
        file.chmod(0o600)
        file.write_bytes(bytes([pristine[0] ^ 1]) + pristine[1:])
        error(await c.get(path), 409, 'material_unavailable')
        file.write_bytes(pristine)
        assert (await c.get(path)).status_code == 200
        lifecycle = generator.media.lifecycle
        actor = Actor.from_web(owner)
        request = await lifecycle.submit(actor, Selection(Kind.RESTRICT, Scope.MATERIAL, work), str(uuid4()))
        await lifecycle.verify(actor, request.request_id, str(uuid4()))
        await lifecycle.restrict(actor, request.request_id, str(uuid4()))
        error(await c.get(path), 409, 'material_unavailable')

        request = await lifecycle.submit(actor, Selection(Kind.DELETE, Scope.MATERIAL, work), str(uuid4()))
        ref = request.request_id
        staff = {operator.role: operator for operator in lifecycle._operators}
        await lifecycle.verify(actor, ref, str(uuid4()))
        await lifecycle.review(staff[Role.REVIEWER], ref, str(uuid4()))
        await lifecycle.plan(staff[Role.REVIEWER], ref, str(uuid4()))
        await lifecycle.approve(staff[Role.APPROVER], ref, str(uuid4()))
        await lifecycle.start_simulation(staff[Role.EXECUTOR], ref, str(uuid4()))
        await lifecycle.record_simulation(staff[Role.EXECUTOR], ref, str(uuid4()), 1,
                                          Outcome.VERIFIED_TEST_REMOVAL, proof_ref=str(uuid4()))
        error(await c.get(path), 409, 'material_unavailable')


async def test_disabled_flags_do_not_expose_commerce_or_fixture_simulator(tmp_path):
    test = await make_preview(tmp_path, generation_enabled=False)
    async with client(test) as c:
        await login(c, test)
        assert (await c.get(ROOT + '/packages')).json()['generation_enabled'] is False
        error(await c.get(POSTCARD), 404, 'not_found')
    backend = test.state.commerce
    settings = replace(test.state.settings, web_commerce_enabled=False, web_prodamus_enabled=False,
                       payment_receipt_enforcement=False)
    with pytest.raises(ValueError, match='TEST commerce'):
        create_app(settings, sender=test.state.auth.sender, account_data_backend=backend.data,
                   privacy_backend=backend.web_privacy, commerce_backend=backend)
    disabled = create_app(settings, sender=test.state.auth.sender, account_data_backend=backend.data,
                          privacy_backend=backend.web_privacy)
    async with client(disabled) as c:
        error(await c.get(ROOT + '/packages'), 404, 'not_found')
        error(await c.post('/__account-test/payments/' + str(uuid4()),
                            headers={'Origin': settings.origin}, json={}), 404, 'not_found')
    assert '/__account-test/payments/{identifier}' not in test.openapi()['paths']
