"""Synthetic ASGI requests against the existing session and Privacy Core contracts."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import socket
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from privacy import DocumentRegistry, PrivacyService
from privacy.errors import RegistryUnavailable
from privacy.models import Actor, Permission, Purpose, Scope
from privacy.registry_executor import RegistryExecutor
from privacy.repository import WorkingPrivacyRepository
from web_api.app import create_app
from web_api.config import APISettings
from web_api.privacy_backend import SyntheticWebPrivacy, WebPilotRepository
from test_account_linking import link_env, read
from test_max_link_api import ORIGIN, logged
from test_privacy_gates import owned_working, working


BASE = '/api/v1/account/privacy'
MARKETING = Permission.MARKETING.value
ANALYTICS = Permission.ANALYTICS.value


def publish(repository, permission, version='TEST-1', *, activate=True):
    documents = DocumentRegistry(repository)
    item = documents.register_draft(permission, version, 'ru', 'TEST фикстура\n\nТочный текст  \n')
    if activate:
        documents.approve(item.reference.document_id)
        item = documents.activate(item.reference.document_id)
    return item


@pytest.fixture
def env(link_env, tmp_path):
    folder = tmp_path / 'web-fixture'
    folder.mkdir(mode=0o700)
    repository = WebPilotRepository.initialize(folder / 'test-registry.sqlite3')
    docs = {permission: publish(repository, permission) for permission in Permission}
    settings = APISettings(database=link_env.path, secret=link_env.auth.settings.secret, environment='test',
                           max_linking_enabled=True, linking_secret=link_env.settings.secret,
                           web_privacy_enabled=True)
    return SimpleNamespace(auth=link_env, repository=repository, docs=docs, settings=settings,
                           backend=SyntheticWebPrivacy(repository))


def client(env, *, settings=None, backend=True):
    app = create_app(settings or env.settings, sender=env.auth.sender, auth_settings=env.auth.auth.settings,
                     clock=env.auth.clock, privacy_backend=env.backend if backend else None)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('203.0.113.1', 1234)),
                             base_url=ORIGIN)


def reference(document):
    return {'id': document.reference.document_id, 'version': document.reference.version,
            'sha256': document.reference.sha256}


async def challenge(c, headers, document, action='grant'):
    reply = await c.post(BASE + '/challenge', headers=headers, json={
        'permission': document.kind, 'document': reference(document), 'action': action,
    })
    assert reply.status_code == 200, reply.text
    return reply.json()['challenge']


async def decide(c, headers, token, *, suffix='/decision'):
    return await c.post(BASE + suffix, headers=headers, json={'challenge': token})


async def statuses(c):
    response = await c.get(BASE + '/status')
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    return {item['permission']: item for item in response.json()['permissions']}


def error(response, code, status):
    assert response.status_code == status, response.text
    assert response.json() == {'error': {'code': code}}
    assert response.headers['cache-control'] == 'no-store'


async def test_get_document_status_and_no_implicit_consents_or_network(env, monkeypatch):
    def network_forbidden(*args, **kwargs):
        raise AssertionError('Network I/O attempted in a Web Privacy fixture.')

    monkeypatch.setattr(socket.socket, 'connect', network_forbidden)
    async with client(env) as c:
        await logged(c, env.auth)
        initial = await statuses(c)
        assert set(initial) == {item.value for item in Permission}
        assert all(not item['allowed'] for item in initial.values())
        assert initial[MARKETING]['state'] == 'not_provided'
        assert initial[ANALYTICS]['scope'] == {'kind': 'global', 'purpose': 'browser_analytics'}
        assert initial[Permission.PHOTO]['state'] == 'scope_unavailable'
        items = (await c.get(BASE + '/documents')).json()['documents']
        assert len(items) == 8 and 'text' not in items[0]
        record = (await c.get(BASE + '/documents/' + env.docs[Permission.MARKETING].reference.document_id)).json()
        assert record['text'] == env.docs[Permission.MARKETING].text
        assert sha256(record['text'].encode()).hexdigest() == record['sha256']
        assert (await c.get(BASE + '/history')).json() == {'events': [], 'next_before': None}
        assert (await c.get(BASE + '/deletion-info')).json()['available'] is False
        assert len(env.auth.sender.messages) == 1


@pytest.mark.parametrize('condition', ['missing', 'expired', 'revoked'])
async def test_session_required_for_reads_and_mutations(env, condition):
    async with client(env) as c:
        if condition == 'missing':
            headers = {'Origin': ORIGIN}
        else:
            headers = await logged(c, env.auth)
            if condition == 'expired':
                env.auth.clock.now += 31 * 86400
            else:
                await env.auth.auth.logout(c.cookies.get(env.settings.session_cookie))
        error(await c.get(BASE + '/history'), 'unauthenticated', 401)
        error(await decide(c, headers, str(uuid4())), 'unauthenticated', 401)


@pytest.mark.parametrize(('case', 'code', 'status'), [
    ('origin', 'origin_denied', 403), ('no-origin', 'origin_denied', 403),
    ('csrf', 'csrf_denied', 403), ('duplicate-cookie', 'invalid_request', 400),
    ('body-account', 'invalid_request', 422), ('query-account', 'invalid_request', 422),
    ('material', 'invalid_request', 422), ('scope', 'access_denied', 403),
    ('oversize', 'body_too_large', 413), ('purpose', 'invalid_request', 422),
])
async def test_http_boundaries_and_scope_denial(env, case, code, status):
    async with client(env) as c:
        headers = await logged(c, env.auth)
        doc = env.docs[Permission.MARKETING]
        body = {'permission': doc.kind, 'document': reference(doc), 'action': 'grant'}
        url = BASE + '/challenge'
        if case == 'origin':
            headers['Origin'] = 'https://app.wish-bot.ru.example.test'
        elif case == 'no-origin':
            del headers['Origin']
        elif case == 'csrf':
            headers['X-CSRF-Token'] = 'f' * 64
        elif case == 'duplicate-cookie':
            name = env.settings.session_cookie
            cookie = c.cookies.get(name)
            headers['Cookie'] = f'{name}={cookie}; {name}={cookie}'
        elif case == 'body-account':
            body['account_id'] = str(uuid4())
        elif case == 'query-account':
            url += '?account_id=' + str(uuid4())
        elif case == 'material':
            body['scope'] = {'kind': 'material', 'material_id': str(uuid4())}
        elif case == 'scope':
            doc = env.docs[Permission.THIRD_PARTY_PHOTO]
            body.update(permission=doc.kind, document=reference(doc), action='attest')
        elif case == 'oversize':
            body['extra'] = 'x' * 5000
        elif case == 'purpose':
            body['purpose'] = 'offline_conversions'
        error(await c.post(url, headers=headers, json=body), code, status)


async def test_rotation_retired_visibility_owned_history_and_foreign_challenge(env):
    doc = env.docs[Permission.MARKETING]
    async with client(env) as alice, client(env) as bob:
        ah = await logged(alice, env.auth)
        bh = await logged(bob, env.auth, 'bob@example.test')
        alice_id = (await alice.get('/api/v1/me')).json()['id']
        # Arbitrary identity headers have no effect on the authenticated subject.
        token = await challenge(alice, {**ah, 'X-Account-ID': str(uuid4())}, doc)
        error(await decide(bob, {**bh, 'X-Account-ID': alice_id}, token), 'access_denied', 403)
        first = await decide(alice, ah, token)
        assert first.status_code == 200, first.text
        assert first.json()['current']['allowed'] is True
        unused = await challenge(alice, ah, doc)
        publish(env.repository, Permission.MARKETING, 'TEST-2')
        error(await decide(alice, ah, unused), 'document_changed', 409)
        assert (await statuses(alice))[MARKETING]['state'] == 'reconfirmation_required'
        retired = BASE + '/documents/' + doc.reference.document_id
        assert (await alice.get(retired)).json()['status'] == 'retired'
        error(await bob.get(retired), 'access_denied', 404)
        error(await bob.get(BASE + '/history', params={'before': first.json()['receipt']['id']}), 'access_denied', 403)
        assert (await bob.get(BASE + '/history')).json()['events'] == []
        assert (await alice.get(BASE + '/history', params={'before': first.json()['receipt']['id']})).json()['events'] == []


async def test_two_tabs_replay_and_withdrawal_invalidate_old_grant_across_restart(env):
    doc = env.docs[Permission.MARKETING]
    async with client(env) as first, client(env) as second:
        ah = await logged(first, env.auth)
        env.auth.clock.now += 60
        bh = await logged(second, env.auth)
        token = await challenge(first, ah, doc)
        replies = await asyncio.gather(decide(first, ah, token), decide(second, bh, token))
        assert sorted(reply.json()['replayed'] for reply in replies) == [False, True]
        assert replies[0].json()['receipt'] == replies[1].json()['receipt']
        original = replies[0].json()['receipt']
        late = await challenge(first, ah, doc)
        withdraw = await challenge(first, ah, doc, 'revoke')
        error(await decide(first, ah, withdraw), 'access_denied', 403)
        result = await decide(first, ah, withdraw, suffix='/withdraw')
        assert result.json()['current']['state'] == 'withdrawn'
        error(await decide(second, bh, late), 'access_denied', 403)
        assert (await first.get(BASE + '/history', params={'limit': 1})).json()['next_before'] == result.json()['receipt']['id']
        error(await first.get(BASE + '/history?limit=1&limit=2'), 'invalid_request', 422)
        error(await first.get(BASE + '/history?account_id=' + str(uuid4())), 'invalid_request', 422)
        session = first.cookies.get(env.settings.session_cookie)

    reopened = replace_env(env, backend=SyntheticWebPrivacy(WebPilotRepository(env.repository.path)))
    async with client(reopened) as after:
        after.cookies.set(env.settings.session_cookie, session, domain='app.wish-bot.ru', path='/')
        replay = (await decide(after, ah, token)).json()
        assert replay['replayed'] is True and replay['receipt'] == original
        assert replay['current']['state'] == 'withdrawn' and not replay['current']['allowed']
        assert len((await after.get(BASE + '/history')).json()['events']) == 2


def replace_env(env, **overrides):
    return SimpleNamespace(**(vars(env) | overrides))


async def test_unused_expired_challenge_and_action_not_valid_for_category(env, monkeypatch):
    from privacy import service as core

    async with client(env) as c:
        headers = await logged(c, env.auth)
        doc = env.docs[Permission.TERMS]
        invalid = await c.post(BASE + '/challenge', headers=headers, json={
            'permission': doc.kind, 'document': reference(doc), 'action': 'grant',
        })
        error(invalid, 'invalid_request', 422)
        token = await challenge(c, headers, doc, 'accept')
        future = core._now() + timedelta(minutes=4)
        monkeypatch.setattr(core, '_now', lambda: future)
        error(await decide(c, headers, token), 'challenge_expired', 409)
        assert (await c.get(BASE + '/history')).json()['events'] == []


async def test_max_link_does_not_copy_consents_or_affect_finances(env):
    doc = env.docs[Permission.MARKETING]
    analytics = env.docs[Permission.ANALYTICS]
    max_actor = Actor.from_max(1001)
    core = PrivacyService(env.repository)
    core.confirm(max_actor, doc.kind, Scope(), doc.reference, str(uuid4()))
    offline = Scope(purpose=Purpose.OFFLINE_CONVERSIONS)
    core.confirm(max_actor, analytics.kind, offline, analytics.reference, str(uuid4()))
    snapshot = {table: read(env.auth.path, f'SELECT * FROM {table}') for table in ('users', 'payment_orders')}
    async with client(env) as c:
        headers = await logged(c, env.auth)
        start = (await c.post('/api/v1/account/max-link/start', headers=headers, json={})).json()
        key = start['operation']['operation_id']
        await env.auth.service.claim_from_max(1001, start['code'])
        await env.auth.service.confirm_from_max(1001, key)
        assert (await c.post('/api/v1/account/max-link/confirm', headers=headers, json={'operation_id': key})).json()[
            'operation']['status'] == 'completed'
        assert (await c.get(BASE + '/history')).json()['events'] == []
        assert not (await statuses(c))[MARKETING]['allowed']

        token = await challenge(c, headers, doc, 'decline')
        assert (await decide(c, headers, token)).json()['current']['state'] == 'declined'
        assert (await statuses(c))[ANALYTICS]['state'] == 'not_provided'
        token = await challenge(c, headers, analytics)
        assert (await decide(c, headers, token)).json()['current']['allowed']
        assert (await statuses(c))[MARKETING]['state'] == 'declined'
    assert core.allows_marketing_messages(max_actor) and core.allows_offline_conversions(max_actor)
    assert len(core.history(max_actor)) == 2
    assert snapshot == {table: read(env.auth.path, f'SELECT * FROM {table}') for table in snapshot}


@pytest.fixture
def executor(monkeypatch):
    worker = RegistryExecutor()
    monkeypatch.setattr('web_api.privacy_backend.run_synthetic', worker.run)
    yield worker
    worker.close()


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.001)


async def test_withdrawal_has_reserved_queue_and_commits_before_ordinary_work(env, executor):
    doc = env.docs[Permission.MARKETING]
    async with client(env) as c:
        headers = await logged(c, env.auth)
        actor = Actor.from_web((await c.get('/api/v1/me')).json()['id'])
        assert (await decide(c, headers, await challenge(c, headers, doc))).status_code == 200
        entered, release = Event(), Event()

        def slow():
            entered.set()
            assert release.wait(5)

        running = executor.submit(slow)
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            pending = [executor.submit(env.backend.service.allows_marketing_messages, actor) for _ in range(4)]
            error(await c.get(BASE + '/status'), 'rate_limited', 429)
            issue = asyncio.create_task(challenge(c, headers, doc, 'revoke'))
            await wait_until(executor.withdrawal_pending)
        finally:
            release.set()
        token = await issue
        await asyncio.wrap_future(running)
        assert all([await asyncio.wrap_future(item) for item in pending])
        # A blocked worker and four ordinary snapshots during withdrawal itself.
        entered.clear()
        release.clear()
        running = executor.submit(slow)
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            pending = [executor.submit(env.backend.service.allows_marketing_messages, actor) for _ in range(4)]
            request = asyncio.create_task(decide(c, headers, token, suffix='/withdraw'))
            await wait_until(executor.withdrawal_pending)
        finally:
            release.set()
        response = await request
        assert response.json()['current']['state'] == 'withdrawn'
        assert not any([await asyncio.wrap_future(item) for item in pending])


async def test_logout_after_acceptance_before_worker_runs_denies_mutation(env, executor):
    doc = env.docs[Permission.MARKETING]
    async with client(env) as c:
        headers = await logged(c, env.auth)
        token = await challenge(c, headers, doc)
        entered, release = Event(), Event()

        def slow():
            entered.set()
            assert release.wait(5)

        running = executor.submit(slow)
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            decision = asyncio.create_task(decide(c, headers, token))
            await wait_until(lambda: bool(executor._queues[False]))
            await env.auth.auth.logout(c.cookies.get(env.settings.session_cookie))
        finally:
            release.set()
        error(await decision, 'unauthenticated', 401)
        await asyncio.wrap_future(running)
        with env.repository._transaction() as db:
            assert db.execute('SELECT COUNT(*) FROM consent_events').fetchone() == (0,)


async def test_cancelled_browser_waiter_does_not_cancel_a_queued_withdrawal(env, executor):
    doc = env.docs[Permission.MARKETING]
    async with client(env) as c:
        headers = await logged(c, env.auth)
        assert (await decide(c, headers, await challenge(c, headers, doc))).status_code == 200
        token = await challenge(c, headers, doc, 'revoke')
        entered, release = Event(), Event()

        def slow():
            entered.set()
            assert release.wait(5)

        running = executor.submit(slow)
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            request = asyncio.create_task(decide(c, headers, token, suffix='/withdraw'))
            await wait_until(executor.withdrawal_pending)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        finally:
            release.set()
        await asyncio.wrap_future(running)
        replay = await decide(c, headers, token, suffix='/withdraw')
        assert replay.json()['replayed'] is True
        assert replay.json()['current']['state'] == 'withdrawn'


async def test_failed_withdrawal_does_not_acknowledge_or_append_event(env, monkeypatch):
    from privacy import journal_checkpoint

    async with client(env) as c:
        headers = await logged(c, env.auth)
        doc = env.docs[Permission.MARKETING]
        assert (await decide(c, headers, await challenge(c, headers, doc))).status_code == 200
        token = await challenge(c, headers, doc, 'revoke')

        def failed(*args):
            raise OSError('TEST storage failure, never expose this.')

        with monkeypatch.context() as m:
            m.setattr(journal_checkpoint, '_replace_checkpoint', failed)
            error(await decide(c, headers, token, suffix='/withdraw'), 'withdrawal_unconfirmed', 503)
        assert len((await c.get(BASE + '/history')).json()['events']) == 1


@pytest.mark.parametrize('damage', ['missing', 'checkpoint', 'partial'])
async def test_unavailable_fixture_registry_fails_closed(env, damage, tmp_path):
    if damage == 'partial':
        from privacy.repository import _create_anchor

        path = tmp_path / 'partial.sqlite3'
        path.touch(mode=0o600)
        _create_anchor(path, str(uuid4()))
        with pytest.raises(RegistryUnavailable):
            WebPilotRepository(path)
        return
    async with client(env) as c:
        await logged(c, env.auth)
        path = env.repository.path
        if damage == 'missing':
            path.unlink()
        else:
            path.with_name(path.name + '.journals-checkpoint').write_bytes(b'incomplete')
        error(await c.get(BASE + '/status'), 'privacy_unavailable', 503)


async def test_disabled_flag_and_missing_fixture_preserve_existing_routes(env, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError('Disabled Privacy entered its executor.')

    monkeypatch.setattr('web_api.privacy_backend.run_synthetic', unexpected)
    async with client(env, settings=replace(env.settings, web_privacy_enabled=False)) as c:
        await logged(c, env.auth)
        assert (await c.get('/api/v1/me')).status_code == 200
        assert (await c.get('/api/v1/account/identities')).status_code == 200
        assert (await c.get('/api/v1/account/max-link/status')).status_code == 200
        error(await c.get(BASE + '/status'), 'not_found', 404)
    env.auth.clock.now += 60
    async with client(env, backend=False) as c:
        await logged(c, env.auth)
        error(await c.get(BASE + '/status'), 'privacy_unavailable', 503)


async def test_fixture_authority_rejects_working_and_non_test_documents(env, owned_working, monkeypatch):
    from privacy import repository as core
    from privacy.analytics_gate import allows_offline
    from privacy.gate_settings import GatePolicy
    from privacy.marketing_gate import MessageKind, allows_max_message
    from test_privacy_gates import USER

    with pytest.raises(RegistryUnavailable):
        WorkingPrivacyRepository(env.repository.path)
    with pytest.raises(ValueError):
        SyntheticWebPrivacy(owned_working)
    with pytest.raises(RegistryUnavailable):
        DocumentRegistry(env.repository).register_draft(Permission.TERMS, '1', 'ru', 'Real-looking text.')
    with pytest.raises(ValueError):
        create_app(replace(env.settings, environment='production'), sender=SimpleNamespace(send=lambda _: None),
                   privacy_backend=env.backend)

    with monkeypatch.context() as m:
        m.setenv('PRIVACY_WORKING_REGISTRY', str(env.repository.path))
        assert not await allows_max_message(USER, MessageKind.MARKETING)
        assert not await allows_offline(GatePolicy.from_env('ANALYTICS'), USER)

    def never(*args, **kwargs):
        pytest.fail('Web attempted to enter SQLite under a working-owner lease.')

    monkeypatch.setattr(core, '_connect', never)
    with pytest.raises(RegistryUnavailable):
        WebPilotRepository(owned_working.path)


async def test_grant_personal_data_accept_terms_and_bound_challenge_budget(env):
    async with client(env) as c:
        headers = await logged(c, env.auth)
        for permission, action in ((Permission.PERSONAL_DATA, 'grant'), (Permission.TERMS, 'accept')):
            token = await challenge(c, headers, env.docs[permission], action)
            result = await decide(c, headers, token)
            assert result.json()['receipt']['action'] == action
            assert result.json()['current']['allowed'] is True
        assert (await statuses(c))[Permission.TERMS]['withdraw_document'] is None
        doc = env.docs[Permission.MARKETING]
        for _ in range(12):
            await challenge(c, headers, doc)
        reply = await c.post(BASE + '/challenge', headers=headers, json={
            'permission': MARKETING, 'document': reference(doc), 'action': 'grant',
        })
        error(reply, 'rate_limited', 429)
