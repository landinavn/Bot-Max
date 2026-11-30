import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import socket
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from maxapi import Dispatcher, Router
from maxapi.context import MemoryContext
from maxapi.context.isolation import SimpleEventIsolation
from maxapi.types import MessageCallback, MessageCreated, User

from privacy import DocumentRegistry, PrivacyService, PrivacySettings
from privacy.errors import ChallengeLimit, ChallengeUnavailable, RegistryUnavailable
from privacy.max_adapter import MaxPrivacyAdapter, verified_peer
from privacy.max_handlers import create_max_router, register_max_privacy
from privacy.max_ui import CALLBACK_LIMIT, DOCUMENTS, MESSAGE_LIMIT, TITLE, units
from privacy.models import Action, Actor, Permission, Scope
from privacy.pilot_repository import PilotRepository
from privacy.repository import PrivacyRepository


PILOT = 34561
CHAT = -45612
BOT = 8080
ACTOR = Actor.from_max(PILOT)
MARKETING = f'pv:doc:{DOCUMENTS.index(Permission.MARKETING)}'
WITHDRAW_ADS = f'pv:withdraw:{DOCUMENTS.index(Permission.MARKETING)}'


def max_user(user_id, *, is_bot=False):
    return User(user_id=user_id, first_name='TEST', is_bot=is_bot)


def sdk_bot():
    async def send(**kwargs):
        return SimpleNamespace(message=SimpleNamespace(body=SimpleNamespace(text=kwargs['text'])))

    return SimpleNamespace(
        me=max_user(BOT, is_bot=True), parse_mode=None, resolve_format=lambda mode: mode,
        send_callback=AsyncMock(return_value=SimpleNamespace(success=True)),
        send_message=AsyncMock(side_effect=send), upload_media=AsyncMock(),
    )


def max_event(bot, payload=None, *, user_id=PILOT, chat=CHAT, kind='dialog', recipient=None,
              bot_sender=BOT, deleted=False, text='/privacy', attachment=False):
    sender = max_user(bot_sender, is_bot=True) if payload is not None else max_user(user_id)
    attachments = [{'type': 'image', 'payload': {
        'photo_id': 1, 'token': 'TEST-IMAGE-TOKEN', 'url': 'https://example.invalid/TEST.png',
    }}] if attachment else []
    message = {
        'sender': sender,
        'recipient': {'chat_type': kind, 'chat_id': chat, 'user_id': user_id if recipient is None else recipient},
        'timestamp': 1,
        'body': {'mid': 'test-mid', 'seq': 1, 'text': text, 'attachments': attachments},
    }
    if payload is None:
        event = MessageCreated(message=message, timestamp=1)
    else:
        event = MessageCallback(message=None if deleted else message, timestamp=1, callback={
            'timestamp': 1, 'callback_id': 'TEST-callback', 'user': max_user(user_id), 'payload': payload,
        })
    event.bot = bot
    return event


def texts(bot):
    return [call.kwargs['text'] for call in bot.send_message.await_args_list]


def payloads(bot):
    return {
        button.text: button.payload
        for row in bot.send_message.await_args.kwargs['attachments'][0].payload.buttons
        for button in row
    }


def register_document(repo, permission=Permission.MARKETING, *, version='1', body='TEST: document'):
    assert body.startswith('TEST')
    registry = DocumentRegistry(repo)
    doc = registry.register_draft(permission, version, 'ru', body)
    registry.approve(doc.reference.document_id)
    return registry.activate(doc.reference.document_id)


def snapshot(source, destination):
    destination.touch(mode=0o600)
    with closing(sqlite3.connect(source)) as db, closing(sqlite3.connect(destination)) as copy:
        db.backup(copy)


@pytest.fixture
def pilot(tmp_path):
    directory = tmp_path / 'private'
    directory.mkdir(mode=0o700)
    path = directory / 'privacy.sqlite3'
    PrivacyRepository.initialize(path)
    repository = PilotRepository.prepare_empty(path)
    settings = PrivacySettings(enabled=True, registry=path, pilot_subject=ACTOR.subject)
    bot = sdk_bot()
    return repository, settings, bot, MaxPrivacyAdapter(settings)


async def click(pilot, payload, **event_kwargs):
    _, _, bot, adapter = pilot
    event = max_event(bot, payload, **event_kwargs)
    await adapter.callback(event, photo_start_allowed=True)
    return event


@pytest.mark.parametrize('kwargs', [
    {'kind': 'chat'}, {'kind': 'channel'}, {'recipient': 1234}, {'bot_sender': 999},
    {'deleted': True}, {'chat': 0}, {'user_id': 1234},
])
async def test_unverified_events_never_read_or_send(pilot, monkeypatch, kwargs):
    _, _, bot, adapter = pilot
    monkeypatch.setattr(adapter, '_service', Mock(side_effect=AssertionError('registry touched')))
    await click(pilot, 'pv:history', **kwargs)
    bot.send_message.assert_not_awaited()
    bot.send_callback.assert_not_awaited()
    adapter._service.assert_not_called()


async def test_register_gates_and_disabled_legacy_dispatch(pilot, tmp_path):
    _, settings, bot, _ = pilot
    dispatcher = Dispatcher(storage=MemoryContext, event_isolation=SimpleEventIsolation())
    absent = tmp_path / 'wholly-absent.sqlite3'
    for invalid in (
        PrivacySettings(), PrivacySettings(enabled=True, registry=absent),
        PrivacySettings(enabled=True, enforcement=True, registry=absent, pilot_subject=ACTOR.subject),
        PrivacySettings(enabled=True, registry=Path('relative'), pilot_subject=ACTOR.subject),
        PrivacySettings(enabled=True, registry=absent, pilot_subject=Actor.from_web(str(uuid4())).subject),
    ):
        assert not register_max_privacy(dispatcher, settings=invalid)
    assert dispatcher.routers == []
    assert not absent.exists()
    legacy = Router()
    calls = []

    @legacy.message_created()
    async def existing(event, context):
        calls.append((event.message.body.text, await context.get_state()))

    dispatcher.include_routers(legacy)
    await dispatcher.handle(max_event(bot))
    assert calls == [('/privacy', None)]
    bot.send_message.assert_not_awaited()

    active = Dispatcher(storage=MemoryContext, event_isolation=SimpleEventIsolation())
    assert register_max_privacy(active, settings=settings)
    active.include_routers(legacy)
    await active.handle(max_event(bot))
    assert texts(bot)[-1] == TITLE
    await active.handle(max_event(bot, user_id=777))
    assert calls[-1] == ('/privacy', None)
    assert len(calls) == 2
    await active.shutdown()
    await dispatcher.shutdown()


async def test_press_only_after_exact_private_document_and_restart(pilot):
    repo, settings, bot, adapter = pilot
    document = 'TEST:  первая строка\n' + 'я𐐷🎉' * 2200 + '\n\n  '
    doc = register_document(repo, body=document)
    await click(pilot, MARKETING)
    messages = bot.send_message.await_args_list
    assert ''.join(call.kwargs['text'] for call in messages[1:-1]) == document
    assert all(not call.kwargs['attachments'] for call in messages[:-1])
    assert all(call.kwargs['user_id'] == PILOT and 'chat_id' not in call.kwargs for call in messages)
    assert all(units(call.kwargs['text']) <= MESSAGE_LIMIT for call in messages)
    approve = payloads(bot)['Предоставить согласие']
    assert len(approve.encode('utf-8')) <= CALLBACK_LIMIT
    assert not PrivacyService(repo).history(ACTOR)
    restarted = MaxPrivacyAdapter(settings)
    await restarted.callback(max_event(bot, approve), photo_start_allowed=True)
    records = PrivacyService(repo).history(ACTOR)
    assert records[0].document == doc.reference
    assert PrivacyService(repo).allows_marketing_messages(ACTOR)
    await adapter.callback(max_event(bot, approve), photo_start_allowed=True)
    assert PrivacyService(repo).history(ACTOR) == records
    assert 'Текущее состояние' in bot.send_callback.await_args.kwargs['message'].text


@pytest.mark.parametrize('outcome', ['exception', 'no-response', 'changed-text'])
async def test_incomplete_document_has_no_action_tokens_and_cleans_logs(pilot, caplog, outcome):
    repo, _, bot, _ = pilot
    register_document(repo, body='TEST legal text with sensitive local details')

    async def send(**kwargs):
        text = kwargs['text']
        if text.startswith('TEST'):
            if outcome == 'exception':
                raise RuntimeError('TEST_SECRET https://example.invalid/?token=TEST')
            if outcome == 'no-response':
                return None
            text = text[:-1]
        return SimpleNamespace(message=SimpleNamespace(body=SimpleNamespace(text=text)))

    bot.send_message.side_effect = send
    await click(pilot, MARKETING)
    assert 'полностью' in texts(bot)[-1]
    assert not any('pv:c:' in str(call.kwargs['attachments']) for call in bot.send_message.await_args_list)
    with closing(sqlite3.connect(repo.path)) as db:
        assert db.execute('SELECT COUNT(*) FROM consent_challenges').fetchone() == (0,)
    assert 'TEST_SECRET' not in caplog.text
    assert 'sensitive' not in caplog.text
    assert not PrivacyService(repo).history(ACTOR)


async def test_callbacks_reject_fabricated_fields_wrong_subject_and_group(pilot):
    repo, _, bot, _ = pilot
    doc = register_document(repo)
    await click(pilot, MARKETING)
    token = payloads(bot)['Предоставить согласие']
    await click(pilot, token + ':assert-owner')
    await click(pilot, 'pv:c:' + str(uuid4()))
    await click(pilot, token, kind='chat')
    await click(pilot, token, user_id=PILOT + 1)
    other = Actor.from_max(PILOT + 1)
    service = PrivacyService(repo)
    challenge = service.issue_challenge(other, doc.kind, Scope(), doc.reference, Action.GRANT)
    await click(pilot, 'pv:c:' + challenge.token)
    assert not service.history(other) and not service.history(ACTOR)
    await click(pilot, token)
    assert len(service.history(ACTOR)) == 1


async def test_stale_document_expiry_and_registry_loss(pilot, monkeypatch):
    repo, _, bot, _ = pilot
    register_document(repo)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr('privacy.service._now', lambda: now)
    await click(pilot, MARKETING)
    expiring = payloads(bot)['Предоставить согласие']
    now += timedelta(minutes=4)
    await click(pilot, expiring)
    assert 'недоступно' in texts(bot)[-1]
    await click(pilot, MARKETING)
    superseded = payloads(bot)['Предоставить согласие']
    register_document(repo, version='2')
    await click(pilot, superseded)
    assert 'Версия изменилась' in texts(bot)[-1]
    assert PrivacyService(repo).history(ACTOR) == ()
    repo.path.unlink()
    await click(pilot, 'pv:ads')
    assert 'Реестр согласий временно недоступен' in texts(bot)[-1]




async def test_parallel_and_multiple_screens_commit_at_most_once(pilot):
    repo, _, bot, _ = pilot
    register_document(repo)
    await click(pilot, MARKETING)
    first = payloads(bot)['Предоставить согласие']
    await click(pilot, MARKETING)
    second = payloads(bot)['Предоставить согласие']
    await asyncio.gather(click(pilot, first), click(pilot, first))
    await click(pilot, second)
    assert len(PrivacyService(repo).history(ACTOR)) == 1
    assert 'недоступно' in texts(bot)[-1]


async def test_retired_document_withdrawal_and_replay_after_edit_failure(pilot, caplog):
    repo, _, bot, _ = pilot
    document = register_document(repo)
    await click(pilot, MARKETING)
    approval = payloads(bot)['Предоставить согласие']
    bot.send_callback.side_effect = RuntimeError('TEST-secret broken SDK response ' + approval)
    await click(pilot, approval)
    assert 'Решение записано' in texts(bot)[-1]
    assert PrivacyService(repo).allows_marketing_messages(ACTOR)
    DocumentRegistry(repo).retire(document.reference.document_id)
    await click(pilot, WITHDRAW_ADS)
    withdrawal = payloads(bot)['Отозвать']
    await click(pilot, withdrawal)
    await click(pilot, approval)
    assert 'Текущее состояние' in texts(bot)[-1]
    assert 'Отозвано' in texts(bot)[-1]
    assert 'Предоставлено' not in texts(bot)[-1]
    assert [row.action for row in PrivacyService(repo).history(ACTOR)] == [Action.REVOKE, Action.GRANT]
    assert not PrivacyService(repo).allows_marketing_messages(ACTOR)
    assert approval not in caplog.text and 'TEST-secret' not in caplog.text


async def test_absent_documents_deny_and_registry_errors_are_sanitized(pilot, caplog):
    repo, _, bot, _ = pilot
    await click(pilot, MARKETING)
    assert 'Активный документ недоступен' in texts(bot)[-1]
    await click(pilot, 'pv:ads')
    assert 'Согласие не предоставлялось' in texts(bot)[-1]
    anchor = repo.path.with_name(repo.path.name + '.required')
    anchor.write_bytes(b'TEST-invalid')
    await click(pilot, 'pv:history')
    assert 'Реестр согласий временно недоступен' in texts(bot)[-1]
    assert 'TEST-invalid' not in caplog.text
    assert str(repo.path) not in caplog.text


async def test_sqlite_lock_and_storage_failure_never_create_success(pilot, monkeypatch):
    repo, _, bot, _ = pilot
    register_document(repo)
    await click(pilot, MARKETING)
    token = payloads(bot)['Предоставить согласие']

    def busy(_):
        raise sqlite3.OperationalError('TEST: database is locked')

    monkeypatch.setattr('privacy.repository._connect', busy)
    await click(pilot, token)
    assert 'Реестр согласий временно недоступен' in texts(bot)[-1]
    bot.send_callback.reset_mock()
    monkeypatch.undo()
    assert not PrivacyService(repo).history(ACTOR)
    await click(pilot, token)
    assert PrivacyService(repo).allows_marketing_messages(ACTOR)


async def test_pilot_restoration_holds_old_backup_until_history_reconciled(pilot):
    repo, _, bot, _ = pilot
    register_document(repo)
    await click(pilot, MARKETING)
    approval = payloads(bot)['Предоставить согласие']
    await click(pilot, approval)
    before_revoke = repo.path.with_name('old.sqlite3')
    snapshot(repo.path, before_revoke)
    await click(pilot, WITHDRAW_ADS)
    await click(pilot, payloads(bot)['Отозвать'])
    assert PrivacyService(repo).history(ACTOR)[0].action is Action.REVOKE
    current = repo.path.with_name('reconciled.sqlite3')
    snapshot(repo.path, current)

    # Simulate an otherwise valid backup with the original registry UUID.
    os.replace(before_revoke, repo.path)
    assert PrivacyService(PrivacyRepository(repo.path)).allows_marketing_messages(ACTOR)
    with pytest.raises(RegistryUnavailable, match='reconciliation'):
        PilotRepository(repo.path)
    await click(pilot, 'pv:ads')
    assert 'Реестр согласий временно недоступен' in texts(bot)[-1]
    await click(pilot, approval)
    assert 'Реестр согласий временно недоступен' in texts(bot)[-1]

    # An independently retained consistent copy includes the later decision.
    os.replace(current, repo.path)
    assert PrivacyService(PilotRepository(repo.path)).history(ACTOR)[0].action is Action.REVOKE
    await click(pilot, approval)
    assert 'Отозвано' in bot.send_callback.await_args.kwargs['message'].text
    assert not PrivacyService(repo).allows_marketing_messages(ACTOR)
    assert len(PrivacyService(repo).history(ACTOR)) == 2


@pytest.mark.parametrize('option,expected', [
    ('own', (Permission.PERSONAL_DATA, Permission.PHOTO)),
    ('adult', (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.THIRD_PARTY_PHOTO)),
    ('child', (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.CHILD_REPRESENTATIVE)),
    ('adults', (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.THIRD_PARTY_PHOTO)),
    ('mixed', (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.THIRD_PARTY_PHOTO,
               Permission.CHILD_REPRESENTATIVE)),
])
async def test_prototype_uses_contextual_documents_and_never_accepts_file(pilot, option, expected):
    repo, _, bot, adapter = pilot
    for permission in expected:
        register_document(repo, permission)
    await click(pilot, 'pv:photo')
    assert 'Чья фотография' in texts(bot)[-1]
    if option in ('adults', 'mixed'):
        await click(pilot, 'pv:photo:group')
        assert 'Взрослые и дети' in payloads(bot)
    await click(pilot, 'pv:photo:' + option)
    for permission in expected:
        choice = 'Подтверждаю' if permission in (
            Permission.THIRD_PARTY_PHOTO, Permission.CHILD_REPRESENTATIVE,
        ) else 'Предоставить согласие'
        await click(pilot, payloads(bot)[choice])
    records = tuple(reversed(PrivacyService(repo).history(ACTOR)))
    assert tuple(row.permission for row in records) == expected
    assert len({row.scope for row in records}) == 1
    assert not PrivacyService(repo).has_permission(ACTOR, Permission.PHOTO, Scope())
    assert 'Тест завершён' in texts(bot)[-1]
    event = max_event(bot, text='', attachment=True)
    assert not adapter.intercepts_attachment(event)
    bot.upload_media.assert_not_awaited()


async def test_photo_decline_and_changed_scope_cancel_pending_buttons(pilot):
    repo, _, bot, adapter = pilot
    register_document(repo, Permission.PERSONAL_DATA)
    await click(pilot, 'pv:photo')
    await click(pilot, 'pv:photo:own')
    old = payloads(bot)['Предоставить согласие']
    await click(pilot, 'pv:photo:child')
    decline = payloads(bot)['Отказаться']
    await click(pilot, old)
    assert not PrivacyService(repo).history(ACTOR)
    await click(pilot, decline)
    assert PrivacyService(repo).history(ACTOR)[0].action is Action.DECLINE
    assert not adapter.intercepts_attachment(max_event(bot, text='', attachment=True))
    assert 'Тест фото отменён' in texts(bot)[-1]


async def test_premature_attachment_is_consumed_before_legacy_router(pilot, monkeypatch):
    repo, _, bot, adapter = pilot
    dispatcher = Dispatcher(storage=MemoryContext, event_isolation=SimpleEventIsolation())
    legacy = Router()
    existing = AsyncMock()

    @legacy.message_created()
    async def actual_product_handler(event):
        await existing(event)

    dispatcher.include_routers(create_max_router(adapter), legacy)
    await dispatcher.handle(max_event(bot, 'pv:photo'))
    event = max_event(bot, text='', attachment=True)

    def deny_connect(*_args, **_kwargs):
        pytest.fail('Privacy adapter must not open a socket')

    monkeypatch.setattr(socket.socket, 'connect', deny_connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', deny_connect)
    await dispatcher.handle(event)
    assert 'не скачивался' in texts(bot)[-1]
    existing.assert_not_awaited()
    await dispatcher.handle(max_event(bot, 'pv:stop'))
    await dispatcher.handle(event)
    existing.assert_awaited_once_with(event)
    assert not PrivacyService(repo).history(ACTOR)
    await dispatcher.shutdown()


async def test_marketing_decline_leaves_other_consent_and_finance_alone(pilot, tmp_path):
    repo, _, bot, _ = pilot
    register_document(repo)
    photo = register_document(repo, Permission.PHOTO)
    service = PrivacyService(repo)
    service.confirm(ACTOR, Permission.PHOTO, Scope(), photo.reference, str(uuid4()))
    ledger = tmp_path / 'synthetic-finance.sqlite3'
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute('CREATE TABLE balance (credits INTEGER)')
        db.execute('INSERT INTO balance VALUES (5)')
    before = ledger.read_bytes()

    await click(pilot, 'pv:ads')
    assert 'Согласие не предоставлялось' in texts(bot)[-1]
    await click(pilot, MARKETING)
    await click(pilot, payloads(bot)['Отказаться'])
    await click(pilot, 'pv:delete')
    assert 'Заявка не отправлена' in texts(bot)[-1]
    await click(pilot, 'pv:ads')
    assert 'Отклонено' in texts(bot)[-1]
    assert 'заказах и платежах' in texts(bot)[-1]
    assert service.has_permission(ACTOR, Permission.PHOTO, Scope())
    assert ledger.read_bytes() == before
    assert not service.allows_marketing_messages(ACTOR)


def test_challenge_limits_and_explicit_pruning_keep_consent_history(pilot, monkeypatch):
    repo, _, _, _ = pilot
    doc = register_document(repo)
    service = PrivacyService(repo)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr('privacy.service._now', lambda: now)
    tokens = [service.issue_challenge(ACTOR, doc.kind, Scope(), doc.reference, Action.DECLINE,
                                      enforce_budget=True) for _ in range(12)]
    with pytest.raises(ChallengeLimit):
        service.issue_challenge(ACTOR, doc.kind, Scope(), doc.reference, Action.GRANT, enforce_budget=True)
    for token in tokens:
        service.consume_challenge_token(ACTOR, token.token, permits=lambda *_: True)
    for _ in range(8):
        service.issue_challenge(ACTOR, doc.kind, Scope(), doc.reference, Action.DECLINE, enforce_budget=True)
    with pytest.raises(ChallengeLimit):
        service.issue_challenge(ACTOR, doc.kind, Scope(), doc.reference, Action.DECLINE, enforce_budget=True)
    assert service.prune_challenges(retention_days=7) == 0
    now += timedelta(days=8)
    assert service.prune_challenges(retention_days=7) == 20
    assert len(service.history(ACTOR)) == 12
    with pytest.raises(ChallengeUnavailable):
        service.consume_challenge_token(ACTOR, tokens[0].token, permits=lambda *_: True)


async def test_history_is_paginated_and_never_exposes_other_subject(pilot):
    repo, _, bot, _ = pilot
    doc = register_document(repo)
    other = register_document(repo, Permission.TERMS, version='test-other-version')
    service = PrivacyService(repo)
    for _ in range(10):
        service.decline(ACTOR, doc.kind, Scope(), doc.reference, str(uuid4()))
    service.confirm(Actor.from_max(124), other.kind, Scope(), other.reference, str(uuid4()))
    await click(pilot, 'pv:history')
    assert 'Последние события' in texts(bot)[-1]
    assert 'test-other-version' not in texts(bot)[-1]
    await click(pilot, payloads(bot)['Более ранние события'])
    assert texts(bot)[-1].count('версия 1') == 2
    assert 'test-other-version' not in texts(bot)[-1]


async def test_expired_photo_draft_and_paid_product_state_pass_attachment_to_legacy(pilot, monkeypatch):
    repo, settings, bot, adapter = pilot
    clock = 100.0
    monkeypatch.setattr('privacy.max_adapter.monotonic', lambda: clock)
    await click(pilot, 'pv:photo')
    assert adapter.intercepts_attachment(max_event(bot, attachment=True, text=''))
    clock += 901
    assert not adapter.intercepts_attachment(max_event(bot, attachment=True, text=''))

    dispatcher = Dispatcher(storage=MemoryContext, event_isolation=SimpleEventIsolation())
    received = []
    legacy = Router()

    @legacy.message_callback()
    async def enter_paid(event, context):
        await context.update_data(paid_order='TEST-paid-order')
        received.append('paid')

    @legacy.message_created()
    async def actual_product(event, context):
        assert (await context.get_data())['paid_order'] == 'TEST-paid-order'
        received.append('attachment')

    assert register_max_privacy(dispatcher, settings=settings)
    dispatcher.include_routers(legacy)
    await dispatcher.handle(max_event(bot, 'pv:photo'))
    await dispatcher.handle(max_event(bot, 'pay:TEST-order'))
    await dispatcher.handle(max_event(bot, 'pv:photo'))
    assert 'отмените текущий сценарий' in texts(bot)[-1]
    await dispatcher.handle(max_event(bot, text='', attachment=True))
    assert received == ['paid', 'attachment']
    assert not PrivacyService(repo).history(ACTOR)
    await dispatcher.shutdown()


async def test_concurrent_document_presentations_are_serial(pilot):
    repo, _, bot, _ = pilot
    first = 'TEST-A' * 1300
    second = 'TEST-B' * 1300
    register_document(repo, body=first)
    register_document(repo, Permission.TERMS, body=second)
    sending, release = asyncio.Event(), asyncio.Event()

    async def send(**kwargs):
        if kwargs['text'].startswith('TEST-A') and not sending.is_set():
            sending.set()
            await release.wait()
        return SimpleNamespace(message=SimpleNamespace(body=SimpleNamespace(text=kwargs['text'])))

    bot.send_message.side_effect = send
    first_task = asyncio.create_task(click(pilot, MARKETING))
    await asyncio.wait_for(sending.wait(), timeout=5)
    second_task = asyncio.create_task(click(pilot, f'pv:doc:{DOCUMENTS.index(Permission.TERMS)}'))
    await asyncio.sleep(0)
    assert len(texts(bot)) == 2
    release.set()
    await asyncio.gather(first_task, second_task)
    chunks = texts(bot)
    assert ''.join(chunks[1:-1]).index(first) < ''.join(chunks[1:-1]).index(second)
    assert not PrivacyService(repo).history(ACTOR)


@pytest.mark.parametrize('operation', ['replace', 'revoke'])
async def test_change_during_document_delivery_blocks_action_buttons(pilot, operation):
    repo, _, bot, _ = pilot
    original = register_document(repo)
    service = PrivacyService(repo)
    service.confirm(ACTOR, original.kind, Scope(), original.reference, str(uuid4()))
    changed = False

    async def send(**kwargs):
        nonlocal changed
        if kwargs['text'].startswith('TEST') and not changed:
            changed = True
            if operation == 'replace':
                register_document(repo, version='2')
            else:
                service.revoke(ACTOR, original.kind, Scope(), original.reference, str(uuid4()))
        return SimpleNamespace(message=SimpleNamespace(body=SimpleNamespace(text=kwargs['text'])))

    bot.send_message.side_effect = send
    await click(pilot, MARKETING)
    assert changed
    assert not any('pv:c:' in str(call.kwargs['attachments']) for call in bot.send_message.await_args_list)
    assert not service.allows_marketing_messages(ACTOR)


async def test_withdrawal_has_a_reserved_budget(pilot):
    repo, _, bot, _ = pilot
    doc = register_document(repo)
    service = PrivacyService(repo)
    service.confirm(ACTOR, doc.kind, Scope(), doc.reference, str(uuid4()))
    for _ in range(12):
        service.issue_challenge(ACTOR, doc.kind, Scope(), doc.reference, Action.GRANT, enforce_budget=True)
    with pytest.raises(ChallengeLimit):
        service.issue_challenge(ACTOR, doc.kind, Scope(), doc.reference, Action.DECLINE, enforce_budget=True)
    await click(pilot, WITHDRAW_ADS)
    await click(pilot, payloads(bot)['Отозвать'])
    assert not service.allows_marketing_messages(ACTOR)


@pytest.mark.parametrize('alter', ['DELETE FROM consent_events WHERE id = 2',
                                  "UPDATE consent_events SET occurred_at = '2026-01-01T00:00:00.000000+00:00' WHERE id = 2"])
def test_checkpoint_detects_lost_or_replaced_middle_event(pilot, alter):
    repo, _, _, _ = pilot
    doc = register_document(repo)
    service = PrivacyService(repo)
    for mutate in (service.confirm, service.revoke, service.confirm):
        mutate(ACTOR, doc.kind, Scope(), doc.reference, str(uuid4()))
    with closing(sqlite3.connect(repo.path)) as db, db:
        trigger = 'consent_events_no_delete' if alter.startswith('DELETE') else 'consent_events_no_update'
        ddl, = db.execute('SELECT sql FROM sqlite_schema WHERE name=?', (trigger,)).fetchone()
        db.execute(f'DROP TRIGGER {trigger}')
        db.execute(alter)
        db.execute(ddl)
        assert db.execute('SELECT MAX(id) FROM consent_events').fetchone() == (3,)
    with pytest.raises(RegistryUnavailable, match='reconciliation'):
        service.history(ACTOR)


async def test_analytics_ui_is_separate_and_withdrawable(pilot):
    from privacy.models import Purpose

    repo, _, bot, _ = pilot
    register_document(repo, Permission.ANALYTICS)
    await click(pilot, 'pv:analytics')
    assert 'Браузерная аналитика — отдельный' in texts(bot)[-1]
    await click(pilot, payloads(bot)['Аналитика'])
    await click(pilot, payloads(bot)['Предоставить согласие'])
    service = PrivacyService(repo)
    assert service.allows_offline_conversions(ACTOR)
    assert not service.allows_marketing_messages(ACTOR)
    assert service.history(ACTOR)[0].scope.purpose is Purpose.OFFLINE_CONVERSIONS
    await click(pilot, 'pv:analytics:off')
    await click(pilot, payloads(bot)['Отозвать'])
    assert not service.allows_offline_conversions(ACTOR)
