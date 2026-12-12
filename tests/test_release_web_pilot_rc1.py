"""Regression coverage for the MAX/Web integration seams, using detached fixtures."""

import asyncio
from contextlib import closing
import sqlite3
from unittest.mock import AsyncMock

from maxapi.types import AttachmentUpload
from maxapi.types.attachments.upload import AttachmentPayload
import pytest

import black_friday_broadcast as broadcasts
from privacy import PrivacyService
from privacy.models import Permission
from test_handlers import message_event
from test_privacy_gates import MAX, USER, apply, owned_working, publish_document, working
from web_api.app import create_app
from web_api.config import APISettings


async def test_parameterized_campaign_honors_consent_and_recovers_without_sending_twice(
        credit_db, owned_working, monkeypatch, tmp_path):
    await credit_db.add_credits(USER, 1)
    await credit_db.add_credits(USER + 1, 1)
    policy = PrivacyService(owned_working)
    document = publish_document(owned_working, Permission.MARKETING)
    event = message_event('')
    event.bot.send_message = AsyncMock(return_value=object())
    monkeypatch.setattr('handlers._reply', AsyncMock(return_value=object()))
    source = tmp_path / 'campaign-fixture'
    source.write_bytes(b'TEST video')
    tokens = iter(('TEST-initial', 'TEST-approved', 'TEST-reuploaded'))

    async def message(_):
        return 'TEST-campaign', [AttachmentUpload(type='video', payload=AttachmentPayload(token=next(tokens)))]

    async def run():
        await broadcasts.send(event, asyncio.Lock(), campaign='TEST-rc1-video', title='TEST',
                              available=lambda: True, message=message, media_paths=(source,))

    await run()
    event.bot.send_message.assert_not_awaited()
    apply(policy, MAX, document)
    real = broadcasts.set_status

    async def stop_before_status(user, status, *, campaign):
        if status == 'sent':
            raise asyncio.CancelledError
        return await real(user, status, campaign=campaign)

    with monkeypatch.context() as scoped:
        scoped.setattr(broadcasts, 'set_status', stop_before_status)
        with pytest.raises(asyncio.CancelledError):
            await run()

    apply(policy, MAX, document, method='revoke')
    await run()
    event.bot.send_message.assert_awaited_once()
    assert event.bot.send_message.await_args.kwargs['user_id'] == USER
    with closing(sqlite3.connect(credit_db.DATABASE_PATH)) as db:
        rows = db.execute('SELECT campaign,user_id,status FROM black_friday_recipients ORDER BY user_id').fetchall()
    assert rows == [('TEST-rc1-video', USER, 'sent'), ('TEST-rc1-video', USER + 1, 'pending')]


async def test_default_factories_keep_legacy_database_and_web_routes_inert(credit_db, tmp_path):
    class NoMailer:
        async def send(self, *args, **kwargs):
            pytest.fail('Factory construction must never send mail')

    await credit_db.add_credits(123, 2)
    settings = APISettings(tmp_path / 'web.sqlite3', b'TEST-secret'.ljust(32, b'x'))
    assert not settings.max_linking_enabled
    assert not any(value for name, value in vars(settings).items()
                   if name.startswith('web_') or name == 'payment_receipt_enforcement')
    app = create_app(settings, sender=NoMailer())
    paths = {getattr(route, 'path', '') for route in app.routes}
    assert not any(path.startswith(('/api/v1/account/', '/api/v1/hooks/', '/api/v1/commerce/', '/__account-test/'))
                   for path in paths)
    assert not settings.database.exists()
    await credit_db.init_db()
    assert (await credit_db.get_user(123))['balance'] == 2
    with closing(sqlite3.connect(credit_db.DATABASE_PATH)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    site_attribution_tables = {'web_max_starts', 'web_max_invoice_sources'}
    assert site_attribution_tables <= tables
    assert not any(name.startswith(('web_', 'entitlement_', 'consent_', 'account_', 'receipt_'))
                   or name in ('media_objects','accounts')
                   for name in tables - site_attribution_tables)
