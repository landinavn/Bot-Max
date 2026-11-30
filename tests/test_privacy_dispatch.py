import asyncio
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from privacy import PrivacyService
from privacy.activation_fence import FenceStatus, read_fence
from privacy.dispatch import DispatchJournal, Operation, State
from privacy.errors import PrivacyAccessDenied, RegistryUnavailable
from privacy.gate_settings import GateMode, GatePolicy
from privacy.marketing_gate import MarketingStatus, MessageKind, allows_max_message, send_marketing
from privacy.models import Action, Actor, Permission, Scope
from privacy.pilot_repository import PilotRepository
from privacy.repository import PrivacyRepository, WorkingPrivacyRepository
from test_privacy_gates import MAX, USER, apply, on_owner, owned_working, publish_document, working
from test_privacy_max import snapshot


def market_operation():
    return Operation.create('marketing', 'TEST:campaign:1', MAX.subject.identifier, 'TEST-campaign', 1)


async def test_durable_fence_survives_full_config_reset_and_incomplete_marker(owned_working, monkeypatch):
    working = owned_working
    from privacy import activation_fence

    doc = publish_document(working, Permission.MARKETING)
    apply(PrivacyService(working), MAX, doc)
    assert await allows_max_message(USER, MessageKind.MARKETING)
    for name in ('PRIVACY_ENABLED', 'PRIVACY_ENFORCEMENT', 'PRIVACY_PILOT_USER_ID',
                 'PRIVACY_WORKING_REGISTRY', 'PRIVACY_GATE_CHANNELS', 'PRIVACY_GATE_MODE',
                 'PRIVACY_MARKETING_ENFORCEMENT', 'PRIVACY_ANALYTICS_ENFORCEMENT'):
        monkeypatch.delenv(name)
    assert GatePolicy.from_env('MARKETING').mode is GateMode.HOLD
    assert not await allows_max_message(USER, MessageKind.MARKETING)
    assert await allows_max_message(USER, MessageKind.TRANSACTIONAL)
    marker = activation_fence.FENCE_ROOT / 'marketing' / 'activation.required'
    marker.unlink()
    assert read_fence('marketing')[0] is FenceStatus.HOLD
    assert not await allows_max_message(USER, MessageKind.MARKETING)


def test_identity_mismatch_is_closed(working, tmp_path, monkeypatch):
    replacement_dir = tmp_path / 'replacement'
    replacement_dir.mkdir(mode=0o700)
    another = WorkingPrivacyRepository.initialize(replacement_dir / 'privacy.sqlite3')
    monkeypatch.setenv('PRIVACY_WORKING_REGISTRY', str(another.path))
    policy = GatePolicy.from_env('MARKETING')
    assert policy.repository_for(MAX) is None


async def test_ad_revocation_between_list_and_send_and_unknown_timeout_does_not_resend(owned_working):
    working = owned_working
    doc = publish_document(working, Permission.MARKETING)
    service = PrivacyService(working)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError('TEST network uncertainty')))
    recipients = [USER]
    apply(service, MAX, doc)
    apply(service, MAX, doc, method='revoke')
    result = await send_marketing(bot, user_id=recipients[0], campaign='TEST-campaign', part=1, text='TEST')
    assert result.status is MarketingStatus.BLOCKED
    bot.send_message.assert_not_awaited()

    apply(service, MAX, doc)
    result = await send_marketing(bot, user_id=USER, campaign='TEST-campaign', part=1, text='TEST')
    assert result.status is MarketingStatus.UNKNOWN
    def state():
        with working._transaction() as db:
            return db.execute('SELECT state FROM dispatch_events ORDER BY id DESC LIMIT 1').fetchone()

    assert on_owner(working, state) == ('uncertain',)
    result = await send_marketing(bot, user_id=USER, campaign='TEST-campaign', part=1, text='TEST')
    assert result.status is MarketingStatus.UNKNOWN
    bot.send_message.assert_awaited_once()


def test_claim_binds_identity_and_rechecks_revocation_before_marker(working):
    doc = publish_document(working, Permission.MARKETING)
    service = PrivacyService(working)
    journal = DispatchJournal(working)
    op = market_operation()

    def consent(db):
        return service.allows_in_transaction(db, MAX, Permission.MARKETING, Scope())

    apply(service, MAX, doc)
    claim = journal.claim(op, consent)
    assert claim
    apply(service, MAX, doc, method='revoke')
    assert not journal.begin(claim, consent)
    assert journal.state(op) is State.BLOCKED
    with pytest.raises(PrivacyAccessDenied):
        journal.claim(Operation.create('marketing', 'TEST:campaign:1', 'different-owner'), consent)
    apply(service, MAX, doc)
    replacement = journal.claim(op, consent)
    assert replacement.token != claim.token
    assert not journal.begin(claim, consent)
    assert journal.begin(replacement, consent)
    apply(service, MAX, doc, method='revoke')
    assert journal.state(op) is State.STARTED
    assert journal.claim(op, consent) is None
    assert journal.reconcile(op, verified_receipt='TEST known delivery', outcome=State.SENT)


def test_lease_reclaims_only_before_dispatch_and_provider_recovery_stays_authoritative(working):
    now = 100.0
    journal = DispatchJournal(working, clock=lambda: now)
    op = Operation.create('provider', 'TEST operation', MAX.subject.identifier, 'TEST material')
    permitted = lambda db: True
    old = journal.claim(op, permitted, lease_seconds=1)
    now += 2
    new = journal.claim(op, permitted)
    assert not journal.begin(old, permitted)
    assert journal.begin(new, permitted)
    now += 301
    assert journal.claim(op, permitted) is None
    assert not journal.cancel(op)
    assert journal.finish(new, State.UNCERTAIN)
    assert journal.claim(op, permitted) is None
    assert journal.reconcile(op, verified_receipt='TEST verified cached result', outcome=State.COMPLETED)
    assert journal.state(op) is State.COMPLETED
    assert journal.claim(op, permitted) is None


def test_old_working_snapshot_and_lost_intermediate_event_fail_closed(working):
    doc = publish_document(working, Permission.MARKETING)
    service = PrivacyService(working)
    apply(service, MAX, doc)
    old = working.path.with_name('old.sqlite3')
    snapshot(working.path, old)
    apply(service, MAX, doc, method='revoke')
    apply(service, MAX, doc)
    new = working.path.with_name('new.sqlite3')
    snapshot(working.path, new)
    os.replace(old, working.path)
    with pytest.raises(RegistryUnavailable, match='reconciliation'):
        WorkingPrivacyRepository(working.path)
    os.replace(new, working.path)
    with closing(sqlite3.connect(working.path)) as db, db:
        trigger, = db.execute("SELECT sql FROM sqlite_schema WHERE name='consent_events_no_delete'").fetchone()
        db.execute('DROP TRIGGER consent_events_no_delete')
        db.execute('DELETE FROM consent_events WHERE id=2')
        db.execute(trigger)
    with pytest.raises(RegistryUnavailable, match='reconciliation'):
        service.allows_marketing_messages(MAX)


@pytest.mark.parametrize('damage', ['missing', 'partial'])
def test_working_checkpoint_loss_or_partial_write_never_grants(working, damage):
    checkpoint = working.path.with_name(working.path.name + '.journals-checkpoint')
    if damage == 'missing':
        checkpoint.unlink()
    else:
        checkpoint.write_bytes(b'TEST partial')
    with pytest.raises(RegistryUnavailable):
        WorkingPrivacyRepository(working.path)


def test_crash_after_checkpoint_before_sqlite_commit_and_committed_case(working):
    doc = publish_document(working, Permission.MARKETING)
    service = PrivacyService(working)
    apply(service, MAX, doc)
    code = '''
import os, sys
from pathlib import Path
from uuid import uuid4
from privacy import PrivacyService
from privacy.models import Actor, Permission, Scope
from privacy.repository import WorkingPrivacyRepository
import privacy.journal_checkpoint as check
service = PrivacyService(WorkingPrivacyRepository(Path(sys.argv[1])))
doc = service.current_document(Permission.MARKETING)
if sys.argv[2] == "crash":
    original = check._replace_checkpoint
    def replace_then_crash(path, data):
        original(path, data)
        os._exit(79)
    check._replace_checkpoint = replace_then_crash
service.revoke(Actor.from_max(int(sys.argv[3])), doc.kind, Scope(), doc.reference, str(uuid4()))
'''
    args = [sys.executable, '-c', code, str(working.path)]
    first = subprocess.run([*args, 'commit', str(USER)], capture_output=True, timeout=20)
    assert first.returncode == 0, first.stderr
    assert not service.allows_marketing_messages(MAX)
    apply(service, MAX, doc)
    result = subprocess.run([*args, 'crash', str(USER)], capture_output=True, timeout=20)
    assert result.returncode == 79, result.stderr
    with pytest.raises(RegistryUnavailable):
        service.allows_marketing_messages(MAX)


def test_working_journal_serializes_independent_processes(working):
    code = '''
import sys
from pathlib import Path
from privacy.dispatch import DispatchJournal, Operation
from privacy.repository import WorkingPrivacyRepository
repo = WorkingPrivacyRepository(Path(sys.argv[1]))
log = DispatchJournal(repo)
key = Operation.create('provider', 'TEST shared key', 'TEST scope')
claim = log.claim(key, lambda db: True)
print(int(bool(claim and log.begin(claim, lambda db: True))))
'''
    children = [subprocess.Popen([sys.executable, '-c', code, str(working.path)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(3)]
    outputs = [child.communicate(timeout=25) for child in children]
    assert [child.returncode for child in children] == [0, 0, 0], outputs
    assert sorted(item[0].strip() for item in outputs) == [b'0', b'0', b'1']


def test_pilot_can_withdraw_after_10000_events(tmp_path):
    path = tmp_path / 'privacy.sqlite3'
    PrivacyRepository.initialize(path)
    repo = PilotRepository.prepare_empty(path)
    doc = publish_document(repo, Permission.MARKETING)
    service = PrivacyService(repo)
    apply(service, MAX, doc)
    with repo._transaction(write=True) as db:
        row = db.execute('SELECT * FROM consent_events').fetchone()
        placeholders = ','.join('?' for _ in row[1:])
        db.executemany('INSERT INTO consent_events VALUES (NULL,' + placeholders + ')',
                       ((*row[1:-1], str(uuid4())) for _ in range(9999)))
    apply(service, MAX, doc, method='revoke')
    assert not service.allows_marketing_messages(MAX)


async def test_marketing_confirmed_part_reconciles_after_revocation_but_changed_content_does_not(owned_working, monkeypatch):
    working = owned_working
    from maxapi.types import AttachmentUpload
    from maxapi.types.attachments.upload import AttachmentPayload

    doc = publish_document(working, Permission.MARKETING)
    service = PrivacyService(working)
    apply(service, MAX, doc)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=object()))
    stable = ('a' * 64,)

    async def send(token='TEST-token', *, recipient=USER, **options):
        attachment = AttachmentUpload(type='video', payload=AttachmentPayload(token=token))
        values = {'version': 1, 'media_sources': stable, 'text': 'TEST', 'attachments': [attachment]}
        return await send_marketing(bot, user_id=recipient, campaign='TEST-campaign', **(values | options))

    assert (await send()).status is MarketingStatus.SENT
    apply(service, MAX, doc, method='revoke')
    assert (await send('TEST-reuploaded', allow_send=False)).status is MarketingStatus.ALREADY_SENT
    assert (await send(text='TEST changed')).status is MarketingStatus.BINDING_MISMATCH
    assert (await send(version=2)).status is MarketingStatus.BINDING_MISMATCH
    assert (await send(media_sources=('b' * 64,))).status is MarketingStatus.BINDING_MISMATCH
    monkeypatch.setenv('PRIVACY_PILOT_USER_ID', str(USER + 1))
    apply(service, Actor.from_max(USER + 1), doc)
    assert (await send(recipient=USER + 1, text='TEST changed')).status is MarketingStatus.BINDING_MISMATCH
    bot.send_message.assert_awaited_once()


async def test_max_marketing_post_has_no_sdk_retry_on_server_error(owned_working, monkeypatch):
    working = owned_working
    from contextlib import asynccontextmanager

    from maxapi import Bot

    publish = publish_document(working, Permission.MARKETING)
    apply(PrivacyService(working), MAX, publish)
    bot = Bot(token='TEST-mocked')
    calls = []

    @asynccontextmanager
    async def post(*args, **kwargs):
        calls.append(kwargs)
        yield SimpleNamespace(status=503)

    monkeypatch.setattr(bot, 'ensure_session', AsyncMock(return_value=SimpleNamespace(post=post)))
    for _ in range(2):
        outcome = await send_marketing(bot, user_id=USER, campaign='TEST-once', text='TEST-content')
        assert outcome.status is MarketingStatus.UNKNOWN
    assert len(calls) == 1 and calls[0]['allow_redirects'] is False


async def test_backup_inventory_keeps_channels_held_after_activation_root_loss(working, monkeypatch):
    from shutil import copyfile, rmtree

    from privacy import activation_fence

    # The off-host inventory supplies the fact local evaluation cannot infer.
    root = activation_fence.FENCE_ROOT
    inventory = {channel: read_fence(channel)[1] for channel in ('marketing', 'analytics')}
    assert all(inventory.values())
    rmtree(root)
    assert read_fence('marketing')[0] is FenceStatus.NEVER
    monkeypatch.setenv('PRIVACY_GATE_MODE', 'hold')
    assert GatePolicy.from_env('MARKETING').mode is GateMode.HOLD
    assert GatePolicy.from_env('ANALYTICS').mode is GateMode.HOLD

    root.mkdir(mode=0o700)
    for channel in inventory:
        (root / channel).mkdir(mode=0o700)
    monkeypatch.delenv('PRIVACY_GATE_MODE')
    assert not await allows_max_message(USER, MessageKind.MARKETING)
    assert GatePolicy.from_env('ANALYTICS').mode is GateMode.HOLD

    # An independently retained checkpoint still detects a locally consistent rollback.
    checkpoint = working.path.with_name(working.path.name + '.journals-checkpoint')
    doc = publish_document(working, Permission.MARKETING)
    service = PrivacyService(working)
    apply(service, MAX, doc)
    old_db, old_checkpoint = working.path.read_bytes(), checkpoint.read_bytes()
    apply(service, MAX, doc, method='revoke')
    independent = root.parent / 'independent-checkpoint-fixture'
    independent.write_bytes(checkpoint.read_bytes())
    working.path.write_bytes(old_db)
    checkpoint.write_bytes(old_checkpoint)
    assert checkpoint.read_bytes() != independent.read_bytes()
    copyfile(independent, checkpoint)
    with pytest.raises(RegistryUnavailable):
        WorkingPrivacyRepository(working.path)


async def test_mother_campaign_repairs_legacy_progress_after_max_success(owned_working, credit_db, tmp_path, monkeypatch):
    working = owned_working
    import database
    import handlers
    import mother_broadcast as campaign
    from maxapi.types import AttachmentUpload
    from maxapi.types.attachments.upload import AttachmentPayload

    doc = publish_document(working, Permission.MARKETING)
    apply(PrivacyService(working), MAX, doc)
    await database.add_credits(USER, 1)
    example = tmp_path / 'TEST-example.mp4'
    example.write_bytes(b'TEST campaign bytes')
    monkeypatch.setattr(campaign, 'EXAMPLE', example)
    uploads = iter(('TEST-token-1', 'TEST-token-2'))

    async def example_attachment(bot):
        return AttachmentUpload(type='video', payload=AttachmentPayload(token=next(uploads)))

    monkeypatch.setattr(campaign, 'example_attachment', example_attachment)
    reply = AsyncMock()
    monkeypatch.setattr(handlers, '_reply', reply)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=object()))
    event = SimpleNamespace(bot=bot)
    progress = campaign.progress
    monkeypatch.setattr(campaign, 'progress', AsyncMock(side_effect=RuntimeError('TEST interruption')))
    await campaign.send(event, asyncio.Lock())
    bot.send_message.assert_awaited_once()
    monkeypatch.setattr(campaign, 'progress', progress)

    await campaign.send(event, asyncio.Lock())
    assert bot.send_message.await_count == 2
    assert bot.send_message.await_args.kwargs['text'] == campaign.TEXT
    assert (await database.get_all_counters())['mother_broadcast_delivered'] == 1
