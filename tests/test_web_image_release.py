"""Limited Web release through the live cabinet, wallet and Prodamus receipt paths."""
import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

import image_service
from accounts.storage import connect
from config import Config
from entitlements.image_ipc import ImageClient, wallet_action
from media_lifecycle_runtime import STATE, ManagedLedger, ensure_configured
from payment_receipts.live_links import LINK_REPORT_LIMIT, LINK_TIMEOUT, link_action
from payment_receipts.split import Endpoint, listen
from privacy.documents import DocumentRegistry, LinkingDocumentKind
from privacy.models import Permission
from privacy.repository import WorkingPrivacyRepository
from prodamus import sign_payload
from test_account_linking import link_env
from test_max_link_api import ORIGIN, logged
from test_web_live_payform import live_payform
from test_web_postcard_upload import action, consent_all, declare, upload, url, WISH
from test_web_working_components import approved_env, png
from web_api.app import create_app
from web_api.closed_runtime import ClosedSender
from web_api.commerce.private_adapter import BUCKET, PRINCIPAL, SyntheticS3
from web_api.commerce.working import IMAGE_ROUTES, WorkingCommerce, WorkingProfile
from web_api.privacy_backend import WorkingWebPrivacy


@pytest.fixture
async def image_release(tmp_path, link_env, monkeypatch):
    docs = tmp_path / 'documents'
    docs.mkdir(mode=0o700)
    reviewer = str(uuid4())
    settings = replace(approved_env(docs), database=link_env.path, admin_accounts=(reviewer,),
        max_linking_enabled=True, linking_secret=link_env.settings.secret,
        working_commerce=True, web_commerce_enabled=True, web_account_data_enabled=True,
        web_postcard_upload_enabled=True, web_postcard_ai_enabled=True, web_postcard_private_media_enabled=True,
        web_prodamus_enabled=True, payment_receipt_enforcement=True)
    working_registry = WorkingPrivacyRepository(settings.web_privacy_registry)
    terms = 'Синтетические условия ограниченного коммерческого испытания.'
    fingerprint = sha256(terms.encode()).hexdigest()
    registry = DocumentRegistry(working_registry)
    registry.install_approved([(kind, 'image-fixture', 'ru', fingerprint, terms)
        for kind in (*Permission, LinkingDocumentKind.TERMS)], activate=True)
    privacy = WorkingWebPrivacy(working_registry)
    live = await live_payform(tmp_path, monkeypatch, split_rights=True, web_db=settings.database, clock=link_env.clock)
    async with connect(live.max_db, 5) as db:
        await db.execute('INSERT INTO users(user_id) VALUES(1001)')
        await db.commit()
    from entitlements.image_authority import VerifiedImagePurchase

    await live.authority.record_purchase(VerifiedImagePurchase('max', 1001, 'f' * 64, 'max-fixture', 2, 200))
    workspace = tmp_path / 'commerce'
    workspace.mkdir(mode=0o700)
    ledger = tmp_path / 'retention.sqlite3'
    ManagedLedger(ledger, initialize=True)
    monkeypatch.setenv(STATE, str(ledger))
    ensure_configured()
    config = Config('web-only', workspace/'unused', image_api_key='image-fixture', image_model='gpt-image-1',
        private_media_registry=workspace/'provider-media.sqlite3', private_media_bucket=BUCKET,
        private_media_access_key_id='offline-test', private_media_secret_access_key='offline-test',
        private_media_storage_verified=True, private_media_enabled=True, private_media_principals=frozenset({PRINCIPAL}))
    links = Endpoint(tmp_path/'payform.sock', os.getuid())
    finance = ImageClient(Endpoint(tmp_path/'rights.sock', os.getuid()), 'linux-rehearsal')
    profile = WorkingProfile(workspace, config, (), links, 'fixture.payform.ru', True, True,
        image_routes=IMAGE_ROUTES, terms_sha256=fingerprint)
    commerce = WorkingCommerce(settings, privacy, finance, profile, approved_emails={'alice@example.test'},
                               clock=link_env.clock)
    storage = commerce.worker.editor.private_media.storage
    storage.client = SyntheticS3(workspace/'objects', fault=lambda stage, value: {
        **value, 'ETag': '"' + value['Metadata']['sha256'][:32] + '"',
        'LastModified': datetime.fromtimestamp(link_env.clock(), timezone.utc)} if stage == 'head' else value)
    picture = base64.b64encode(png((1024, 1536), 'navy')).decode()
    response = SimpleNamespace(status_code=200, json=lambda: {'data': [{'b64_json': picture}]})
    edits = AsyncMock(return_value=SimpleNamespace(http_response=response))

    @asynccontextmanager
    async def image_client(cfg):
        assert cfg is config
        yield SimpleNamespace(images=SimpleNamespace(with_raw_response=SimpleNamespace(edit=edits)))

    @asynccontextmanager
    async def text_client(**kwargs):
        complete = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
            finish_reason='stop', message=SimpleNamespace(content=WISH))]))
        yield SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))

    @asynccontextmanager
    async def manual_ticks():
        yield

    monkeypatch.setattr(image_service, '_image_api_client', image_client)
    monkeypatch.setattr(image_service, 'AsyncOpenAI', text_client)
    monkeypatch.setattr(commerce.worker, 'running', manual_ticks)
    app = create_app(settings, sender=ClosedSender(commerce.approved_emails, link_env.sender), clock=link_env.clock, privacy_backend=privacy,
                     account_data_backend=commerce.data, commerce_backend=commerce, editor_backend=commerce.worker)
    async with await listen(finance.endpoint.path, os.getuid(),
            wallet_action(live.authority, settings.database, 'web', max_path=live.max_db, images_only=True)), \
        await listen(links.path, os.getuid(), link_action(live.scope, issue_enabled=True, image_packages_only=True,
            report_accounts=(reviewer,)), timeout=LINK_TIMEOUT, reply_limit=LINK_REPORT_LIMIT), \
        app.router.lifespan_context(app):
        yield app, live, edits


async def test_image_release_purchase_generation_link_and_refund(image_release, link_env):
    app, live, edits = image_release
    commerce = app.state.commerce
    transport = httpx.ASGITransport(app=app, client=('203.0.113.1', 17))
    editor = '/api/v1/commerce/editor'

    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        headers = await logged(browser, link_env)
        owner = (await browser.get('/api/v1/me')).json()['id']
        options = (await browser.get('/api/v1/commerce/packages')).json()
        assert options['image_routes'] == sorted(IMAGE_ROUTES) and options['other_services'] is False
        for route in ('services', 'fulfillment'):
            assert (await browser.get('/api/v1/commerce/' + route)).status_code == 404

        async def make(theme, product='postcard'):
            body = {'idempotency_key':str(uuid4()), 'product':product, 'theme':theme}
            if theme == 'builder':
                body['design'] = {'event':'newyear', 'template':'ny_stage_stars', 'people':1, 'photos':['own_adult']}
            response = await browser.post(editor, headers=headers, json=body)
            assert response.status_code == 200, response.text
            draft = response.json()
            if theme != 'builder':
                draft = await declare(browser, headers, draft)
            await consent_all(browser, headers, draft)
            uploaded = await upload(browser, headers, draft, png((160, 240), 'brown'))
            assert uploaded.status_code == 200, uploaded.text
            saved = await browser.post(url(draft, '/wish'), headers=headers, json={'wish': WISH})
            assert saved.status_code == 200, saved.text
            return draft

        async def generate(draft, expected):
            for response in await asyncio.gather(*(action(browser, headers, draft) for _ in range(2))):
                assert response.status_code == 202, response.text
            assert await commerce.worker.tick()
            state = (await browser.get(editor + '/' + draft['id'])).json()
            assert state['state'] == expected, state
            if expected == 'ready':
                assert (await browser.get('/api/v1/account/works/' + state['work_id'] + '/download')).status_code == 200
            return state

        free = await make('winter')
        trial = await browser.post('/api/v1/commerce/postcards/trial', headers=headers, json={})
        assert trial.status_code == 200, trial.text
        await generate(free, 'ready')
        assert await live.authority.available('web', owner, 'postcard') == 0

        documents = await browser.get('/api/v1/account/privacy/documents')
        terms = next(doc for doc in documents.json()['documents'] if doc['permission'] == 'terms_acceptance')
        challenge = await browser.post('/api/v1/account/privacy/challenge', headers=headers, json={
            'permission': 'terms_acceptance', 'action': 'accept',
            'document': {field: terms[field] for field in ('id', 'version', 'sha256')},
        })
        assert challenge.status_code == 200, challenge.text
        accepted = await browser.post('/api/v1/account/privacy/decision', headers=headers, json={
            'challenge': challenge.json()['challenge'],
        })
        assert accepted.status_code == 200, accepted.text
        command = {'package':'three', 'idempotency_key':str(uuid4())}
        orders = await asyncio.gather(*(browser.post('/api/v1/commerce/checkout', headers=headers, json=command)
                                        for _ in range(3)))
        assert all(order.status_code == 200 for order in orders), [order.text for order in orders]
        checkout = orders[0].json()
        assert {item.json()['id'] for item in orders} == {checkout['id']} and len(live.payform.requests) == 1
        intent = await live.scope.web.store.issued_intent('web-' + checkout['id'])
        receipt = {'order_num':intent.order.order_num, 'order_id':'fixture-01', 'payment_status':'success',
                   'sum':'199.00', 'products':[{'name':intent.order.product_name,'price':'199.00','quantity':'1'}]}
        assert (await live.scope.receive(receipt, 'invalid')).outcome == 'rejected'
        signature = sign_payload(receipt, live.cfg.prodamus_secret_key)
        await asyncio.gather(*(live.scope.receive(receipt, signature) for _ in range(3)))
        assert await live.authority.available('web', owner, 'vision_board') == 3
        status = await browser.get('/api/v1/commerce/checkout/' + checkout['id'])
        assert status.json()['state'] == 'paid', status.text
        assert (await browser.get('/api/v1/admin/commerce')).status_code == 404

        await generate(await make('career', 'vision_board'), 'ready')
        edits.side_effect = image_service.ImageModerationError('synthetic refusal')
        refused = await make('winter')
        await generate(refused, 'blocked')
        edits.side_effect = None
        assert await live.authority.available('web', owner, 'postcard') == 2

        refund = await live.authority.hold_refund('web', receipt['order_num'], 1, 'review-refund')
        assert await live.authority.available('web', owner, 'postcard') == 1
        amount = refund['amount']
        one = await live.authority.settle_refund('review-refund', 'confirmed', 'a'*64, amount=amount)
        assert await live.authority.settle_refund('review-refund', 'confirmed', 'a'*64, amount=amount) == one
        assert await live.authority.available('web', owner, 'postcard') == 1

        prefix = '/api/v1/account/max-link/'
        started = await browser.post(prefix+'start', headers=headers, json={})
        assert started.status_code == 200, started.text
        operation = started.json()['operation']['operation_id']
        await app.state.linking.claim_from_max(1001, started.json()['code'])
        await app.state.linking.confirm_from_max(1001, operation)
        terms = (await browser.get(prefix+'status')).json()['terms']
        accepted = {field: terms[field] for field in ('id', 'version', 'sha256')}
        result = await browser.post(prefix+'confirm', headers=headers, json={'accepted':accepted, 'operation_id':operation})
        assert result.status_code == 200, result.text
        balance = await browser.get('/api/v1/account/image-balance')
        assert balance.json()['available'] == 3, balance.text
        assert await live.authority.available('max', 1001, 'postcard') == 3
        repeat_trial = await browser.post('/api/v1/commerce/postcards/trial', headers=headers, json={})
        assert repeat_trial.json()['error']['code'] == 'trial_unavailable'
        await generate(await make('builder'), 'ready')
        assert await live.authority.available('max', 1001, 'postcard') == 2

        edits.side_effect = image_service.GenerationTimeoutError('synthetic unknown outcome')
        uncertain = await make('winter')
        await generate(uncertain, 'unknown')
        calls = edits.await_count
        result = await action(browser, headers, uncertain, what='reconcile')
        assert result.json()['state'] == 'unknown'
        assert edits.await_count == calls and await live.authority.available('max', 1001, 'postcard') == 1

        reservation = await live.authority.find('web', owner, generation=f"web-postcard:{uncertain['id']}:generation")
        from entitlements.models import VerifiedOutcome

        await live.authority.move('web', owner, reservation.id, 'released', 'verified-manual-refusal',
                                  VerifiedOutcome('failed', 'c'*64))
        assert (await action(browser, headers, uncertain, what='reconcile')).json()['state'] == 'blocked'
        assert await live.authority.available('max', 1001, 'postcard') == 2

        from payment_receipts.commerce_report import snapshot

        report = await snapshot(live.scope, link_env.clock.now-1, link_env.clock.now+1)
        assert [row for row in report['sales'] if row['channel'] == 'web'] == [
            {'channel':'web', 'product':'postcards', 'sales':1, 'amount_kopecks':19900, 'buyers':1},
        ]
        assert report['image_refunds'][0]['amount_kopecks'] == amount



async def test_deployed_factory_prepares_shared_accounts_and_keeps_closed_signup(image_release, link_env, monkeypatch, tmp_path):
    import json
    from pathlib import Path
    from shutil import copyfile
    from web_api.owner_cabinet import owner_app

    previous, _, _ = image_release
    workspace = previous.state.commerce.worker.lock_path.parent
    directory = tmp_path/'owner'
    directory.mkdir(mode=0o700)
    directory.chmod(0o710)
    web = directory/'accounts.sqlite3'
    copyfile(link_env.path, web)
    web.chmod(0o640)
    (directory/'privacy').mkdir(mode=0o700)
    registry = directory/'privacy'/'privacy.sqlite3'
    WorkingPrivacyRepository.initialize(registry)
    text = 'Синтетическое разрешение для проверки запуска.'
    pin = sha256(text.encode()).hexdigest()
    DocumentRegistry(WorkingPrivacyRepository(registry)).install_approved([
        (kind, 'factory-fixture', 'ru', pin, text) for kind in Permission
    ], activate=True)
    (workspace/'host.json').write_text('{"hostname":"fixture.payform.ru"}')
    (workspace/'provider.json').write_text(json.dumps({
        'image_api_key':'wire-image', 'image_model':'gpt-image-1', 'image_quality':'medium',
        'bucket':BUCKET, 'storage_endpoint':'https://storage.example.test', 'storage_region':'fixture',
        'storage_access_key':'wire-access', 'storage_secret_key':'wire-secret', 'storage_principals':PRINCIPAL,
    }))
    for path in (workspace/'provider.json', workspace/'host.json'):
        path.chmod(0o600)
    config = {
        'WEB_API_DATABASE':web, 'WEB_PRIVACY_REGISTRY':registry, 'WEB_API_AUTH_SECRET':'b'*32,
        'BOTMAX_OWNER_DATA_ROOT':directory, 'BOTMAX_OWNER_ACCOUNT_READER_GID':os.getgid(),
        'WEB_WORKING_COMMERCE':'true', 'WEB_IMAGE_ROUTES':'postcard', 'WEB_PRIVACY_ENABLED':'true',
        'WEB_COMMERCE_ENABLED':'true', 'WEB_ACCOUNT_DATA_ENABLED':'true', 'WEB_POSTCARD_UPLOAD_ENABLED':'true',
        'WEB_POSTCARD_AI_ENABLED':'true', 'WEB_POSTCARD_PRIVATE_MEDIA_ENABLED':'true', 'WEB_PRODAMUS_ENABLED':'true',
        'PAYMENT_RECEIPT_ENFORCEMENT':'true', 'WEB_PRIVATE_STORAGE_APPROVED':'true',
        'WEB_COMMERCIAL_DATA':workspace, 'WEB_COMMERCE_TERMS_SHA256':pin,
        'WEB_PROVIDER_CONFIG':workspace/'provider.json', 'WEB_PAYMENT_HOST_CONFIG':workspace/'host.json',
        'WEB_PAYMENT_LINK_SOCKET':previous.state.commerce.payment.web.endpoint.path,
        'WEB_PAYMENT_LINK_UID':os.getuid(), 'WEB_IMAGE_AUTHORITY_SOCKET':previous.state.image_wallet.endpoint.path,
        'WEB_IMAGE_AUTHORITY_UID':os.getuid(), 'WEB_IMAGE_AUTHORITY_COHORT':'linux-rehearsal',
        'BOTMAX_CLOSED_SMTP_RECIPIENTS':'alice@example.test', 'BOTMAX_CLOSED_ADMIN_EMAILS':'alice@example.test',
        'BOTMAX_CLOSED_SMTP_APPROVED':'true', 'SMTP_HOST':'localhost', 'SMTP_PORT':465,
        'SMTP_FROM_EMAIL':'sender@example.test', 'SMTP_TLS_MODE':'tls',
    }
    if os.getgid() == 0:
        pytest.skip('Shared directory test requires a non-root reader group')
    for key, value in config.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setattr('web_api.closed_runtime.SMTPEmailSender', lambda _: link_env.sender)
    app = owner_app()
    wallet_listening = asyncio.Event()
    real_call = ImageClient.call

    async def delayed_wallet(self, owner, operation, **args):
        if operation == 'provisioned':
            await wallet_listening.wait()
        return await real_call(self, owner, operation, **args)

    monkeypatch.setattr(ImageClient, 'call', delayed_wallet)
    async with app.router.lifespan_context(app):
        for suffix in ('-wal', '-shm'):
            assert Path(str(web)+suffix).stat().st_mode & 0o777 == 0o640
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('203.0.113.2', 17)),
                                     base_url=ORIGIN) as browser:
            assert (await browser.get('/api/v1/health/ready')).status_code == 200
            assert not app.state.commerce.wallet_ready
            wallet_listening.set()
            token = await logged(browser, link_env)
            role = await browser.get('/api/v1/account/owner-mode')
            assert role.json() == {'admin':False, 'max_linking':False, 'image_commerce':True}
            options = (await browser.get('/api/v1/commerce/packages')).json()
            assert options['image_routes'] == ['postcard'] and options['sales_open'] is False
            disabled = await browser.post('/api/v1/commerce/editor', headers=token,
                json={'theme':'career','product':'vision_board','idempotency_key':str(uuid4())})
            assert disabled.status_code == 404
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('203.0.113.3', 17)),
                                     base_url=ORIGIN) as guest:
            csrf = (await guest.get('/api/v1/auth/csrf')).json()['csrf_token']
            count = len(link_env.sender.messages)
            await guest.post('/api/v1/auth/email/request', headers={'Origin':ORIGIN,'X-CSRF-Token':csrf},
                             json={'email':'stranger@example.test'})
            assert len(link_env.sender.messages) == count
