from pathlib import Path
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile

import pytest

from test_web_account_data import client, error, login
from test_web_postcard_commerce import positive_terms, simulate
from test_web_service_orders import personal_data
from web.fixtures.account_server import make_preview

ROOT = '/api/v1/commerce/fulfillment'
ADMIN = '/api/v1/admin/fulfillment'
FIXTURE = Path(__file__).parent / 'fixtures' / 'web-account-media'


async def scopes(c, headers, path):
    reply = await c.get(path + '/permissions')
    assert reply.status_code == 200, reply.text
    for item in reply.json()['items']:
        document = item['document']
        response = await c.post(path + '/permissions/challenge', headers=headers, json={
            'permission':item['permission'],
            'action':'grant' if item['permission'] == 'photo_processing' else 'attest',
            'document':{key:document[key] for key in ('id','version','sha256')},
        })
        assert response.status_code == 200, response.text
        result = await c.post(path + '/permissions/decision', headers=headers, json={'challenge':response.json()['challenge']})
        assert result.status_code == 200, result.text


async def draft(c, headers, product, offer, subject, theme, *, count=1, children=()):
    add = await c.post(ROOT, headers=headers, json={
        'idempotency_key':str(uuid4()), 'product':product, 'offer':offer, 'subject':subject, 'theme':theme,
    })
    assert add.status_code == 200, add.text
    identifier = add.json()['id']
    path = ROOT + '/' + identifier
    payload = (FIXTURE / 'winter.webp').read_bytes()
    if count:
        error(await c.post(path + '/photo/1', headers={**headers, 'Content-Type':'image/webp'}, content=payload),
              409, 'photo_permission_required')
    await scopes(c, headers, path)
    for slot in range(1, count+1):
        uploaded = await c.post(f'{path}/photo/{slot}', headers={**headers,'Content-Type':'image/webp'}, content=payload)
        assert uploaded.status_code == 200, uploaded.text
    brief = {'note':'Тестовый заказ', 'children':list(children)}
    submitted = await c.post(path + '/submit', headers=headers, json=brief)
    assert submitted.status_code == 200, submitted.text
    return path, identifier


async def pay(c, headers, path, *, revision=None):
    issued = await c.post(path + '/checkout', headers=headers, json={'idempotency_key':str(uuid4()), 'quote_revision':revision})
    assert issued.status_code == 200, issued.text
    checkout = issued.json()['checkout']
    error(await c.post(path + '/start', headers=headers, json={}), 409, 'payment_required')
    assert (await simulate(c, headers, checkout)).json()['state'] == 'paid'
    assert (await simulate(c, headers, checkout)).json()['state'] == 'paid'
    assert (await c.get(ROOT + '/checkout/' + checkout['id'])).json()['checkout']['state'] == 'paid'
    assert (await c.post(path + '/start', headers=headers, json={})).status_code == 202
    return checkout


@pytest.mark.parametrize('product,offer,subject,theme,count,children,slots', [
    ('photosession','590','adult','photo_style_studio',1,(),3),
    ('animation','three','adult','photo_animation',3,(),3),
    ('cartoon_short','short','adult','theme_ny',1,(),1),
    ('ded_single','ded_single','child','default',1,({'name':'Тест','age':7},),1),
    ('ded_family','ded_family','child','default',1,({'name':'Тест','age':7},{'name':'Герой','age':9}),1),
])
async def test_fixed_service_from_consent_to_download(tmp_path, product, offer, subject, theme, count, children, slots):
    now = [1796385600]
    app = await make_preview(tmp_path, upload_enabled=True, clock=lambda:now[0])
    async with client(app) as c, client(app) as other:
        _, headers = await login(c, app, 'empty@example.test')
        _, other_headers = await login(other, app, 'guest@example.test')
        await positive_terms(c, headers)
        await personal_data(c, headers)
        catalog = await c.get(ROOT)
        assert catalog.status_code == 200 and product in catalog.json()['themes'], catalog.text
        path, identifier = await draft(c, headers, product, offer, subject, theme, count=count, children=children)
        error(await other.get(path), 404, 'not_found')
        error(await other.post(path + '/start', headers=other_headers, json={}), 404, 'not_found')
        checkout = await pay(c, headers, path)
        assert (await c.post(path + '/start', headers=headers, json={})).status_code == 202
        service = app.state.commerce.fulfillment
        for _ in range(slots*2):
            assert await service.tick()
            now[0] += 4
        result = (await c.get(path)).json()
        assert result['stage'] == 'ready' and len(result['slots']) == slots
        assert (await c.get('/api/v1/account/orders/' + identifier)).json()['resume_fulfillment']
        for slot in result['slots']:
            assert slot['state'] == 'ready'
            download = '/api/v1/account/works/' + slot['work'] + '/download'
            received = await c.get(download)
            assert received.status_code == 200, received.text
            assert received.headers['content-type'] == ('image/webp' if product == 'photosession' else 'video/mp4')
            error(await other.get(download), 404, 'not_found')
        if product == 'photosession':
            archive = await c.get(path + '/photos.zip')
            assert archive.status_code == 200 and archive.headers['content-type'] == 'application/zip'
            with ZipFile(BytesIO(archive.content)) as zipped:
                assert zipped.namelist() == ['photo-01.webp','photo-02.webp','photo-03.webp']
            error(await other.get(path + '/photos.zip'), 404, 'not_found')
        final = (await c.get(path)).json()
        assert final['checkout']['id'] == checkout['id']
        assert not await service.tick()


async def test_max_photos_pause_after_saved_frame_and_resume_without_provider_post(tmp_path, monkeypatch):
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace

    from PIL import Image

    import image_service
    from web_api.commerce.max_photos import MaxPhotoFulfillment

    app = await make_preview(tmp_path, upload_enabled=True)
    service = app.state.commerce.fulfillment
    config = SimpleNamespace(image_api_key='fixture', image_model='test', private_media_storage_verified=True,
                             private_media_read_only=False)
    service.provider = MaxPhotoFulfillment(config)
    calls = []

    async def generate(url, product, selected, **options):
        assert url is None and selected is config and await options['authorize']()
        calls.append(options)
        output = BytesIO()
        Image.new('RGB',tuple(map(int, options['image_size'].split('x'))),'blue').save(output,format='PNG')
        return [output.getvalue()]

    monkeypatch.setattr(image_service, '_generate_image_bytes', generate)
    monkeypatch.setattr('web_api.commerce.max_photos.generation_scope', lambda *_: nullcontext())
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        await personal_data(c, headers)
        offers = (await c.get(ROOT)).json()['offers']
        assert {item['code'] for item in offers if item['product'] == 'photosession'} == {'590','990'}
        path, _ = await draft(c, headers, 'photosession', '990', 'adult', 'photo_temp_mom_daughter_5')
        checkout = await pay(c, headers, path)
        finish = service._finish

        async def stopped(*_, **_options):
            raise asyncio.CancelledError

        monkeypatch.setattr(service, '_finish', stopped)
        with pytest.raises(asyncio.CancelledError):
            await service.tick()
        assert len(calls) == 1 and calls[0]['image_size'] == '1536x1024'
        monkeypatch.setattr(service, '_finish', finish)
        await service.recover()
        assert len(calls) == 1
        first = (await c.get(path)).json()
        assert first['stage'] == 'processing' and first['slots'][0]['state'] == 'ready'
        work = first['slots'][0]['work']
        assert (await c.get(f'/api/v1/account/works/{work}/download')).status_code == 200
        error(await c.get(path+'/photos.zip'), 404, 'not_found')
        for _ in range(4):
            assert await service.tick()
        final = (await c.get(path)).json()
        assert final['stage'] == 'ready' and final['checkout']['id'] == checkout['id']
        assert len(calls) == 5
        assert [len(call['identity_images']) for call in calls] == [1,1,2,2,2]
        assert 'INPUT ROLES' in calls[2]['prompt_override']
        assert (await c.get(path+'/photos.zip')).status_code == 200


@pytest.mark.parametrize('product,filename,mime,native', [
    ('multstudio','test-motion.mp4','video/mp4',False), ('custom_order','winter.webp','image/webp',False),
    ('multstudio','test-motion.mp4','video/mp4',True),
])
async def test_assisted_role_quote_and_manual_delivery(tmp_path, product, filename, mime, native, monkeypatch):
    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c:
        operator, _ = await login(c, app, 'studio@example.test')
    app = await make_preview(tmp_path, upload_enabled=True, admin_accounts=(operator,), fulfillment_operators=(operator,))
    async with client(app) as customer, client(app) as staff:
        _, headers = await login(customer, app, 'empty@example.test')
        _, ops = await login(staff, app, 'studio@example.test')
        await positive_terms(customer, headers)
        await personal_data(customer, headers)
        path, identifier = await draft(customer, headers, product, 'quote', 'none', 'default', count=0)
        error(await customer.get(ADMIN), 404, 'not_found')
        assert (await staff.get(ADMIN)).json()['items'][0]['id'] == identifier
        error(await customer.post(path + '/checkout', headers=headers, json={'idempotency_key':str(uuid4())}),
              409, 'quote_changed')
        quote = await staff.post(ADMIN + '/' + identifier + '/quote', headers=ops, json={'amount_kopecks':45000})
        assert quote.status_code == 200, quote.text
        assert (await customer.get(path)).json()['amount_kopecks'] == 45000
        before = ADMIN + '/' + identifier + '/results/1'
        error(await staff.post(before, headers={**ops,'Content-Type':mime}, content=(FIXTURE/filename).read_bytes()),
              404, 'not_found')
        await pay(customer, headers, path, revision=quote.json()['quote_revision'])
        assert not await app.state.commerce.fulfillment.tick()
        data = (FIXTURE / filename).read_bytes()
        if product == 'multstudio':
            from hashlib import sha256

            if native:
                import database
                from multstudio import repository as source
                from multstudio.web_review_export import local_video, project_review

                native_db = tmp_path / 'native-studio.sqlite3'
                monkeypatch.setattr(database, 'DATABASE_PATH', native_db)
                await source.init()
                project = await source.create('project', {}, owner_id=42, title='Синтетический проект', season=1)
                hero = await source.create('character', {'description':'Синтетическое описание персонажа'}, project_id=project, name='Герой')
                episode = await source.create('episode', {'synopsis':'Синтетический сценарий'}, project_id=project, title='Серия', number=1)
                await source.create('scene', {'title':'Двор','duration':6,'visual':'Снег','characters':[hero],
                    'dialogue':[{'character_id':hero,'text':'Пойдём гулять'}]}, episode_id=episode, number=1, _legacy=True)
                ctx = (await source.snapshot('episode', episode))['context_hash']
                studio = tmp_path / 'studio'
                studio.mkdir()
                (studio / 'assembled.mp4').write_bytes(data)
                await source.add_asset(project, 'episode', episode, 'assemble', ctx, 'assembled.mp4', sha256(data).hexdigest(), approved=1)
                with pytest.raises(ValueError, match='does not belong'):
                    await project_review(native_db, administrator=41, project=project, episode=episode, stage='script')

            error(await staff.post(before, headers={**ops,'Content-Type':mime}, content=data),
                  409, 'studio_final_approval_required')
            for stage in ('script', 'characters', 'scenes', 'preview', 'final'):
                content = {'description': 'Синтетическое согласование'}
                if stage == 'scenes':
                    content = {'scenes': [{'title': 'Двор', 'visual': 'Снег'}]}
                if stage in ('preview','final'):
                    content['checksum'] = sha256(data).hexdigest()
                if stage == 'final':
                    content['video'] = True
                if native:
                    manifest = await project_review(native_db, administrator=42, project=project, episode=episode, stage=stage)
                    endpoint = ADMIN + '/' + identifier + '/studio-import'
                    error(await customer.post(endpoint, headers=headers, json=manifest), 404, 'not_found')
                    tampered = {**manifest, 'checksum':'b' * 64}
                    error(await staff.post(endpoint, headers=ops, json=tampered), 422, 'invalid_studio_source')
                    proposal = await staff.post(endpoint, headers=ops, json=manifest)
                    assert (await staff.post(endpoint, headers=ops, json=manifest)).json() == proposal.json()
                    if stage in ('preview','final'):
                        exported = tmp_path / f'{stage}.mp4'
                        await local_video(native_db, manifest, studio, exported, administrator=42)
                        assert exported.read_bytes() == data and (exported.stat().st_mode & 0o777) == 0o600
                else:
                    proposal = await staff.post(ADMIN + '/' + identifier + '/studio', headers=ops,
                                                json={'stage':stage, 'content':content})
                assert proposal.status_code == 200, proposal.text
                version = proposal.json()['items'][-1]
                if native and stage == 'scenes':
                    assert version['body']['scenes'][0]['duration'] == 6
                    assert version['body']['scenes'][0]['dialogue'][0]['character_id'] == 'Герой'
                review = {key: version[key] for key in ('stage','revision','digest')}
                if stage in ('preview','final'):
                    error(await customer.post(path + '/studio',headers=headers,json={**review,'action':'approve'}),
                          409,'studio_video_required')
                    suffix = f"/studio-video/{stage}/{version['revision']}"
                    upload = await staff.post(ADMIN + '/' + identifier + suffix,
                                              headers={**ops,'Content-Type':'video/mp4'},content=data)
                    assert upload.status_code == 200 and upload.json()['items'][-1]['video_ready'], upload.text
                    error(await staff.get(path + suffix),404,'not_found')
                    playback = await customer.get(path + suffix,headers={'Range':'bytes=0-63'})
                    assert playback.status_code == 206 and playback.content == data[:64]
                    assert playback.headers['cache-control'] == 'no-store'
                reply = await customer.post(path + '/studio', headers=headers, json={**review, 'action':'approve'})
                assert reply.status_code == 200, reply.text
        if product == 'multstudio':
            reply = await staff.post(ADMIN + '/' + identifier + '/studio-publish/1', headers=ops, json={})
        else:
            reply = await staff.post(before, headers={**ops,'Content-Type':mime}, content=data)
        assert reply.status_code == 200 and reply.json()['stage'] == 'ready', reply.text
        assert (await staff.post(before, headers={**ops,'Content-Type':mime}, content=data)).status_code == 200
        assert reply.json()['details'] is None
        work = reply.json()['slots'][0]['work']
        assert (await customer.get('/api/v1/account/works/' + work + '/download')).status_code == 200
        if product == 'multstudio':
            reviews = (await customer.get(path + '/studio')).json()['items']
            assert all(item['body'] is None and item['decision'] == 'approve' for item in reviews)


async def test_animation_package_keeps_unspent_slots_and_expires_each_delivery(tmp_path, monkeypatch):
    from media_lifecycle_runtime import digest
    from media_lifecycle_web import web_retention_snapshot
    from private_media import PREFIX

    monkeypatch.setenv('BOTMAX_MINIMAL_MEDIA_START_UTC', '2026-01-01T00:00:00Z')
    now = [1796385600]
    app = await make_preview(tmp_path, upload_enabled=True, clock=lambda:now[0])
    async with client(app) as c:
        user, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        await personal_data(c, headers)
        path, identifier = await draft(c, headers, 'animation', 'three', 'adult', 'photo_animation')
        created = await pay(c, headers, path)
        service = app.state.commerce.fulfillment
        assert await service.tick()
        now[0] += 4
        assert await service.tick()
        partial = (await c.get(path)).json()
        assert partial['stage'] == 'processing' and len(partial['slots']) == 1
        download = '/api/v1/account/works/' + partial['slots'][0]['work'] + '/download'
        assert (await c.get(download)).status_code == 200
        assert await service.ledger.get_available(user, 'animation', 'animation') == 2
        async with service.store.write() as db:
            output = (await (await db.execute('SELECT asset FROM web_fulfillment_slots WHERE order_id=?', (identifier,))).fetchone())[0]
            source = (await (await db.execute('SELECT asset FROM web_fulfillment_inputs WHERE order_id=?', (identifier,))).fetchone())[0]
        registry = service.media.registry.path
        held, ready = web_retention_snapshot(service.store.path, registry, now=now[0])
        assert digest(PREFIX+source) in ready and digest(PREFIX+output) in held
        now[0] += 86400
        error(await c.get(download), 409, 'material_unavailable')
        _, ready = web_retention_snapshot(service.store.path, registry, now=now[0])
        assert digest(PREFIX+output) in ready
        app = await make_preview(tmp_path, upload_enabled=True, clock=lambda:now[0])
    async with client(app) as customer:
        _, headers = await login(customer, app, 'empty@example.test')
        reply = await customer.post(path + '/photo/2', headers={**headers,'Content-Type':'image/webp'}, content=(FIXTURE/'winter.webp').read_bytes())
        assert reply.status_code == 200, reply.text
        current = await customer.post(path + '/start', headers=headers, json={})
        assert current.status_code == 202 and current.json()['checkout']['id'] == created['id']
        assert [item['state'] for item in current.json()['slots']] == ['ready','queued']


@pytest.mark.parametrize('definite', [False, True])
async def test_only_confirmed_failure_can_retry_without_payment(tmp_path, definite):
    from web_api.commerce.fulfillment import RejectedMediaJob

    now = [1796385600]
    app = await make_preview(tmp_path, upload_enabled=True, clock=lambda:now[0])
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        await personal_data(c, headers)
        path, _ = await draft(c, headers, 'animation', 'one', 'adult', 'photo_animation')
        checkout = await pay(c, headers, path)
        service = app.state.commerce.fulfillment
        original = service.provider.poll

        async def unknown(*_, **_options):
            raise TimeoutError

        async def reject(*_):
            raise RejectedMediaJob

        if not definite:
            service.provider.submit = unknown
        assert await service.tick()
        if definite:
            now[0] += 4
            service.provider.poll = reject
            assert await service.tick()
        status = (await c.get(path)).json()
        assert status['slots'][0]['state'] == ('failed' if definite else 'held')
        reply = await c.post(path + '/retry/1', headers=headers, json={})
        if not definite:
            error(reply, 409, 'reconciliation_required')
            assert not await service.tick()
            return
        assert reply.status_code == 202 and reply.json()['checkout']['id'] == checkout['id']
        service.provider.poll = original
        assert await service.tick()
        now[0] += 4
        assert await service.tick()
        assert (await c.get(path)).json()['stage'] == 'ready'


async def test_fulfillment_recovers_verified_file_after_interrupted_publication(tmp_path, monkeypatch):
    now = [1796385600]
    app = await make_preview(tmp_path, upload_enabled=True, clock=lambda: now[0])
    async with client(app) as c:
        _, headers = await login(c, app, 'empty@example.test')
        await positive_terms(c, headers)
        await personal_data(c, headers)
        path, _ = await draft(c, headers, 'animation', 'one', 'adult', 'photo_animation')
        checkout = await pay(c, headers, path)
        service = app.state.commerce.fulfillment
        assert await service.tick()
        now[0] += 4
        finish = service._finish

        async def interrupted(*args, **kwargs):
            raise OSError('synthetic interruption after saving')

        monkeypatch.setattr(service, '_finish', interrupted)
        with pytest.raises(OSError, match='synthetic interruption'):
            await service.tick()
        monkeypatch.setattr(service, '_finish', finish)

        async def no_provider_calls(*args, **kwargs):
            pytest.fail('A verified saved file must be reused')

        monkeypatch.setattr(service.provider, 'submit', no_provider_calls)
        monkeypatch.setattr(service.provider, 'poll', no_provider_calls)
        await service.recover()
        now[0] += 4
        assert await service.tick()
        reviewed = (await c.get(path)).json()
        assert reviewed['stage'] == 'ready' and reviewed['checkout']['id'] == checkout['id']
        assert not await service.tick()
