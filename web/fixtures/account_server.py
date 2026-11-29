"""Loopback TEST server for the account preview. Never import from a runtime entry point."""

import asyncio
from pathlib import Path
import re
from secrets import compare_digest, token_bytes
import sqlite3
from tempfile import TemporaryDirectory

from fastapi import Request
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
from web_api.dependencies import current_account, mutation
from web_api.privacy_backend import SyntheticWebPrivacy, WebPilotRepository
from web_api.routes.auth import preauth
from web_api.schemas import StrictSchema
from web_api.security import APIError


TEST_ORIGIN = "http://127.0.0.1:4173"
PROFILES = {"studio@example.test": "studio", "empty@example.test": "empty"}
MAX_ACTOR = 8201


class TestAuth(AuthService):
    async def request_email_code(self, email, *, source, browser_context=None):
        if email not in PROFILES:
            raise APIError(422, "invalid_request")
        return await super().request_email_code(email, source=source, browser_context=browser_context)


class InboxRequest(StrictSchema):
    challenge_id: str


class MaxFixture(StrictSchema):
    operation_id: str
    code: str


async def make_preview(directory: Path):
    path = directory / "accounts.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE users(user_id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO users VALUES (?)", (MAX_ACTOR,))
    await migrate(path)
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

    mail = FakeEmailSender()
    settings = APISettings(database=path, secret=token_bytes(32), environment="test",
                           origin=TEST_ORIGIN, secure_cookies=False, max_linking_enabled=True,
                           linking_secret=token_bytes(32), web_privacy_enabled=True)
    auth_settings = AuthSettings(secret=settings.secret, environment="test", resend_interval=5)
    app = create_app(settings, sender=mail, auth_settings=auth_settings,
                     privacy_backend=SyntheticWebPrivacy(repository))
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

    @app.get("/__account-test/profile", include_in_schema=False)
    async def profile(request: Request):
        account = await current_account(request)
        row = query("SELECT provider_subject FROM account_identities WHERE account_id=? AND provider='email'",
                    (account.id,))
        if row is None or row[0] not in PROFILES:
            raise APIError(404, "access_denied")
        return {"profile": PROFILES[row[0]]}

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

    return app


async def main():
    with TemporaryDirectory(prefix="botmax-account-test-") as directory:
        app = await make_preview(Path(directory))
        await uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=4186, access_log=False,
                                          proxy_headers=False)).serve()


if __name__ == "__main__":
    asyncio.run(main())
