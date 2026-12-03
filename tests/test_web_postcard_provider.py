"""Synthetic HTTP and storage contracts at the ordinary Web entry points."""

import asyncio
import base64
from dataclasses import replace
from email.parser import BytesParser
from email.policy import default
from io import BytesIO
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from image_service import postcard_prompt
from privacy.lifecycle.models import Kind, Scope, Selection
from privacy.models import Actor
from web.fixtures.account_server import make_preview
from web_api.commerce.provider import RESPONSE_LIMIT
from web_api.config import APISettings
from test_web_account_data import client, error, login
from test_web_postcard_upload import (
    ACCOUNT, EDITOR, WISH, action, consent_all, create, declare, grant, image_bytes, prepared, rights, status,
    trial, upload, url,
)


def openai_fixture(failure=None):
    calls = []
    output = BytesIO()
    Image.new('RGB', (1024, 1536), '#673e1f').save(output, 'PNG')
    encoded = base64.b64encode(output.getvalue()).decode()

    async def mock(request):
        calls.append(request)
        if request.url.path.endswith('/chat/completions'):
            text = json.loads(request.content)['messages'][1]['content']
            return httpx.Response(200, json={'choices': [{'finish_reason':'stop','message':{'content':text}}]})
        if failure:
            return await failure(request)
        return httpx.Response(200, json={'data': [{'b64_json': encoded}]})

    return httpx.MockTransport(mock), calls


async def enqueue(app, c):
    owner, headers = await login(c, app, 'empty@example.test')
    await trial(c, headers)
    draft = await prepared(c, headers)
    assert (await action(c, headers, draft)).status_code == 202
    return owner, headers, draft


async def test_exact_wire_contract_storage_and_owned_download(tmp_path):
    transport, calls = openai_fixture()
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport)
    async with client(app) as c, client(app) as other:
        owner, headers, draft = await enqueue(app, c)
        assert await app.state.postcard_worker.tick()
        result = await status(c, draft)
        assert result['state'] == 'ready', result
        assert await rights(app, owner) == 0
        source = await c.get(url(draft, '/preview'))
        assert source.status_code == 200
        assert [r.url.path for r in calls] == ['/v1/chat/completions', '/v1/images/edits']
        assert all(r.method == 'POST' and r.url.host == 'api.openai.com' and 'idempotency-key' not in r.headers for r in calls)
        assert len({r.headers['x-client-request-id'] for r in calls}) == 2
        assert json.loads(calls[0].content)['model'] == 'gpt-4o-mini'
        assert json.loads(calls[0].content)['messages'][1] == {'role': 'user', 'content': WISH}
        request = calls[1]
        multipart = BytesParser(policy=default).parsebytes(
            b'Content-Type: ' + request.headers['content-type'].encode() + b'\r\n\r\n' + request.content)
        parts = {part.get_param('name',header='content-disposition'):part for part in multipart.iter_parts()}
        values = {key: parts[key].get_payload(decode=True).decode() for key in parts if key != 'image'}
        assert values == {'model':'gpt-image-1','quality':'high','size':'1024x1536','prompt':postcard_prompt('mode_ny')}
        assert parts['image'].get_content_type() == 'image/webp'
        assert parts['image'].get_payload(decode=True) == source.content
        assert draft['id'].encode() not in request.content and WISH.encode() not in request.content

        work = ACCOUNT + '/works/' + result['work_id']
        first = await c.get(work + '/content')
        attachment = await c.get(work + '/download')
        assert first.content == attachment.content and first.content != source.content
        assert attachment.headers['content-disposition'] == 'attachment; filename="postcard.webp"'
        assert 'location' not in attachment.headers
        with Image.open(BytesIO(first.content)) as image:
            assert image.size == (1024,1536)
        assert (await c.get(work + '/content', headers={'Range':'bytes=0-19'})).content == first.content[:20]
        await login(other, app, 'guest@example.test')
        error(await other.get(work + '/download'), 404, 'not_found')
        assert len(calls) == 2
        media = app.state.commerce.postcards.private_media
        with media.storage._db() as db:
            assert {tuple(row) for row in db.execute('SELECT owner_namespace,owner_id,order_id,owner_access FROM media_objects')} == {
                ('account', owner, draft['id'], 'order')}
            assert db.execute('SELECT COUNT(*) FROM media_objects WHERE state="ready"').fetchone()[0] == 2
        assert not list(media.cache.iterdir())


@pytest.mark.parametrize(('case','expected'), [
    ('reject','provider_rejected'), ('moderation','provider_moderation'), ('config','provider_configuration'),
    ('rate','provider_rate_limit'), ('timeout','provider_timeout'), ('lost','provider_unknown'),
    ('broken','provider_invalid_response'), ('size','provider_invalid_response'), ('url','provider_invalid_response'),
])
async def test_provider_failures_never_retry_and_keep_reserve(tmp_path, case, expected):
    async def failure(request):
        if case == 'timeout':
            raise httpx.ReadTimeout('synthetic', request=request)
        if case == 'lost':
            raise httpx.ReadError('synthetic', request=request)
        if case in ('reject','moderation','config','rate'):
            statuses = {'reject':422,'moderation':400,'config':401,'rate':429}
            return httpx.Response(statuses[case], json={'error': {'code': 'moderation_blocked' if case=='moderation' else 'synthetic'}})
        if case == 'size':
            return httpx.Response(200, headers={'Content-Length':str(RESPONSE_LIMIT+1)}, json={})
        data = {'url': 'https://never.invalid/image'} if case == 'url' else {'b64_json': 'invalid'}
        return httpx.Response(200, json={'data':[data]})

    transport, calls = openai_fixture(failure)
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport)
    async with client(app) as c:
        owner, headers, draft = await enqueue(app, c)
        assert await app.state.postcard_worker.tick()
        result = await status(c, draft)
        state = 'blocked' if case == 'moderation' else 'unknown'
        assert (result['state'],result['error']) == (state,expected)
        assert await rights(app, owner) == (1 if state == 'blocked' else 0)
        assert (await action(c, headers, draft, 'reconcile')).json()['state'] == state
        assert (await action(c, headers, draft)).status_code == 202
        assert not await app.state.postcard_worker.tick()
        assert len(calls) == 2
        assert (await c.get(ACCOUNT + '/works')).json()['items'] == []


@pytest.mark.parametrize(('point','recovered'), [('before_put',False), ('after_put',True), ('head',False), ('get',False)])
async def test_private_media_failure_and_recovery_uses_one_operation(tmp_path, point, recovered):
    transport, calls = openai_fixture()
    writes, active = [], False

    def fault(stage, value):
        if stage == 'before_put':
            writes.append(stage)
        if active and stage == point:
            if stage == 'head':
                return {**value, 'ContentType':'image/jpeg'} if len(writes) > 1 else value
            if stage == 'get':
                return {**value, 'Body': BytesIO(b'x' * value['ContentLength'])} if len(writes) > 1 else value
            raise OSError('synthetic')
        return value

    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport, s3_fault=fault)
    async with client(app) as c:
        owner, _, draft = await enqueue(app, c)
        active = True
        assert await app.state.postcard_worker.tick()
        current = await status(c, draft)
        assert current['state'] == ('ready' if recovered else 'unknown'), current
        assert len(calls) == 2 and len(writes) == 2
        assert await rights(app, owner) == 0
    restored = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport)
    async with client(restored) as c:
        _, headers = await login(c, restored, 'empty@example.test')
        result = (await action(c, headers, draft, 'reconcile')).json()
        assert result['state'] == ('unknown' if point == 'before_put' else 'ready'), result
        assert len(calls) == 2


@pytest.mark.parametrize('point', ['after_marker', 'after_put', 'after_commit'])
async def test_restarts_after_marker_put_or_commit(tmp_path, monkeypatch, point):
    transport, calls = openai_fixture()
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport)
    postcards = app.state.commerce.postcards
    async with client(app) as c:
        owner, _, draft = await enqueue(app, c)

        async def stop(*args, **kwargs):
            raise asyncio.CancelledError

        if point == 'after_marker':
            monkeypatch.setattr(postcards.editor_provider, 'generate_editor', stop)
        elif point == 'after_put':
            monkeypatch.setattr(postcards, '_settle', stop)
        else:
            commit = postcards.ledger.commit
            async def finish(*args, **kwargs):
                await commit(*args, **kwargs)
                await stop()
            monkeypatch.setattr(postcards.ledger, 'commit', finish)
        with pytest.raises(asyncio.CancelledError):
            await app.state.postcard_worker.tick()

    seen = len(calls)
    restored = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport)
    assert await restored.state.postcard_worker.tick()
    async with client(restored) as c:
        await login(c, restored, 'empty@example.test')
        current = await status(c, draft)
        assert current['state'] == ('unknown' if point == 'after_marker' else 'ready')
        assert await rights(restored, owner) == 0
    assert len(calls) == seen


@pytest.mark.parametrize('point', ['before_dispatch','after_marker','corrupt_source','registry_loss'])
async def test_recheck_source_authority_and_permissions_before_each_post(tmp_path, monkeypatch, point):
    transport, calls = openai_fixture()
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport)
    worker, postcards = app.state.postcard_worker, app.state.commerce.postcards
    async with client(app) as c:
        owner, headers, draft = await enqueue(app, c)
        if point == 'before_dispatch':
            await grant(c, headers, draft, 'personal_data_processing', 'revoke')
        if point == 'after_marker':
            generate = postcards.editor_provider.generate_editor
            async def revoke_then_run(*args, **kwargs):
                await grant(c, headers, draft, 'photo_processing', 'revoke')
                return await generate(*args, **kwargs)
            monkeypatch.setattr(postcards.editor_provider, 'generate_editor', revoke_then_run)
        if point == 'corrupt_source':
            media = postcards.private_media
            with media.storage._db() as db:
                asset = db.execute('SELECT id FROM media_objects').fetchone()[0]
            object_body = media.storage.client.root / asset / 'body'
            original_size = object_body.stat().st_size
            object_body.chmod(0o600)
            object_body.write_bytes(b'x' * original_size)
        if point == 'registry_loss':
            registry = postcards.private_media.storage.path
            registry.rename(registry.with_suffix('.unavailable'))
        assert await worker.tick()
        current = await status(c, draft)
        assert current['state'] == ('unknown' if point == 'after_marker' else 'blocked')
        assert len(calls) == int(point == 'after_marker')
        assert await rights(app, owner) == (0 if point == 'after_marker' else 1)


async def old_revoke(c, headers, draft):
    available = await c.get(url(draft, '/withdrawals'))
    assert available.status_code == 200, available.text
    permission = next(item for item in available.json()['items'] if item['permission'] == 'photo_processing')
    document = {key:permission['withdrawal_document'][key] for key in ('id','version','sha256')}
    assert permission['document'] is None and permission['allowed'] is False
    response = await c.post(url(draft, '/permissions/challenge'), headers=headers,
        json={'document':document,'permission':permission['permission'],'action':'revoke'})
    assert response.status_code == 200, response.text
    result = await c.post(url(draft,'/permissions/withdraw'),headers=headers,json={'challenge':response.json()['challenge']})
    assert result.status_code == 200, result.text
    assert all(item['permission']!='photo_processing' for item in (await c.get(url(draft,'/withdrawals'))).json()['items'])
    return document


async def test_expired_and_replaced_material_can_only_withdraw(tmp_path):
    now = [1_800_000_000]
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, clock=lambda: now[0])
    async with client(app) as c, client(app) as other:
        _, headers = await login(c, app, 'empty@example.test')
        original = await prepared(c, headers)
        fresh = await declare(c, headers, original, previous_slot=original['slot'])
        await consent_all(c, headers, fresh)
        assert (await c.get(f"{EDITOR}/{original['id']}/withdrawal-slots")).json()['slots'] == [original['slot']]
        reference = await old_revoke(c, headers, original)
        assert all(permission['allowed'] for permission in (await c.get(url(fresh,'/permissions'))).json()['items'])
        error(await c.post(url(original,'/permissions/challenge'),headers=headers,json={
            'document':reference,'permission':'photo_processing','action':'grant'}),409,'photo_slot_changed')
        now[0] = fresh['expires_at'] + 1
        error(await c.get(url(fresh,'/permissions')),409,'draft_unavailable')
        await old_revoke(c, headers, fresh)
        _, theirs = await login(other,app,'guest@example.test')
        error(await other.get(url(fresh,'/withdrawals'),headers=theirs),404,'not_found')


async def test_corrupt_job_retries_locally_without_blocking_following_order(tmp_path, monkeypatch):
    now = [1_800_000_000]
    transport, calls = openai_fixture()
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, clock=lambda:now[0], ai_transport=transport)
    worker = app.state.postcard_worker
    async with client(app) as c:
        _, headers, broken = await enqueue(app, c)
        ready = await prepared(c, headers)
        assert (await action(c, headers, ready)).status_code == 202
        read = worker.editor.read
        async def corrupt(owner, identifier):
            if identifier == broken['id']:
                raise ValueError('synthetic broken job')
            return await read(owner, identifier)
        with monkeypatch.context() as m:
            m.setattr(worker.editor,'read',corrupt)
            assert await worker.tick()
            assert await worker.tick()
            assert (await status(c, ready))['state'] == 'ready'
            for delay in (1, 2):
                now[0] += delay
                assert await worker.tick()
        assert (await status(c, broken))['error'] == 'reconciliation_required'
        assert not await worker.tick()
        assert len(calls) == 2


async def test_local_source_and_result_hold_rechecked_on_download(tmp_path):
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True)
    async with client(app) as c:
        owner, _, draft = await enqueue(app, c)
        assert await app.state.postcard_worker.tick()
        result = await status(c, draft)
        ref = ACCOUNT + '/works/' + result['work_id'] + '/download'
        assert (await c.get(ref)).status_code == 200
        lifecycle = app.state.account_data.media.lifecycle
        actor = Actor.from_web(owner)
        request = await lifecycle.submit(actor, Selection(Kind.RESTRICT, Scope.MATERIAL, draft['slot']), str(uuid4()))
        await lifecycle.verify(actor,request.request_id,str(uuid4()))
        await lifecycle.restrict(actor,request.request_id,str(uuid4()))
        error(await c.get(ref),409,'material_unavailable')


async def test_mock_cannot_leak_into_production_or_fall_back(tmp_path):
    production = APISettings(tmp_path/'accounts.sqlite3', b'x'*32)
    for flag in ('web_postcard_ai_enabled','web_postcard_private_media_enabled','web_postcard_provider_mock'):
        with pytest.raises(ValueError):
            replace(production, **{flag:True})
    with pytest.raises(ValueError):
        await make_preview(tmp_path, provider_mock=True)
    await make_preview(tmp_path, upload_enabled=True, provider_mock=True)
    with pytest.raises(ValueError, match='requires its private provider'):
        await make_preview(tmp_path, upload_enabled=True)


async def test_text_loss_never_sends_photo_or_retries(tmp_path):
    calls = []
    def lost(request):
        calls.append(request.url.path)
        raise httpx.ReadError('synthetic lost reply', request=request)
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=httpx.MockTransport(lost))
    async with client(app) as c:
        owner, headers, draft = await enqueue(app, c)
        assert await app.state.postcard_worker.tick()
        assert (await status(c, draft))['error'] == 'provider_unknown'
        assert (await action(c, headers, draft, 'reconcile')).json()['state'] == 'unknown'
        assert calls == ['/v1/chat/completions']
        assert await rights(app, owner) == 0


async def test_upload_put_does_not_lock_sqlite_and_revoke_fences_attachment(tmp_path):
    from threading import Event

    entered, resume = Event(), Event()
    def delayed(stage, value):
        if stage == 'before_put':
            entered.set()
            if not resume.wait(timeout=10):
                raise OSError('synthetic')
        return value

    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, s3_fault=delayed)
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        draft = await declare(c, headers, await create(c, headers))
        await consent_all(c, headers, draft)
        reply = asyncio.create_task(upload(c, headers, draft, image_bytes()))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await asyncio.wait_for(create(c, headers), 3)
            await asyncio.wait_for(grant(c, headers, draft, 'photo_processing', 'revoke'), 3)
        finally:
            resume.set()
        error(await reply, 409, 'photo_permission_required')
        assert not (await status(c, draft))['photo_ready']


async def test_source_put_response_loss_can_verify_same_operation(tmp_path):
    writes = []
    def fault(stage, value):
        if stage == 'after_put':
            writes.append(stage)
            raise OSError('synthetic lost PUT reply')
        return value

    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, s3_fault=fault)
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        draft = await declare(c, headers, await create(c, headers))
        await consent_all(c, headers, draft)
        raw = image_bytes()
        error(await upload(c, headers, draft, raw), 503, 'material_unavailable')
        assert not (await status(c, draft))['photo_ready']
        assert (await upload(c, headers, draft, raw)).status_code == 200
        assert (await c.get(url(draft, '/preview'))).status_code == 200
        assert writes == ['after_put']


async def test_busy_business_write_rechecks_after_local_contention(tmp_path, monkeypatch):
    from contextlib import contextmanager
    import sqlite3
    from threading import Event

    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True)
    store = app.state.commerce.store
    attempted_while_busy = Event()
    real = store.write_in_privacy_executor

    @contextmanager
    def observe_busy():
        try:
            with real() as db:
                yield db
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                attempted_while_busy.set()
            raise

    monkeypatch.setattr(store, 'write_in_privacy_executor', observe_busy)
    async with client(app) as c:
        _, headers = await login(c,app,'empty@example.test')
        draft = await create(c,headers)
        async with store.write():
            pending = asyncio.create_task(declare(c,headers,draft))
            assert await asyncio.to_thread(attempted_while_busy.wait,5)
        assert (await pending)['slot'] is not None
