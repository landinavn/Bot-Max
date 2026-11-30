"""Verification entirely on generated test images and local fixture accounts."""

import asyncio
from contextlib import closing
from io import BytesIO
import os
import sqlite3
import struct
from threading import Event
from uuid import uuid4
from zlib import crc32

import pytest
from PIL import Image, PngImagePlugin

from privacy.lifecycle.models import Kind, Scope, Selection
from privacy.models import Actor
from web.fixtures.account_server import TEST_ORIGIN, make_preview
from web_api.commerce import upload_storage
from web_api.commerce.upload_storage import RAW_LIMIT
from web_api.config import APISettings
from test_web_account_data import client, error, login

EDITOR = '/api/v1/commerce/editor'
ACCOUNT = '/api/v1/account'
WISH = 'Пусть этой зимой будет светло.\nС Новым годом! <b>TEST</b>'


@pytest.fixture
async def app(tmp_path):
    return await make_preview(tmp_path, upload_enabled=True)


def image_bytes(kind='PNG', *, color='#d2c3a4', size=(160, 96), metadata=False):
    pic = Image.new('RGB', size, color)
    options = {}
    if metadata:
        exif = pic.getexif()
        exif[274] = 6
        exif[270] = 'synthetic metadata'
        exif[315] = 'TEST-only author'
        options['exif'] = exif.tobytes()
        if kind == 'PNG':
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text('Comment', 'TEST-only metadata')
            options['pnginfo'] = metadata
        if kind == 'WEBP':
            options['xmp'] = b'<test>removed</test>'
    with BytesIO() as output:
        pic.save(output, format=kind, **options)
        return output.getvalue()


def image_type(kind):
    return 'image/' + kind.lower()


async def create(c, headers, *, name='winter'):
    response = await c.post(EDITOR, headers=headers, json={'theme': name, 'idempotency_key': str(uuid4())})
    assert response.status_code == 200, response.text
    return response.json()


async def declare(c, headers, draft, **extra):
    response = await c.post(EDITOR + '/' + draft['id'] + '/photo-scope', headers=headers,
                            json={'subject': 'own_adult', **extra})
    assert response.status_code == 200, response.text
    return response.json()


def url(draft, suffix=''):
    return EDITOR + '/' + draft['id'] + '/photo/' + draft['slot'] + suffix


async def grant(c, headers, draft, permission, action):
    endpoint = url(draft, '/permissions')
    response = await c.get(endpoint)
    assert response.status_code == 200, response.text
    doc = next(entry for entry in response.json()['items'] if entry['permission'] == permission)
    reference = doc['withdrawal_document' if action == 'revoke' else 'document']
    response = await c.post(endpoint + '/challenge', headers=headers, json={
        'document': {key: reference[key] for key in ('id', 'version', 'sha256')},
        'permission': permission, 'action': action,
    })
    assert response.status_code == 200, response.text
    result = await c.post(endpoint + ('/withdraw' if action == 'revoke' else '/decision'),
                          headers=headers, json={'challenge': response.json()['challenge']})
    assert result.status_code == 200, result.text
    return result.json()


async def consent_all(c, headers, draft):
    await grant(c, headers, draft, 'personal_data_processing', 'grant')
    await grant(c, headers, draft, 'photo_processing', 'grant')
    await grant(c, headers, draft, 'terms_acceptance', 'accept')


async def upload(c, headers, draft, data, mime='image/png'):
    return await c.post(url(draft), headers={**headers, 'Content-Type': mime}, content=data)


async def prepared(c, headers):
    draft = await declare(c, headers, await create(c, headers))
    await consent_all(c, headers, draft)
    photo = await upload(c, headers, draft, image_bytes())
    assert photo.status_code == 200, photo.text
    text = await c.post(url(draft, '/wish'), headers=headers, json={'wish': WISH})
    assert text.status_code == 200, text.text
    return draft


async def action(c, headers, draft, what='start'):
    return await c.post(f"{EDITOR}/{draft['id']}/{what}", headers=headers, json={})


async def trial(c, headers):
    result = await c.post('/api/v1/commerce/postcards/trial', headers=headers, json={})
    assert result.status_code == 200


async def rights(app, owner):
    return await app.state.commerce.data.ledger.get_available(owner, 'image_credit', 'postcard')


async def status(c, draft):
    reply = await c.get(EDITOR + '/' + draft['id'])
    assert reply.status_code == 200, reply.text
    return reply.json()


@pytest.mark.parametrize('kind', ['JPEG', 'PNG', 'WEBP'])
async def test_normalizes_orientation_strips_metadata_and_allows_only_owner(app, kind):
    async with client(app) as c, client(app) as outsider:
        _, headers = await login(c, app, 'empty@example.test')
        _, other_headers = await login(outsider, app, 'guest@example.test')
        draft = await declare(c, headers, await create(c, headers))
        await consent_all(c, headers, draft)
        data = image_bytes(kind, metadata=True)
        error(await upload(outsider, other_headers, draft, data, image_type(kind)), 404, 'not_found')
        result = await upload(c, headers, draft, data, image_type(kind))
        assert result.status_code == 200, result.text
        assert result.json()['photo_ready']
        preview = await c.get(url(draft, '/preview'))
        assert preview.status_code == 200 and preview.headers['cache-control'] == 'no-store'
        assert preview.headers['content-type'] == 'image/webp'
        with Image.open(BytesIO(preview.content)) as normalized:
            assert normalized.size == (96, 160)
            assert normalized.mode == 'RGB' and not normalized.getexif()
            assert not any(key in normalized.info for key in ('xmp', 'exif', 'icc_profile', 'Comment'))
        error(await outsider.get(url(draft, '/preview')), 404, 'not_found')
        forged = {**draft, 'slot': str(uuid4())}
        error(await c.get(url(forged, '/preview')), 409, 'photo_slot_changed')
        error(await upload(c, headers, draft, data, image_type(kind)), 409, 'photo_slot_used')
        assert not list(app.state.postcard_worker.editor.images.quarantine.iterdir())


def bomb():
    header = struct.pack('!2I5B', 25000, 25000, 8, 2, 0, 0, 0)
    signature = b'\x89PNG\r\n\x1a\n'
    return signature + struct.pack('!I', len(header)) + b'IHDR' + header + struct.pack('!I', crc32(b'IHDR' + header))


def animation():
    output = BytesIO()
    Image.new('RGB', (32, 32), 'purple').save(output, 'PNG', save_all=True,
                                             append_images=[Image.new('RGB', (32, 32), 'white')])
    return output.getvalue()


@pytest.mark.parametrize(('payload', 'mime', 'http', 'code'), [
    (lambda: image_bytes('JPEG'), 'image/png', 415, 'image_type_mismatch'),
    (lambda: image_bytes()[:-20], 'image/png', 422, 'invalid_image'),
    (lambda: image_bytes('JPEG')[:-32], 'image/jpeg', 422, 'invalid_image'),
    (lambda: b'<svg xmlns="http://www.w3.org/2000/svg"/>', 'image/png', 415, 'unsupported_image'),
    (bomb, 'image/png', 413, 'image_dimensions'),
    (animation, 'image/png', 415, 'animated_image'),
    (lambda: b'x' * (RAW_LIMIT+1), 'image/png', 413, 'upload_too_large'),
])
async def test_invalid_files_never_enter_registry_or_spend(app, payload, mime, http, code):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await trial(c, headers)
        draft = await declare(c, headers, await create(c, headers))
        await consent_all(c, headers, draft)
        error(await upload(c, headers, draft, payload(), mime), http, code)
        assert await rights(app, owner) == 1
        assert not (await status(c, draft))['photo_ready']
        storage = app.state.postcard_worker.editor.images
        assert not tuple(storage.quarantine.iterdir()) and not tuple(storage.source.iterdir())


async def asgi_upload(app, c, headers, draft, chunks):
    requests, sent = 0, []
    scope = {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'http_version': '1.1',
        'method': 'POST', 'scheme': 'http', 'path': url(draft), 'root_path': '',
        'headers': [(name.lower().encode(), value.encode()) for name, value in {
            **headers, 'Host': '127.0.0.1:4173', 'Content-Type': 'image/png',
            'Cookie': '; '.join(f'{key}={value}' for key, value in c.cookies.items()),
        }.items()],
        'query_string': b'', 'client': ('127.0.0.1', 20001), 'server': ('127.0.0.1', 4173),
    }

    async def receive():
        nonlocal requests
        requests += 1
        return await anext(chunks, {'type': 'http.disconnect'})

    async def send(item):
        sent.append(item)

    await app(scope, receive, send)
    first = next(item for item in sent if item['type'] == 'http.response.start')
    return first['status'], requests


async def stream(*pieces):
    for piece in pieces:
        yield {'type': 'http.request', 'body': piece, 'more_body': True}


async def test_owner_csrf_consent_and_session_checked_before_reading_body(app):
    async with client(app) as c, client(app) as other:
        _, headers = await login(c, app, 'empty@example.test')
        _, other_headers = await login(other, app, 'guest@example.test')
        draft = await declare(c, headers, await create(c, headers))
        assert await asgi_upload(app, other, other_headers, draft, stream(b'ignored')) == (404, 0)
        assert await asgi_upload(app, c, {'Origin': TEST_ORIGIN}, draft, stream(b'ignored')) == (403, 0)
        assert await asgi_upload(app, c, headers, draft, stream(b'ignored')) == (409, 0)
        await consent_all(c, headers, draft)
        with closing(sqlite3.connect(app.state.settings.database)) as db, db:
            db.execute('UPDATE auth_sessions SET expires_at=1 WHERE 1')
        assert await asgi_upload(app, c, headers, draft, stream(b'ignored')) == (401, 0)


async def test_chunked_limit_disconnect_quota_and_concurrent_upload(app, monkeypatch):
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        draft = await declare(c, headers, await create(c, headers))
        await consent_all(c, headers, draft)
        storage = app.state.postcard_worker.editor.images
        monkeypatch.setattr(storage, 'source_quota', 0)
        assert await asgi_upload(app, c, headers, draft, stream(b'ignored')) == (507, 0)
        monkeypatch.setattr(storage, 'source_quota', 96 * 1024**2)
        assert await asgi_upload(app, c, headers, draft, stream(b'a', b'b')) == (400, 3)
        chunks = tuple(b'z' * 1024**2 for _ in range(9))
        assert await asgi_upload(app, c, headers, draft, stream(*chunks)) == (413, 9)
        event, resume = asyncio.Event(), asyncio.Event()

        async def stalled_upload():
            event.set()
            await resume.wait()
            yield {'type': 'http.request', 'body': image_bytes(), 'more_body': False}

        active = asyncio.create_task(asgi_upload(app, c, headers, draft, stalled_upload()))
        await asyncio.wait_for(event.wait(), 8)
        try:
            assert await asgi_upload(app, c, headers, draft, stream(b'ignored')) == (429, 0)
        finally:
            resume.set()
        assert await active == (200, 1)
        assert not tuple(storage.quarantine.iterdir())


async def test_exact_eight_mib_synthetic_jpeg_and_revoke_during_upload(app):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await trial(c, headers)
        draft = await declare(c, headers, await create(c, headers))
        await consent_all(c, headers, draft)
        normal_jpeg = image_bytes('JPEG')
        # Valid JPEG comment segments add synthetic bytes below the data they describe.
        remaining = RAW_LIMIT - len(normal_jpeg)
        padded = bytearray(normal_jpeg[:2])
        while remaining:
            length = min(65536, remaining)
            assert length >= 4
            padded.extend(b'\xff\xfe' + struct.pack('!H', length-2) + b'x' * (length-4))
            remaining -= length
        padded.extend(normal_jpeg[2:])
        assert len(padded) == RAW_LIMIT
        response = await upload(c, headers, draft, bytes(padded), 'image/jpeg')
        assert response.status_code == 200, response.text

        replacement = await declare(c, headers, draft, previous_slot=draft['slot'])
        await consent_all(c, headers, replacement)
        began, resume = asyncio.Event(), asyncio.Event()

        async def delayed():
            began.set()
            await resume.wait()
            yield {'type': 'http.request', 'body': image_bytes(), 'more_body': False}

        pending = asyncio.create_task(asgi_upload(app, c, headers, replacement, delayed()))
        await asyncio.wait_for(began.wait(), 8)
        try:
            await grant(c, headers, replacement, 'photo_processing', 'revoke')
        finally:
            resume.set()
        assert await pending == (409, 1)
        assert await rights(app, owner) == 1
        assert not (await status(c, replacement))['photo_ready']
        assert not list(app.state.postcard_worker.editor.images.quarantine.iterdir())


async def test_replace_changes_scope_lifecycle_and_rejects_hard_link(app):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        draft = await prepared(c, headers)
        editor = app.state.postcard_worker.editor
        path = editor.images.source / draft['slot'].replace('-', '')
        link = path.with_name('hardlink')
        os.link(path, link)
        error(await c.get(url(draft, '/preview')), 409, 'material_unavailable')
        link.unlink()
        assert (await c.get(url(draft, '/preview'))).status_code == 200
        lifecycle = editor.media.lifecycle
        actor = Actor.from_web(owner)
        req = await lifecycle.submit(actor, Selection(Kind.RESTRICT, Scope.MATERIAL, draft['slot']), str(uuid4()))
        await lifecycle.verify(actor, req.request_id, str(uuid4()))
        await lifecycle.restrict(actor, req.request_id, str(uuid4()))
        error(await c.get(url(draft, '/preview')), 409, 'photo_permission_required')
        fresh = await declare(c, headers, draft, previous_slot=draft['slot'])
        assert fresh['slot'] != draft['slot'] and not fresh['wish_ready'] and not fresh['photo_ready']
        error(await c.get(url(draft, '/preview')), 409, 'photo_slot_changed')
        error(await upload(c, headers, fresh, image_bytes()), 409, 'photo_permission_required')
        owner_permissions = (await c.get(url(fresh, '/permissions'))).json()['items']
        assert all(not item['allowed'] for item in owner_permissions)
        await consent_all(c, headers, fresh)
        assert (await upload(c, headers, fresh, image_bytes(color='green'))).status_code == 200


async def test_wish_controls_cancel_and_incomplete_draft(app):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await trial(c, headers)
        draft = await declare(c, headers, await create(c, headers))
        error(await action(c, headers, draft), 409, 'draft_incomplete')
        await consent_all(c, headers, draft)
        error(await c.post(url(draft, '/wish'), headers=headers, json={'wish': WISH}), 409, 'draft_incomplete')
        assert (await upload(c, headers, draft, image_bytes())).status_code == 200
        for invalid in ('x' * 301, 'abc\u202e', 'bad\u0000', 'x\n' * 14, '   '):
            error(await c.post(url(draft, '/wish'), headers=headers, json={'wish': invalid}), 422, 'invalid_wish')
        for wish in (WISH, 'Готово!\r\nTEST вторая строка'):
            response = await c.post(url(draft, '/wish'), headers=headers, json={'wish': wish})
            assert response.status_code == 200, response.text
            assert (await c.get(url(draft, '/wish'))).json() == {'wish': wish.replace('\r\n', '\n')}
        assert (await action(c, headers, draft)).status_code == 202
        assert (await action(c, headers, draft, 'cancel')).json()['state'] == 'cancelled'
        worker = app.state.postcard_worker
        assert not await worker.tick()
        assert await rights(app, owner) == 1
        error(await c.get(url(draft, '/preview')), 409, 'draft_unavailable')


async def test_worker_runs_one_credit_after_logout_and_restores_gallery(app, tmp_path):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await trial(c, headers)
        draft = await prepared(c, headers)
        repeated = await asyncio.gather(action(c, headers, draft), action(c, headers, draft))
        assert all(item.status_code == 202 and item.json()['state'] == 'queued' for item in repeated)
        assert await rights(app, owner) == 1
        error(await c.post(url(draft, '/wish'), headers=headers, json={'wish': 'Изменённый TEST'}), 409, 'draft_locked')
        error(await c.post(EDITOR + '/' + draft['id'] + '/photo-scope', headers=headers,
                           json={'subject': 'own_adult', 'previous_slot': draft['slot']}), 409, 'draft_locked')
        error(await c.post('/api/v1/commerce/postcards/' + draft['id'] + '/start',
                           headers=headers, json={}), 404, 'not_found')
        assert (await c.post('/api/v1/auth/logout', headers=headers, json={})).status_code == 200

    recover = await make_preview(tmp_path, upload_enabled=True)
    worker = recover.state.postcard_worker
    assert await worker.tick()
    assert not await worker.tick()
    async with client(recover) as c:
        _, headers = await login(c, recover, 'empty@example.test')
        ready = await status(c, draft)
        assert ready['state'] == 'ready'
        assert await rights(recover, owner) == 0
        assert (await action(c, headers, draft)).json() == ready
        result = await c.get(ACCOUNT + '/works/' + ready['work_id'] + '/content')
        assert result.status_code == 200
        with Image.open(BytesIO(result.content)) as card:
            assert card.size == (720, 900)


@pytest.mark.parametrize('late', [False, True])
async def test_revoke_before_and_after_provider_boundary(app, monkeypatch, late):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await trial(c, headers)
        draft = await prepared(c, headers)
        assert (await action(c, headers, draft)).status_code == 202
        worker = app.state.postcard_worker
        renderer = worker.editor.postcards.renderer
        original = renderer.generate_editor
        calls = []

        async def simulate(*args):
            calls.append(True)
            await grant(c, headers, draft, 'photo_processing', 'revoke')
            return await original(*args)

        if late:
            monkeypatch.setattr(renderer, 'generate_editor', simulate)
        else:
            await grant(c, headers, draft, 'photo_processing', 'revoke')
        assert await worker.tick()
        assert bool(calls) == late
        assert (await status(c, draft))['state'] == ('unknown' if late else 'blocked')
        assert await rights(app, owner) == (0 if late else 1)
        assert (await c.get(ACCOUNT + '/works')).json()['items'] == []
        error(await c.get(url(draft, '/preview')), 409, 'photo_permission_required')


@pytest.mark.parametrize('point', ['after_started', 'after_saved', 'after_commit'])
async def test_worker_restart_resolves_crash_without_repeating_provider(app, tmp_path, monkeypatch, point):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await trial(c, headers)
        draft = await prepared(c, headers)
        assert (await action(c, headers, draft)).status_code == 202
        worker = app.state.postcard_worker
        postcards = worker.editor.postcards

        async def interrupt(*args):
            raise asyncio.CancelledError

        if point == 'after_started':
            monkeypatch.setattr(postcards.renderer, 'generate_editor', interrupt)
        elif point == 'after_saved':
            monkeypatch.setattr(postcards, '_settle', interrupt)
        elif point == 'after_commit':
            real = postcards.ledger.commit
            async def commit(*args, **kwargs):
                await real(*args, **kwargs)
                raise asyncio.CancelledError
            monkeypatch.setattr(postcards.ledger, 'commit', commit)
        with pytest.raises(asyncio.CancelledError):
            await worker.tick()

    restored = await make_preview(tmp_path, upload_enabled=True)
    worker = restored.state.postcard_worker
    async def forbidden(*args):
        pytest.fail('A started operation must never be sent again')
    monkeypatch.setattr(worker.editor.postcards.renderer, 'generate_editor', forbidden)
    monkeypatch.setattr(worker.editor.postcards.renderer, 'correct_editor', forbidden)
    assert await worker.tick()
    assert not await worker.tick()
    async with client(restored) as c:
        await login(c, restored, 'empty@example.test')
        current = await status(c, draft)
        assert current['state'] == ('unknown' if point == 'after_started' else 'ready')
        assert await rights(restored, owner) == 0


async def test_one_credit_two_drafts_cannot_double_spend(app):
    async with client(app) as c:
        owner, headers = await login(c, app, 'empty@example.test')
        await trial(c, headers)
        drafts = [await prepared(c, headers) for _ in range(2)]
        results = await asyncio.gather(*(action(c, headers, draft) for draft in drafts))
        assert all(result.status_code == 202 for result in results)
        worker = app.state.postcard_worker
        assert await worker.tick() and await worker.tick()
        assert not await worker.tick()
        statuses = [await status(c, draft) for draft in drafts]
        assert sum(row['state'] == 'ready' for row in statuses) == 1
        assert sum(row['error'] == 'insufficient_image_credits' for row in statuses) == 1
        assert await rights(app, owner) == 0


async def test_editor_disabled_by_default_and_production_rejects_flag(tmp_path):
    fixture = await make_preview(tmp_path)
    async with client(fixture) as c:
        error(await c.get(EDITOR), 404, 'not_found')
    with pytest.raises(ValueError, match='loopback TEST'):
        APISettings(tmp_path / 'accounts.sqlite3', b'X' * 32, web_postcard_upload_enabled=True)
    assert EDITOR not in fixture.openapi()['paths']


async def test_decoder_and_renderer_share_one_cpu_slot(app, monkeypatch):
    async with client(app) as first, client(app) as second:
        _, headers = await login(first, app, 'studio@example.test')
        _, other_headers = await login(second, app, 'guest@example.test')
        work = await prepared(first, headers)
        next_draft = await declare(second, other_headers, await create(second, other_headers))
        await consent_all(second, other_headers, next_draft)
        assert (await action(first, headers, work)).status_code == 202
        worker = app.state.postcard_worker
        renderer = worker.editor.postcards.renderer
        real_draw, real_normalize = renderer._draw_editor, upload_storage.normalize
        rendering, release, decoding = Event(), Event(), Event()

        def draw(*args):
            rendering.set()
            assert release.wait(7)
            return real_draw(*args)

        def normalize(*args):
            decoding.set()
            return real_normalize(*args)

        monkeypatch.setattr(renderer, '_draw_editor', draw)
        monkeypatch.setattr(upload_storage, 'normalize', normalize)
        job = asyncio.create_task(worker.tick())
        assert await asyncio.to_thread(rendering.wait, 6)
        pending = asyncio.create_task(upload(second, other_headers, next_draft, image_bytes()))
        try:
            for _ in range(80):
                if tuple(worker.editor.images.quarantine.iterdir()):
                    break
                await asyncio.sleep(0.015)
            assert tuple(worker.editor.images.quarantine.iterdir())
            assert not decoding.is_set()
            assert (await status(second, next_draft))['state'] == 'draft'
        finally:
            release.set()
        assert await job and (await pending).status_code == 200
        assert decoding.is_set()
