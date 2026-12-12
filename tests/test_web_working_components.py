"""Rehearse working adapters with private, synthetic data and fake wire responses."""

from contextlib import asynccontextmanager
from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from PIL import Image

import image_service
from privacy.approved_bundle import read_bundle
from privacy.documents import DocumentRegistry, DocumentStatus
from privacy.errors import DocumentConflict
from privacy.models import Permission
from privacy.repository import WorkingPrivacyRepository
from web_api.app import create_app
from web_api.commerce.max_images import MaxImageProvider, builder_catalog, card_design
from web_api.commerce.max_songs import MaxSongProvider
from web_api.config import APISettings
from web_api.privacy_backend import WorkingWebPrivacy
from web_api.security import APIError
from test_account_linking import link_env


def test_private_manifest_exact_bytes_and_atomic_replay(tmp_path):
    tmp_path.chmod(0o700)
    texts = []
    for kind in Permission:
        body = f'Синтетический текст {kind.value}\n\n'
        path = tmp_path / f'{kind.value}.txt'
        path.write_text(body)
        path.chmod(0o600)
        texts.append(dict(kind=kind, version='2026.12.04', language='ru', sha256=sha256(body.encode()).hexdigest()))
    raw = json.dumps(texts).encode()
    manifest = tmp_path / 'manifest.json'
    manifest.write_bytes(raw)
    manifest.chmod(0o600)
    entries = read_bundle(tmp_path, sha256(raw).hexdigest())
    repo = WorkingPrivacyRepository.initialize(tmp_path / 'consents.sqlite3')
    registry = DocumentRegistry(repo)
    docs = registry.install_approved(entries)
    assert all(doc.status is DocumentStatus.APPROVED for doc in docs)
    assert registry.current(Permission.MARKETING) is None
    active = registry.install_approved(entries, activate=True)
    assert tuple(doc.reference for doc in active) == tuple(doc.reference for doc in docs)
    assert registry.install_approved(entries, activate=True) == active
    registry.retire(active[-1].reference.document_id)
    with pytest.raises(DocumentConflict):
        registry.install_approved([(*entries[0][:1], '2026.12.05', *entries[0][2:]), entries[-1]], activate=True)
    assert registry.current(entries[0][0]) == active[0]
    with pytest.raises(ValueError):
        read_bundle(tmp_path, '0' * 64)
    manifest.chmod(0o644)
    with pytest.raises(ValueError):
        read_bundle(tmp_path, sha256(raw).hexdigest())


def approved_env(tmp_path):
    tmp_path.chmod(0o700)
    repo = WorkingPrivacyRepository.initialize(tmp_path / 'consents.sqlite3')
    return APISettings(tmp_path / 'accounts.sqlite3', b'k' * 32,
                       web_privacy_enabled=True, web_privacy_registry=repo.path)


def test_production_privacy_uses_working_registry_without_enabling_commerce(tmp_path):
    app = create_app(approved_env(tmp_path), sender=SimpleNamespace(send=AsyncMock()))
    assert type(app.state.privacy) is WorkingWebPrivacy
    assert not hasattr(app.state, 'commerce')


def test_shared_card_design_uses_actual_max_prompts():
    from config import POSTCARD_TEMPLATES
    from postcard_builder import build_prompt
    from web_api.commerce.max_images import DIRECT_TEMPLATES, ROLE_TEMPLATES

    assert builder_catalog()['max_photos'] == 6
    assert {name for group in builder_catalog()['templates'].values() for _, name in group} == set(POSTCARD_TEMPLATES)
    for event, group in builder_catalog()['templates'].items():
        for _, name in group:
            data = {'template': name, 'photo': True}
            details = 'Имя и занятие' if name in ROLE_TEMPLATES else None
            actual = card_design(event, template=name, has_photo=True, theme_info=details)
            if name.startswith('ny_'):
                assert actual is None
            elif name in DIRECT_TEMPLATES.get(event, ()):
                assert actual == image_service.postcard_prompt(name, theme_info=details)
            else:
                assert actual == build_prompt(data)
    with pytest.raises(APIError):
        card_design('mother', template='mode_ny', has_photo=True)


def png(size, color):
    data = BytesIO()
    Image.new('RGB', size, color).save(data, format='PNG')
    return data.getvalue()


async def test_real_card_adapter_uses_max_sdk_for_several_faces(monkeypatch, tmp_path):
    from media_policy import Policy
    from web_api.account_data.media import Asset, version

    sources = []
    for number in range(2):
        data = png((160, 240), 'skyblue')
        path = tmp_path / f'{number}.png'
        path.write_bytes(data)
        sources.append(Asset(path, 'image', len(data), version(path.stat()), sha256(data).hexdigest()))
    monkeypatch.setattr('private_media.generation_policy', lambda *args: None)
    monkeypatch.setattr('web_api.commerce.provider_scope.select_policy',
                        lambda config, user, product, op, **options: Policy(product, 'private', user.namespace, user.identifier, op))
    monkeypatch.setattr('media_policy.PolicyStore.bind', lambda self, selected: selected)
    monkeypatch.setattr('web_api.commerce.max_images.load_style_reference', lambda scene: None)
    import base64

    encoded = base64.b64encode(png((1024, 1536), 'black')).decode()
    response = SimpleNamespace(status_code=200, json=lambda: {'data': [{'b64_json': encoded}]})
    edit = AsyncMock(return_value=SimpleNamespace(http_response=response))

    @asynccontextmanager
    async def client(config):
        yield SimpleNamespace(images=SimpleNamespace(with_raw_response=SimpleNamespace(edit=edit)))

    monkeypatch.setattr(image_service, '_image_api_client', client)
    config = SimpleNamespace(private_media_storage_verified=True, private_media_read_only=False,
                             image_api_key='synthetic-key', image_model='gpt-image-1', image_quality='high')
    adapter = MaxImageProvider(config)
    owner, order = str(uuid4()), str(uuid4())
    opts = dict(event='newyear', template='ny_stage_stars', sources=sources, people=2,
                age='adult_or_mixed', greeting='С Новым годом! ✨')
    result = await adapter.card(owner, order, 'job-1', authorize=AsyncMock(return_value=True), **opts)
    with Image.open(BytesIO(result)) as image:
        assert image.width * 4 == image.height * 3 and image.width >= 1020
    request = edit.await_args.kwargs
    assert 'exactly 2 distinct people' in request['prompt']
    assert [item[0] for item in request['image']] == ['identity-1.jpg', 'identity-2.jpg']
    permission = AsyncMock(side_effect=(True, False))
    with pytest.raises(image_service.ImageGenerationError):
        await adapter.card(owner, order, 'job-2', authorize=permission, **opts)
    assert edit.await_count == 1


async def test_image_order_worker_uses_the_shared_max_provider(tmp_path, monkeypatch):
    import base64
    from contextlib import nullcontext

    from test_web_account_data import client
    from test_web_postcard_provider import enqueue
    from test_web_postcard_upload import ACCOUNT, WISH, rights, status
    from web.fixtures.account_server import make_preview

    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True)
    config = SimpleNamespace(private_media_storage_verified=True, private_media_read_only=False,
                             image_api_key='synthetic-key', image_model='gpt-image-1', image_quality='high',
                             openai_proxy_url=None)
    app.state.commerce.postcards.editor_provider = MaxImageProvider(config)
    monkeypatch.setattr('private_media.generation_policy', lambda *args: None)
    monkeypatch.setattr('web_api.commerce.max_images.generation_scope', lambda *args: nullcontext())
    img = base64.b64encode(png((1024, 1536), '#202020')).decode()
    output = SimpleNamespace(status_code=200, json=lambda: {'data': [{'b64_json': img}]})
    edit = AsyncMock(return_value=SimpleNamespace(http_response=output))
    correct = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='stop', message=SimpleNamespace(content=WISH))]))

    @asynccontextmanager
    async def image_client(cfg):
        assert cfg is config
        yield SimpleNamespace(images=SimpleNamespace(with_raw_response=SimpleNamespace(edit=edit)))

    @asynccontextmanager
    async def text_client(**kwargs):
        assert kwargs['api_key'] == config.image_api_key and kwargs['max_retries'] == 0
        yield SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=correct)))

    monkeypatch.setattr(image_service, '_image_api_client', image_client)
    monkeypatch.setattr(image_service, 'AsyncOpenAI', text_client)
    async with client(app) as c:
        owner, headers, draft = await enqueue(app, c)
        assert await app.state.postcard_worker.tick()
        finished = await status(c, draft)
        assert finished['state'] == 'ready' and await rights(app, owner) == 0
        assert (await c.get(ACCOUNT + '/works/' + finished['work_id'] + '/download')).status_code == 200
        assert not await app.state.postcard_worker.tick()
    correct.assert_awaited_once_with(**image_service.postcard_correction_payload(WISH))
    assert edit.await_count == 1
    assert edit.await_args.kwargs['prompt'] == image_service.postcard_prompt('mode_ny')


async def test_song_provider_does_not_download_unverified_cdn(monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr('web_api.commerce.max_songs.generation_scope', lambda *args: nullcontext())
    submit = AsyncMock(return_value='task-1')
    fetch = AsyncMock(return_value={'status': 'SUCCESS', 'data': [{'audioUrl': 'https://other.invalid/track.mp3'}]})
    monkeypatch.setattr('audio_service.generate_song', submit)
    monkeypatch.setattr('audio_service.fetch_song', fetch)
    config = SimpleNamespace(private_media_storage_verified=True, private_media_read_only=False)
    adapter = MaxSongProvider(config, ('audio.example.test',))
    row = dict(product='song_full', owner=str(uuid4()), id=str(uuid4()), provider_job='task-1',
               tags='style', title='song', lyrics='text')
    permission = AsyncMock(return_value=True)
    assert await adapter.submit(row, permission) == 'task-1'
    submit.assert_awaited_once_with('text', 'style', 'song', config=config, authorize=permission)
    with pytest.raises(APIError, match='unverified_provider_host'):
        await adapter.poll(row, permission)
    fetch.assert_awaited_once_with('task-1', config=config, authorize=permission)
    permission.return_value = False
    assert await adapter.poll(row, permission) is None
    assert fetch.await_count == 1


async def test_closed_account_login_and_consent_cannot_activate_commerce(tmp_path, link_env, monkeypatch):
    from dataclasses import replace
    import asyncio

    import httpx

    from test_max_link_api import ORIGIN, logged
    from test_web_privacy import challenge, decide
    from web_api import closed_runtime
    prefs = tmp_path / 'approved'
    prefs.mkdir(mode=0o700)
    settings = replace(approved_env(prefs), database=link_env.path)
    repo = WorkingPrivacyRepository(settings.web_privacy_registry)
    text = 'Синтетическое согласие.\n'
    [doc] = DocumentRegistry(repo).install_approved([
        (Permission.PERSONAL_DATA, '2026.12.04', 'ru', sha256(text.encode()).hexdigest(), text),
    ], activate=True)
    monkeypatch.setattr(APISettings, 'from_env', lambda: settings)
    monkeypatch.setattr('web_api.closed_runtime.SMTPSettings.from_env', lambda: object())
    monkeypatch.setattr('web_api.closed_runtime.SMTPEmailSender', lambda _: link_env.sender)
    monkeypatch.setenv('BOTMAX_CLOSED_SMTP_APPROVED', 'true')
    monkeypatch.setenv('BOTMAX_CLOSED_SMTP_RECIPIENTS', 'alice@example.test')
    app = closed_runtime.closed_app()
    transport = httpx.ASGITransport(app=app, client=('203.0.113.1', 17))
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
        unauthenticated = await client.get('/api/v1/account/privacy/documents')
        assert unauthenticated.status_code == 401
        headers = await logged(client, link_env)
        cookies = client.cookies
        assert cookies.get('__Host-wish_session')
        item = await client.get(f'/api/v1/account/privacy/documents/{doc.reference.document_id}')
        assert item.json()['text'] == text and item.headers['cache-control'] == 'no-store'
        token = await challenge(client, headers, doc)
        assert (await decide(client, headers, token)).json()['receipt']['document']['version'] == '2026.12.04'
        replies = await asyncio.gather(*(client.get('/api/v1/me') for _ in range(24)))
        assert all(reply.status_code == 200 and reply.json() == replies[0].json() for reply in replies)
        assert (await client.get('/api/v1/commerce/offers')).status_code == 404
        assert (await client.get('/docs')).status_code == 404


async def test_max_working_ui_records_exact_terms_in_verified_dialog(tmp_path):
    from test_privacy_max import max_event, sdk_bot, payloads, ACTOR
    from privacy.max_adapter import WorkingMaxPrivacyAdapter
    from privacy.models import Scope
    from privacy.service import PrivacyService

    tmp_path.chmod(0o700)
    repo = WorkingPrivacyRepository.initialize(tmp_path / 'max-consents.sqlite3')
    body = 'Синтетическая оферта\n\n'
    [doc] = DocumentRegistry(repo).install_approved([
        (Permission.TERMS, '2026.12.04', 'ru', sha256(body.encode()).hexdigest(), body),
    ], activate=True)
    bot = sdk_bot()
    adapter = WorkingMaxPrivacyAdapter(repo.path)
    other = max_event(bot, 'pv:doc:1', kind='chat')
    await adapter.callback(other, photo_start_allowed=False)
    bot.send_message.assert_not_called()
    await adapter.callback(max_event(bot, 'pv:doc:1'), photo_start_allowed=False)
    assert any(call.kwargs['text'] == body for call in bot.send_message.await_args_list)
    await adapter.callback(max_event(bot, payloads(bot)['Принять оферту']), photo_start_allowed=False)
    latest, active, allowed = PrivacyService(repo).consent_status(ACTOR, Permission.TERMS, Scope())
    assert active and allowed and latest.document == doc.reference


def test_preflight_sees_local_only_production_commits(tmp_path, monkeypatch):
    import runpy
    import subprocess
    from pathlib import Path

    def git(path, *args):
        return subprocess.check_output(['git', '-C', str(path), *args], stderr=subprocess.DEVNULL).decode().strip()

    production = tmp_path / 'max'
    candidate = tmp_path / 'web'
    production.mkdir()
    git(production, 'init')
    for key, value in (('user.email', 'synthetic@example.test'), ('user.name', 'Synthetic')):
        git(production, 'config', key, value)
    (production / 'price.py').write_text('PRICE = 1\n')
    git(production, 'add', '.')
    git(production, 'commit', '-m', 'base')
    base = git(production, 'rev-parse', 'HEAD')
    git(tmp_path, 'clone', str(production), str(candidate))
    for key, value in (('user.email', 'synthetic@example.test'), ('user.name', 'Synthetic')):
        git(candidate, 'config', key, value)
    (production / 'price.py').write_text('PRICE = 2\n')
    git(production, 'commit', '-am', 'local price')
    (candidate / 'release.py').write_text('RELEASE = True\n')
    git(candidate, 'add', '.')
    git(candidate, 'commit', '-m', 'candidate')
    compare = runpy.run_path(str(Path(__file__).parents[1] / 'ops/web-commercial/release-review.py'))['compare']
    actual = git(production, 'rev-parse', 'HEAD')
    result = compare(candidate, production, git(candidate, 'rev-parse', 'HEAD'), actual)
    assert not result['exact_production_ancestor']
    assert result['changed_on_max'] == result['max_paths_differ'] == 1
    assert result['both_edited_and_different'] == 0
    assert not result['reviewed_production_tree']

    (candidate / 'price.py').write_text('PRICE = 2\nWEB_REVIEW = True\n')
    git(candidate, 'commit', '-am', 'Integrate local change with Web setting')
    review = git(candidate, 'rev-parse', 'HEAD')
    snapshot = compare.__globals__['PRODUCTION_SNAPSHOT']
    for key, value in dict(commit=actual, tree=git(production, 'rev-parse', 'HEAD^{tree}'),
                           base=base, reviewed_integration=review, reviewed_paths={b'price.py'}).items():
        monkeypatch.setitem(snapshot, key, value)
    assert compare(candidate, production, review, actual)['reviewed_production_tree']
    monkeypatch.setitem(snapshot, 'tree', git(production, 'rev-parse', 'HEAD~1^{tree}'))
    assert not compare(candidate, production, review, actual)['reviewed_production_tree']
    monkeypatch.setitem(snapshot, 'tree', git(production, 'rev-parse', 'HEAD^{tree}'))

    (candidate / 'price.py').write_text('PRICE = 1\n')
    git(candidate, 'commit', '-am', 'Unreviewed price regression')
    drift = compare(candidate, production, git(candidate, 'rev-parse', 'HEAD'), actual)
    assert not drift['reviewed_production_tree']


async def test_kling_keeps_source_private_and_polls_saved_task(tmp_path):
    import httpx
    import respx
    from botocore.exceptions import ClientError
    from pathlib import Path

    from config import Config
    from private_media import PrivateMedia
    from video_service import PHOTO_ANIMATION_PROMPT, TASK_URL
    from web_api.account_data.media import Asset, version
    from web_api.commerce.max_motion import MaxMotionFulfillment, SOURCE_TTL

    class Storage:
        objects = {}
        issued = []

        def get_bucket_acl(self, *, Bucket):
            assert Bucket == 'test-private'
            owner = {'Type': 'CanonicalUser', 'ID': 'owner'}
            return {'Owner': owner, 'Grants': [{'Grantee': owner}]}

        def get_bucket_policy(self, *, Bucket):
            return {'Policy': '{"Statement":[]}'}

        def head_object(self, *, Bucket, Key):
            if Key not in self.objects:
                raise ClientError({'Error': {'Code': 'NoSuchKey'}}, 'HeadObject')
            return self.objects[Key]

        def put_object(self, *, Bucket, Key, Body, ContentType, Metadata, CacheControl, ContentDisposition):
            assert Bucket == 'test-private' and ContentType == 'image/jpeg' and CacheControl == 'private, no-store'
            assert Body.startswith(b'\xff\xd8')
            self.objects[Key] = {'ContentLength': len(Body), 'ContentType': ContentType, 'Metadata': Metadata}

        def generate_presigned_url(self, action, *, Params, ExpiresIn, HttpMethod):
            assert action == 'get_object' and HttpMethod == 'GET' and ExpiresIn == SOURCE_TTL
            assert Params['Key'] in self.objects and Params['Bucket'] == 'test-private'
            value = 'https://test-private.storage.test/' + Params['Key'] + '?X-Amz-Signature=synthetic'
            self.issued.append(value)
            return value

    config = Config('synthetic', tmp_path / 'unused', piapi_key='local-test', private_media_enabled=True,
                    private_media_bucket='test-private', private_media_registry=tmp_path / 'media.sqlite3',
                    private_media_storage_verified=True, private_media_principals=frozenset({'owner'}))
    transport = Storage()
    media = PrivateMedia(config, client=transport)
    options = dict(source_hosts=('test-private.storage.test',), download_hosts=('media.piapi.test',), storage=media)
    with pytest.raises(ValueError):
        MaxMotionFulfillment(config, approved=False, **options)
    adapter = MaxMotionFulfillment(config, approved=True, **options)
    source = tmp_path / 'source.webp'
    Image.new('RGB', (160, 240), 'skyblue').save(source, 'WEBP')
    asset = Asset(source, 'image', source.stat().st_size, version(source.stat()), sha256(source.read_bytes()).hexdigest())
    row = dict(id=str(uuid4()), owner=str(uuid4()), product='animation', theme='photo_animation')
    cdn = 'https://media.piapi.test/api/result.mp4'
    content = (Path(__file__).parent / 'fixtures' / 'web-account-media' / 'test-motion.mp4').read_bytes()

    with respx.mock() as routes:
        submitted = routes.post(TASK_URL).respond(200, json={'data': {'task_id': 'accepted'}})
        try:
            await adapter.submit(row, 1, (asset,), authorize=AsyncMock(side_effect=(True, False)), earlier_frame=None)
        except APIError as error:
            assert error.code == 'consent_required'
        else:
            pytest.fail('revocation did not stop the paid request')
        assert submitted.call_count == 0
        task = await adapter.submit(row, 1, (asset,), authorize=AsyncMock(return_value=True), earlier_frame=None)
        assert task == 'accepted'
        assert len(transport.objects) == 1
        assert submitted.call_count == 1
        request = submitted.calls[0].request
        parameters = json.loads(request.content)['input']
        assert parameters['image_url'] == transport.issued[-1] and parameters['prompt'] == PHOTO_ANIMATION_PROMPT
        assert request.headers['X-API-Key'] == 'local-test'
        routes.get(TASK_URL + '/' + task).mock(side_effect=(
            httpx.Response(200, json={'data': {'status': 'processing'}}),
            httpx.Response(200, json={'data': {'status': 'completed', 'output': {'video': cdn}}}),
        ))
        downloaded = routes.get(cdn).respond(200, content=content)
        assert await adapter.poll(row, 1, task) is None
        assert await adapter.poll(row, 1, task) == content
        assert submitted.call_count == 1 and downloaded.call_count == 1
        assert 'X-API-Key' not in downloaded.calls[0].request.headers


async def test_working_cabinet_uses_real_adapters_and_protects_stages(tmp_path, link_env, monkeypatch):
    import base64
    from dataclasses import replace
    from datetime import datetime, timezone
    import httpx
    import os

    from accounts.storage import connect
    from config import Config
    from entitlements.image_authority import ImageAuthority
    from entitlements.image_ipc import ImageClient, wallet_action
    from web_payment_checkout import WebCheckoutStore
    from payment_receipts.split import Endpoint, listen
    from payment_receipts.guard import install_target_guard
    from test_max_link_api import ORIGIN, logged
    from test_web_postcard_upload import action, consent_all, grant, upload, url, WISH
    from web_api.commerce.max_photos import MaxPhotoFulfillment
    from web_api.commerce.private_adapter import BUCKET, PRINCIPAL, SyntheticS3
    from web_api.commerce.working import WorkingCommerce, WorkingProfile

    consent = tmp_path / 'working'
    consent.mkdir(mode=0o700)
    settings = replace(approved_env(consent), database=link_env.path,
        working_commerce=True, web_commerce_enabled=True, web_account_data_enabled=True,
        web_postcard_upload_enabled=True, web_postcard_ai_enabled=True, web_postcard_private_media_enabled=True,
        web_prodamus_enabled=True, payment_receipt_enforcement=True)
    registry = WorkingPrivacyRepository(settings.web_privacy_registry)
    bundle = []
    for permission in Permission:
        body = f'Синтетический документ {permission.value}.'
        bundle.append((permission, 'synthetic-photo-tests-1', 'ru', sha256(body.encode()).hexdigest(), body))
    DocumentRegistry(registry).install_approved(bundle, activate=True)
    privacy = WorkingWebPrivacy(registry)
    await WebCheckoutStore(settings.database, hostname='fixture.payform.ru').install()
    async with connect(settings.database, 5) as db:
        await db.execute('CREATE TABLE live_payment_scope(identity TEXT PRIMARY KEY)')
        await db.execute("INSERT INTO live_payment_scope VALUES('synthetic-authority')")
        await install_target_guard(db, 'synthetic-authority', 'web', '/unused-signing-key', 'ed25519:fixture')
        await db.execute('CREATE TABLE image_rights_cutover(cohort TEXT PRIMARY KEY)')
        await db.execute("INSERT INTO image_rights_cutover VALUES('synthetic')")
        await db.commit()
    workspace = tmp_path / 'commerce'
    workspace.mkdir(mode=0o700)
    from media_lifecycle_runtime import STATE, ManagedLedger, ensure_configured

    ledger = tmp_path / 'retention.sqlite3'
    ManagedLedger(ledger, initialize=True)
    monkeypatch.setenv(STATE, str(ledger))
    ensure_configured()
    config = Config('local-test', tmp_path/'unused', image_api_key='wire-test', image_model='gpt-image-1',
                    private_media_registry=workspace/'provider-media.sqlite3', private_media_bucket=BUCKET,
                    private_media_access_key_id='offline-test', private_media_secret_access_key='offline-test',
                    private_media_storage_verified=True, private_media_enabled=True, ttapi_key='wire-test',
                    private_media_principals=frozenset({PRINCIPAL}))
    profile = WorkingProfile(workspace, config, ('audio.example.test',),
        Endpoint(tmp_path/'links', os.getuid()), 'fixture.payform.ru', False)
    finance = ImageClient(Endpoint(tmp_path/'rights', os.getuid()))
    rights_file = tmp_path / 'image-rights.sqlite3'
    rights_file.touch(mode=0o600)
    authority = ImageAuthority(rights_file, clock=link_env.clock)
    await authority.install()
    async with connect(rights_file, 5) as db:
        await db.executemany("INSERT INTO image_imports VALUES (?,'synthetic',0)", [('max',), ('web',)])
        await db.commit()
    working = WorkingCommerce(settings, privacy, finance, profile, approved_emails={'alice@example.test'},
                              clock=link_env.clock)
    def storage_response(stage, value):
        if stage == 'head':
            return {**value, 'ETag': '"' + value['Metadata']['sha256'][:32] + '"',
                    'LastModified': datetime.fromtimestamp(link_env.clock(), timezone.utc)}
        return value

    working.worker.editor.private_media.storage.client = SyntheticS3(workspace / 'fixture-objects', fault=storage_response)
    raw_output = base64.b64encode(png((1024, 1536), 'navy')).decode()
    reply = SimpleNamespace(status_code=200, json=lambda: {'data': [{'b64_json': raw_output}]})
    edit = AsyncMock(return_value=SimpleNamespace(http_response=reply))
    correct = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='stop', message=SimpleNamespace(content=WISH))]))

    @asynccontextmanager
    async def image_client(cfg):
        assert cfg is config
        yield SimpleNamespace(images=SimpleNamespace(with_raw_response=SimpleNamespace(edit=edit)))

    @asynccontextmanager
    async def text_client(**kwargs):
        assert kwargs['api_key'] == config.image_api_key and kwargs['max_retries'] == 0
        yield SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=correct)))

    monkeypatch.setattr(image_service, '_image_api_client', image_client)
    monkeypatch.setattr(image_service, 'AsyncOpenAI', text_client)
    monkeypatch.setattr('web_api.commerce.max_images.load_style_reference', lambda scene: None)
    from web_api.closed_runtime import ClosedSender

    app = create_app(settings, sender=ClosedSender(working.approved_emails, link_env.sender),
                     clock=link_env.clock, privacy_backend=privacy, account_data_backend=working.data, commerce_backend=working, editor_backend=working.worker)
    assert type(working.postcards.editor_provider) is MaxImageProvider
    assert type(working.service_orders.provider) is MaxSongProvider
    assert type(working.fulfillment.provider.photos) is MaxPhotoFulfillment

    with pytest.raises(ValueError):
        WorkingCommerce(settings, privacy, finance, replace(profile, issue_links=True),
                        approved_emails={'alice@example.test'})

    def no_workers():
        pytest.fail('Working workers must stay stopped while provider approval is absent')

    monkeypatch.setattr(working.worker, 'running', no_workers)
    server = await listen(finance.endpoint.path, os.getuid(), wallet_action(authority, settings.database, 'web'))
    async with server, app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=('203.0.113.1', 17))
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as browser:
            assert (await browser.get('/api/v1/commerce/packages')).status_code == 401
            headers = await logged(browser, link_env)
            offers = (await browser.get('/api/v1/commerce/packages')).json()
            assert offers['mode'] == 'working' and offers['editor_enabled'] and not offers['sales_open']
            fulfillment_path = '/api/v1/commerce/fulfillment'
            catalog = (await browser.get(fulfillment_path)).json()
            assert catalog['photo_subjects']['photo_temp_fam3'] == ['group_adults', 'group_children']
            family = {'idempotency_key': str(uuid4()), 'product': 'photosession',
                      'offer': '590', 'theme': 'photo_temp_fam3', 'subject': 'adult'}
            assert (await browser.post(fulfillment_path, headers=headers, json=family)).status_code == 422
            created_family = await browser.post(fulfillment_path, headers=headers,
                                                json={**family, 'subject': 'group_children'})
            assert created_family.status_code == 200, created_family.text
            required = await browser.get(fulfillment_path + '/' + created_family.json()['id'] + '/permissions')
            assert {item['permission'] for item in required.json()['items']} == {
                Permission.PHOTO, Permission.THIRD_PARTY_PHOTO, Permission.CHILD_REPRESENTATIVE,
            }
            editor_path = '/api/v1/commerce/editor'
            options = await browser.get(editor_path)
            assert options.status_code == 200, options.text
            assert options.json()['builder']['templates']['newyear'] == [list(item) for item in builder_catalog()['templates']['newyear']]
            draft = {'theme': 'builder', 'idempotency_key': str(uuid4()), 'design': {
                'event': 'newyear', 'template': 'ny_stage_stars', 'people': 3,
                'photos': ['own_adult', 'group_children'],
            }}
            created = await browser.post(editor_path, headers=headers, json=draft)
            assert created.status_code == 200, created.text
            assert created.json()['title'] == 'Открытка · Сцена и золотые звёзды'
            assert (await browser.post(editor_path, headers=headers, json=draft)).json() == created.json()
            altered = {**draft, 'design': {'event': 'newyear', 'template': 'mode_ny'}}
            assert (await browser.post(editor_path, headers=headers, json=altered)).status_code == 409
            wrong_event = {**draft, 'design': {'event': 'birthday', 'template': 'ny_stage_stars'}}
            assert (await browser.post(editor_path, headers=headers, json=wrong_event)).status_code == 422
            custom = {**draft, 'design': {'event': 'newyear', 'subject': 'person',
                                          'style': 'photo', 'details': 'Снежный лес'}}
            assert (await browser.post(editor_path, headers=headers, json=custom)).json()['error']['code'] == 'design_consent_required'
            account_orders = (await browser.get('/api/v1/account/orders')).json()['items']
            assert {item['id'] for item in account_orders} == {created.json()['id'], created_family.json()['id']}
            assert (await browser.get('/api/v1/commerce/postcards')).status_code == 404
            first = created.json()
            assert len(first['photos']) == 2 and first['photos'][0]['id'] == first['slot']
            second = {**first, 'slot': first['photos'][1]['id']}
            assert (await action(browser, headers, first)).json()['error']['code'] == 'draft_incomplete'
            await consent_all(browser, headers, first)
            transferred = await upload(browser, headers, first, png((160, 240), 'brown'))
            assert transferred.status_code == 200, transferred.text
            assert (await browser.post(url(first, '/wish'), headers=headers, json={'wish': WISH})).status_code == 200
            await consent_all(browser, headers, second)
            denied = await upload(browser, headers, second, png((160, 240), 'green'))
            assert denied.json()['error']['code'] == 'photo_permission_required'
            await grant(browser, headers, second, 'third_party_photo_authorization', 'attest')
            await grant(browser, headers, second, 'child_data_representative_confirmation', 'attest')
            transferred = await upload(browser, headers, second, png((160, 240), 'green'))
            assert transferred.status_code == 200, transferred.text
            assert all(photo['ready'] for photo in transferred.json()['photos'])
            assert (await browser.get(url(second, '/preview'))).status_code == 200
            owner = (await browser.get('/api/v1/me')).json()['id']
            assert await authority.trial('web', owner, claim=True)
            queued = await action(browser, headers, first)
            assert queued.status_code == 202, queued.text
            assert await working.worker.tick()
            result = (await browser.get(editor_path + '/' + first['id'])).json()
            assert result['state'] == 'ready', result
            assert (await browser.get('/api/v1/account/works/' + result['work_id'] + '/download')).status_code == 200
            assert await authority.available('web', owner, 'postcard') == 0
            assert edit.await_count == 1 and correct.await_count == 1
            assert 'exactly 3 distinct people' in edit.await_args.kwargs['prompt']
            assert len(edit.await_args.kwargs['image']) == 2
            monkeypatch.setattr(working, 'approved_emails', frozenset({'someone-else@example.test'}))
            assert (await browser.get('/api/v1/commerce/packages')).status_code == 401
