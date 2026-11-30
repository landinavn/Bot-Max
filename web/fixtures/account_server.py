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
        if email not in EMAILS:
            raise APIError(422, "invalid_request")
        return await super().request_email_code(email, source=source, browser_context=browser_context)


class InboxRequest(StrictSchema):
    challenge_id: str


class MaxFixture(StrictSchema):
    operation_id: str
    code: str


class PaymentFixture(StrictSchema):
    token: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
    scenario: Literal['approve', 'cancel', 'decline', 'expire', 'lost_response', 'replay']


async def make_preview(directory: Path, *, account_data_enabled=True, commerce_enabled=True, generation_enabled=True,
                       clock=time.time, upload_enabled=False, prodamus_mock=False, payment_transport=None,
                       provider_mock=False, ai_transport=None, s3_fault=None):
    directory = directory.resolve(strict=True)
    if directory.is_relative_to(Path(__file__).resolve().parents[2]) or directory.stat().st_mode & 0o077:
        raise ValueError('Use a private local TEST directory outside the repository.')
    from payment_receipts.registry import ANCHOR, DATABASE

    if not prodamus_mock and any(os.path.lexists(directory / name) for name in (ANCHOR, DATABASE)):
        raise ValueError('This TEST directory requires the receipt authority; legacy fallback is prohibited.')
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
    if commerce_enabled and account_data is not None:
        fixtures = Path(__file__).resolve().parents[2] / 'tests' / 'fixtures' / 'web-account-media'
        commerce = SyntheticCommerce(account_data, privacy, commerce_key, SyntheticRenderer(fixtures), clock=clock)
        await commerce.store.install()
        from accounts.storage import connect
        from entitlements.repository import one
        async with connect(path, 3, readonly=True) as db:
            has_provider_drafts = await one(db, 'SELECT 1 FROM web_postcards WHERE private_provider=1 LIMIT 1')
        if has_provider_drafts and (not provider_mock or not os.path.lexists(provider_marker)
                or not (directory / 'provider-media').is_dir()):
            raise ValueError('Existing private provider drafts require the original TEST storage authority.')
        if prodamus_mock:
            from payment_receipts.protocol import MockTransport
            from payment_receipts.registry import ReceiptRegistry
            from web_api.commerce.prodamus_adapter import TestProdamusPayment

            await TestProdamusPayment.check_checkout_store(commerce.store)
            authority = ReceiptRegistry.initialize(directory, clock=clock)
            commerce.payment = TestProdamusPayment(commerce.store, commerce.data.ledger, commerce_key, authority,
                                                   payment_transport if payment_transport is not None else MockTransport())
        await commerce.payment.resume()
    if prodamus_mock and commerce is None:
        raise ValueError('Prodamus rehearsal requires TEST Commerce and Account Data.')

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

    mail = FakeEmailSender()
    settings = APISettings(database=path, secret=token_bytes(32), environment="test",
                           origin=TEST_ORIGIN, secure_cookies=False, max_linking_enabled=True,
                           linking_secret=token_bytes(32), web_privacy_enabled=True,
                           web_account_data_enabled=account_data_enabled,
                           web_commerce_enabled=commerce is not None,
                           web_postcard_generation_enabled=commerce is not None and generation_enabled,
                           web_postcard_upload_enabled=upload_enabled, web_postcard_provider_mock=provider_mock,
                           web_prodamus_enabled=prodamus_mock, payment_receipt_enforcement=prodamus_mock)
    auth_settings = AuthSettings(secret=settings.secret, environment="test", resend_interval=5)
    app = create_app(settings, sender=mail, auth_settings=auth_settings,
                     privacy_backend=privacy, account_data_backend=account_data, commerce_backend=commerce,
                     editor_backend=worker)
    app.state.auth = TestAuth(path, auth_settings, mail)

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

    if commerce is not None:
        @app.post("/__account-test/payments/{identifier}", include_in_schema=False, response_model=CheckoutView)
        async def fixture_payment(identifier: UUIDText, body: PaymentFixture, request: Request):
            account = await current_account(request)
            mutation(request, request.cookies.get(settings.session_cookie))
            row = await commerce.payment.simulate(account.id, identifier, body.token, body.scenario)
            return await checkout_view(row, commerce.payment)

    return app


async def serve(directory, *, upload_enabled, prodamus_mock, provider_mock):
    app = await make_preview(directory, upload_enabled=upload_enabled, prodamus_mock=prodamus_mock,
                             provider_mock=provider_mock)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=4186, access_log=False,
                                           proxy_headers=False))
    if upload_enabled:
        async with app.state.postcard_worker.running():
            await server.serve()
    else:
        await server.serve()


async def main():
    parser = argparse.ArgumentParser(description='Loopback-only Bot-Max TEST cabinet')
    parser.add_argument('--directory', type=Path, help='Existing private directory for restart tests')
    parser.add_argument('--upload', action='store_true', help='Opt into the TEST photo editor and worker')
    parser.add_argument('--mock-prodamus', action='store_true', help='Use the isolated signed payment rehearsal')
    parser.add_argument('--mock-provider', action='store_true', help='Use isolated mock AI and PrivateMedia with the TEST editor')
    args = parser.parse_args()
    if args.directory is not None:
        await serve(args.directory, upload_enabled=args.upload, prodamus_mock=args.mock_prodamus, provider_mock=args.mock_provider)
    else:
        with TemporaryDirectory(prefix="botmax-account-test-") as directory:
            await serve(Path(directory), upload_enabled=args.upload, prodamus_mock=args.mock_prodamus, provider_mock=args.mock_provider)


if __name__ == "__main__":
    asyncio.run(main())
