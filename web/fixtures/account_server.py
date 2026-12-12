"""Loopback TEST server for the account preview. Never import from a runtime entry point."""

import argparse
import asyncio
from contextlib import closing
import os
import stat
import time
from pathlib import Path
from typing import Annotated, Literal
import re
from secrets import compare_digest, token_bytes
from hmac import digest

from aiohttp import ClientSession, web
import aiosqlite
from payment_receipts.registry import new_private_file, verify_private_file
from payment_receipts.settlement import SyntheticSettlement
from payment_receipts.witness import IndependentWitness
from prodamus import sign_payload
from webhook import create_webhook_app
import sqlite3
from tempfile import TemporaryDirectory

from fastapi import Request
from pydantic import Field
import uvicorn

from account_linking.security import code_mac
from accounts.migrations import migrate
from auth.email_sender import FakeEmailSender
from auth.service import AuthService
from auth.settings import AuthSettings
from privacy import DocumentRegistry
from privacy.models import Permission
from web_api.app import create_app
from web_api.config import APISettings
from web_api.commerce.render import SyntheticRenderer
from web_api.commerce.service import SyntheticCommerce
from web_api.routes.commerce import CheckoutView, checkout_view
from web_api.routes.privacy import UUIDText
from web_api.dependencies import current_account, mutation
from web_api.privacy_backend import SyntheticWebPrivacy, WebPilotRepository
from web_api.routes.auth import preauth
from web_api.schemas import StrictSchema
from web_api.security import APIError
from .account_sources import EMAILS, MAX_ACTOR, initialize_sources, open_sources, prepare_legacy_auth_db


TEST_ORIGIN = "http://127.0.0.1:4173"



class TestAuth(AuthService):
    async def request_email_code(self, email, *, source, browser_context=None):
        if email not in (*EMAILS, 'new@example.test'):
            raise APIError(422, "invalid_request")
        return await super().request_email_code(email, source=source, browser_context=browser_context)


class InboxRequest(StrictSchema):
    challenge_id: str


class MaxFixture(StrictSchema):
    operation_id: str
    code: str


class PaymentFixture(StrictSchema):
    token: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
    scenario: Literal['approve', 'cancel', 'decline', 'lost_response', 'replay']


async def payment_scope(directory, witness_path, key, *, clock, sales_open, existing, operators, recover):
    if (witness_path == directory or witness_path.is_relative_to(directory)
            or directory.is_relative_to(witness_path)):
        raise ValueError('Payment witness must be outside the cabinet backup directory')
    root = directory / 'payments'
    pin = witness_path / 'fixture.pin'
    secret = digest(key, b'payment-core-prodamus-fixture', 'sha256').hex()
    if existing:
        verify_private_file(pin)
        witness = IndependentWitness(witness_path, pin.read_text())
        scope = SyntheticSettlement(root, secret, clock=clock, witness=witness,
                                    web_accounts=True, web_links=sales_open)
    else:
        witness = IndependentWitness.provision(witness_path, operators or {})
        new_private_file(pin)
        pin.write_text(witness.key_pin)
        scope = await SyntheticSettlement.provision(root, secret, clock=clock, witness=witness,
                                                    web_accounts=True, web_links=sales_open)
        async with aiosqlite.connect(scope.max_path) as db:
            await db.execute("""INSERT INTO users (user_id,balance,free_trial_used,promo_image_balance,free_animation_count)
                              VALUES (?,17,1,3,2)""", (MAX_ACTOR,))
            await db.commit()
    if recover:
        await scope.recover_pending()
    else:
        await scope._verify_scope()
    return scope


async def make_preview(directory: Path, *, account_data_enabled=True, commerce_enabled=True, generation_enabled=True,
                       clock=time.time, upload_enabled=False, sales_open=True, witness_path=None, webhook_request=None,
                       admin_accounts=(), fulfillment_operators=(), provider_mock=False, ai_transport=None, s3_fault=None, origin=TEST_ORIGIN, operators=None, payment_emulator=True):
    if not payment_emulator and sales_open:
        raise ValueError('Closed pilot requires paused checkout')
    directory = directory.resolve(strict=True)
    if directory.is_relative_to(Path(__file__).resolve().parents[2]) or directory.stat().st_mode & 0o077:
        raise ValueError('Use a private local TEST directory outside the repository.')
    if not commerce_enabled and (directory / 'payments').exists():
        raise ValueError('This TEST directory requires its canonical payment scope')
    from web_api.commerce.private_adapter import MODE_MARKER

    provider_marker = directory / MODE_MARKER
    if (not provider_mock and (os.path.lexists(provider_marker) or os.path.lexists(directory / 'provider-media'))):
        raise ValueError('This TEST directory requires its private provider adapter.')
    if provider_mock and (not upload_enabled or not commerce_enabled or not generation_enabled or not account_data_enabled):
        raise ValueError('Provider rehearsal requires the complete TEST editor.')
    if not provider_mock and (ai_transport is not None or s3_fault is not None):
        raise ValueError('TEST transports require the selected rehearsal.')
    path = directory / "accounts.sqlite3"
    key_path = directory / 'preview.key'
    existing = path.exists()
    if existing:
        info = key_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError('Invalid TEST directory marker.')
        commerce_key = key_path.read_bytes()
        if len(commerce_key) != 32:
            raise ValueError('Invalid TEST directory marker.')
        account_data = open_sources(path, directory) if account_data_enabled else None
        repository = WebPilotRepository(directory / "privacy.sqlite3")
    else:
        if any(directory.iterdir()):
            raise ValueError('An empty isolated TEST directory is required.')
        commerce_key = token_bytes(32)
        new_private_file(path)
        with closing(sqlite3.connect(path)) as db, db:
            prepare_legacy_auth_db(db)
        await migrate(path)
        account_data = await initialize_sources(path, directory)
        repository = WebPilotRepository.initialize(directory / "privacy.sqlite3")
        documents = DocumentRegistry(repository)
        for permission in Permission:
            document = documents.register_draft(
                permission, "TEST-1", "ru",
                f"TEST Тестовый документ. Назначение — проверить интерфейс для категории {permission.value}.\n\n"
                "Действие сохраняется в локальной фикстуре. Текст не устанавливает условий оказания услуг.",
            )
            documents.approve(document.reference.document_id)
            documents.activate(document.reference.document_id)
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as marker:
            marker.write(commerce_key)

    if not account_data_enabled:
        account_data = None
    privacy = SyntheticWebPrivacy(repository)
    commerce = None
    scope = None
    if commerce_enabled and account_data is not None:
        fixtures = Path(__file__).resolve().parents[2] / 'tests' / 'fixtures' / 'web-account-media'
        witness = (Path(witness_path).absolute() if witness_path is not None
                   else directory.with_name(directory.name + '-payment-witness'))
        scope = await payment_scope(directory, witness, commerce_key,
                                    clock=clock, sales_open=sales_open, existing=existing, operators=operators, recover=payment_emulator)
        commerce = SyntheticCommerce(account_data, privacy, commerce_key, SyntheticRenderer(fixtures),
                                     clock=clock, payment_scope=scope)
        await commerce.store.install()
        from accounts.storage import connect
        from entitlements.repository import one
        async with connect(path, 3, readonly=True) as db:
            has_provider_drafts = await one(db, 'SELECT 1 FROM web_postcards WHERE private_provider=1 LIMIT 1')
        if has_provider_drafts and (not provider_mock or not os.path.lexists(provider_marker)
                or not (directory / 'provider-media').is_dir()):
            raise ValueError('Existing private provider drafts require the original TEST storage authority.')
    worker = None
    if upload_enabled:
        if commerce is None or not generation_enabled:
            raise ValueError('TEST upload needs Account Data and postcard generation.')
        from web_api.commerce.editor import Editor
        from web_api.commerce.worker import PostcardWorker

        media = None
        if provider_mock:
            from web_api.commerce.private_adapter import PrivatePostcardMedia, SyntheticS3
            from web_api.commerce.provider import MockOpenAI, fixture_openai
            from web_api.commerce.upload_storage import regular, secure_directory

            if not os.path.lexists(provider_marker):
                if os.path.lexists(directory / 'provider-media'):
                    raise ValueError('Provider TEST marker is unavailable.')
                fd = os.open(provider_marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as file:
                    file.write(b'BOTMAX-provider-test-1')
                    file.flush()
                    os.fsync(file.fileno())
                SyntheticS3._sync(directory)
            if not regular(provider_marker.lstat()) or provider_marker.read_bytes() != b'BOTMAX-provider-test-1':
                raise ValueError('Invalid provider TEST marker.')
            media_root = secure_directory(directory / 'provider-media')
            media = PrivatePostcardMedia(media_root, account_data.media.lifecycle,
                                        SyntheticS3(media_root / 'objects', s3_fault))
            commerce.postcards.private_media = account_data.private_postcards = media
            transport = ai_transport if ai_transport is not None else fixture_openai(fixtures / 'winter.webp')
            commerce.postcards.editor_provider = MockOpenAI(transport, commerce.postcards.renderer.cpu)
        worker = PostcardWorker(Editor(commerce, directory, private_media=media), directory)

    if upload_enabled and commerce is not None:
        from web_api.commerce.fulfillment import Fulfillment, SyntheticFulfillment
        from web_api.commerce.service_orders import ServiceOrders, SyntheticSongProvider

        commerce.service_orders = ServiceOrders(commerce, SyntheticSongProvider(fixtures / 'test-tone.mp3'))
        commerce.service_orders.editor = worker.editor
        await commerce.service_orders.install()
        account_data.service_orders = commerce.service_orders
        commerce.fulfillment = account_data.fulfillment = Fulfillment(commerce, worker.editor, SyntheticFulfillment(fixtures))
        await commerce.fulfillment.install()

    mail = FakeEmailSender()
    settings = APISettings(database=path, secret=token_bytes(32), environment="test",
                           origin=origin, secure_cookies=False, max_linking_enabled=True,
                           linking_secret=token_bytes(32), web_privacy_enabled=True,
                           web_account_data_enabled=account_data_enabled,
                           web_commerce_enabled=commerce is not None,
                           web_postcard_generation_enabled=commerce is not None and generation_enabled,
                           web_postcard_upload_enabled=upload_enabled, web_postcard_provider_mock=provider_mock,
                           admin_accounts=admin_accounts, fulfillment_operators=fulfillment_operators,
                           web_prodamus_enabled=scope is not None, payment_receipt_enforcement=scope is not None)
    auth_settings = AuthSettings(secret=settings.secret, environment="test", resend_interval=5)
    app = create_app(settings, sender=mail, auth_settings=auth_settings,
                     privacy_backend=privacy, account_data_backend=account_data, commerce_backend=commerce,
                     editor_backend=worker)
    app.state.auth = TestAuth(path, auth_settings, mail)
    app.state.payment_scope = scope

    def query(sql, args):
        with sqlite3.connect(path) as db:
            return db.execute(sql, args).fetchone()

    @app.post("/__account-test/inbox", include_in_schema=False)
    async def inbox(body: InboxRequest, request: Request):
        context, _ = await preauth(request)
        row = query(
            """SELECT a.challenge_id FROM auth_challenges a
               JOIN auth_browser_challenges b ON b.challenge_id=a.challenge_id
               WHERE a.challenge_id=? AND b.context_mac=? AND a.expires_at>?
                 AND a.consumed_at IS NULL AND a.invalidated_at IS NULL""",
            (body.challenge_id, context, int(app.state.auth.clock())),
        )
        if row:
            for message in reversed(mail.messages):
                if message.challenge_id == row[0]:
                    return {"code": re.search(r"Ваш код для входа: ([0-9]{6})", message.body)[1]}
        raise APIError(404, "access_denied")

    @app.post("/__account-test/max", include_in_schema=False)
    async def fixture_max(body: MaxFixture, request: Request):
        await current_account(request)
        token = request.cookies.get(settings.session_cookie, "")
        mutation(request, token)
        linking = app.state.linking
        operation = await linking.status(token)
        if operation is None or operation.status != "pending" or operation.operation_id != body.operation_id:
            raise APIError(403, "access_denied")
        row = query("SELECT code_mac FROM account_link_operations WHERE operation_id=?", (body.operation_id,))
        if row is None or not compare_digest(row[0], code_mac(settings.linking_secret, body.code)):
            raise APIError(403, "access_denied")
        await linking.claim_from_max(MAX_ACTOR, body.code)
        await linking.confirm_from_max(MAX_ACTOR, body.operation_id)
        return {"status": "ok"}

    if commerce is not None and payment_emulator:
        @app.post("/__account-test/payments/{identifier}", include_in_schema=False, response_model=CheckoutView | dict[str, str])
        async def fixture_payment(identifier: UUIDText, body: PaymentFixture, request: Request):
            account = await current_account(request)
            mutation(request, request.cookies.get(settings.session_cookie))
            payment = commerce.payment
            view = await payment.read(account.id, identifier)
            if not compare_digest(payment.link_token(view), body.token):
                raise APIError(403, 'access_denied')
            current = await payment.display(view)
            if current not in ('pending', 'confirmed', 'paid') or view.state != 'link_ready':
                raise APIError(409, 'payment_conflict')
            status = {'cancel': 'order_canceled', 'decline': 'order_denied'}.get(body.scenario, 'success')
            notice = payment.fixture_notice(view, status)
            signature = sign_payload(notice, scope.form.secret)
            if webhook_request is None:
                await scope.receive(notice, signature)
            elif await webhook_request(notice, signature) != 200:
                raise APIError(503, 'payment_response_unknown')
            if body.scenario == 'lost_response':
                raise APIError(503, 'payment_response_unknown')
            if view.intent.order.product == 'postcards':
                return await checkout_view(view, payment)
            return {'state': await payment.display(view)}

    return app


async def serve(directory, *, upload_enabled, provider_mock, sales_open, witness_path, site_port, api_port, webhook_port, operator_token_file, closed_pilot):
    operators = None
    if operator_token_file is not None:
        token_path = operator_token_file.absolute()
        if token_path.is_relative_to(directory.resolve()):
            raise ValueError('Keep operator credentials outside the TEST snapshot')
        verify_private_file(token_path)
        operators = {'fixture': token_path.read_text().strip()}
    async with ClientSession(trust_env=False) as http:
        async def submit(notice, signature):
            async with http.post(f'http://127.0.0.1:{webhook_port}/prodamus/webhook', json=notice,
                                 headers={'Sign': signature}, allow_redirects=False) as response:
                return response.status

        app = await make_preview(directory, upload_enabled=upload_enabled, provider_mock=provider_mock,
                                 sales_open=sales_open, witness_path=witness_path, webhook_request=submit,
                                 origin=f'http://127.0.0.1:{site_port}', operators=operators, payment_emulator=not closed_pilot)
        runner = (None if closed_pilot else web.AppRunner(
            create_webhook_app(None, synthetic_settlement=app.state.payment_scope), access_log=None,
        ))
        if runner is not None:
            await runner.setup()
        try:
            if runner is not None:
                await web.TCPSite(runner, '127.0.0.1', webhook_port).start()
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=api_port, access_log=False,
                                                   proxy_headers=False))
            if upload_enabled:
                async with app.state.postcard_worker.running(), app.state.commerce.service_orders.running():
                    await server.serve()
            else:
                await server.serve()
        finally:
            if runner is not None:
                await runner.cleanup()


async def main():
    parser = argparse.ArgumentParser(description='Loopback-only Bot-Max integrated TEST cabinet')
    parser.add_argument('--directory', type=Path, help='Private synthetic state directory')
    parser.add_argument('--witness-directory', type=Path, help='Independent directory outside synthetic state backups')
    parser.add_argument('--upload', action='store_true', help='Enable the TEST photo editor and worker')
    parser.add_argument('--mock-provider', action='store_true', help='Enable isolated AI and private media fixtures')
    parser.add_argument('--closed-pilot', action='store_true', help='Pause checkout and omit the payment emulator and webhook listener')
    parser.add_argument('--pause-sales', action='store_true', help='Keep existing orders active and disable new links')
    parser.add_argument('--operator-token-file', type=Path, help='Private synthetic operator token for initial setup')
    parser.add_argument('--site-port', type=int, default=4173)
    parser.add_argument('--api-port', type=int, default=4186)
    parser.add_argument('--webhook-port', type=int, default=4187)
    args = parser.parse_args()
    ports = (args.site_port, args.api_port, args.webhook_port)
    if len(set(ports)) != 3 or any(not 1024 <= port <= 65535 for port in ports):
        parser.error('Choose three distinct unprivileged ports')
    settings = {'upload_enabled': args.upload, 'provider_mock': args.mock_provider,
                'sales_open': not (args.pause_sales or args.closed_pilot), 'witness_path': args.witness_directory,
                'site_port': args.site_port, 'api_port': args.api_port, 'webhook_port': args.webhook_port,
                'operator_token_file': args.operator_token_file, 'closed_pilot': args.closed_pilot}
    if args.directory is not None:
        await serve(args.directory, **settings)
    else:
        with TemporaryDirectory(prefix='botmax-payment-core-test-') as parent:
            directory = Path(parent) / 'data'
            directory.mkdir(mode=0o700)
            await serve(directory, **settings)


if __name__ == "__main__":
    asyncio.run(main())
