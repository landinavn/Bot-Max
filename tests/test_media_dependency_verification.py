import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from maxapi.context import MemoryContext
import pytest

from max_media_attachment_probe import _confined_url, _fetch_attachment
from media_dependency_inventory import assemble, fsm_snapshot, install_fsm_snapshot, stop_fsm_snapshot
from media_legacy_executor import UnsafeBatch, execute
from media_legacy_plan import SHARE, SOURCES, build_plan, _read

URL = 'https://storage.yandexcloud.net/vision-board-bot-images/test/example.png?sig=synthetic'
NOW = 10000
KEY = 'test/example.png'
REVIEW = {'evidence': set(), 'service': set()}
ENTRY = {'Key': KEY, 'Size': 12, 'ETag': '"synthetic"', 'LastModified': datetime(2026, 12, 3, tzinfo=timezone.utc)}


def test_coverage_never_inferred_from_sqlite_or_absent_fsm():
    edges = {KEY: {('active', 'multstudio'), ('active', None)}, 'share-only': {SHARE}}
    report = assemble(edges, {'evidence': {'protected'}, 'service': set()}, {}, [],
                      expected_workers=1, now=NOW, manual=['handoff'])
    assert all(not row['complete'] for row in report.values())
    assert report['provider_jobs']['keys'] == report['studio_projects']['keys'] == report['redelivery']['keys'] == [KEY]
    assert report['manual_orders']['keys'] == ['handoff', KEY]
    assert report['incident']['keys'] == ['protected']


@pytest.mark.parametrize('age, duplicates, expected', [(0, False, True), (300, False, False), (0, True, False)])
def test_fsm_coverage_requires_fresh_unique_worker_snapshots(age, duplicates, expected):
    first = {'observed_at': NOW - age, 'keys': [KEY], 'complete': True, 'process': 51}
    second = {**first, 'process': 51 if duplicates else 52}
    report = assemble({}, REVIEW, {}, [first, second], expected_workers=2, now=NOW)
    assert report['fsm']['keys'] == [KEY]
    assert report['fsm']['complete'] == expected


async def test_live_fsm_socket_outputs_only_counts_and_retains_keys_locally(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    target = tmp_path / 'fsm.json'
    monkeypatch.setenv('BOTMAX_FSM_MEDIA_SNAPSHOT', str(target))
    context = MemoryContext(1, 23)
    await context.update_data(mode='mode_vision', secret='private-message', values=[URL, 'https://off.example/file'])
    snapshot, summary = fsm_snapshot([context, object()], now=NOW)
    assert not snapshot['complete'] and snapshot['keys'] == [KEY] and summary['contexts'] == 1
    service = await install_fsm_snapshot(SimpleNamespace(contexts={23: context}))
    assert service
    try:
        reader, writer = await asyncio.open_unix_connection(str(service[1]))
        writer.write(b'snapshot\n')
        await writer.drain()
        assert json.loads(await reader.readline()) == {'contexts': 1, 'by_product': {'vision_board': 1},
                                                         'references': 1, 'complete': True}
        writer.close()
        await writer.wait_closed()
        assert target.stat().st_mode & 0o777 == 0o600
        assert _read(target)['keys'] == [KEY]
        assert 'private-message' not in target.read_text() and 'sig=' not in target.read_text()
    finally:
        await stop_fsm_snapshot(service)
    assert not service[1].exists()


def plan(*, now=NOW, stamp=NOW, holds=REVIEW, dependencies=(), entry=ENTRY):
    sdk = Mock()
    sdk.get_paginator.return_value.paginate.return_value = [{'Contents': [entry]}]
    coverage = {name: {'observed_at': stamp, 'complete': True, 'keys': []} for name in SOURCES}
    coverage['incident']['keys'] = list(dependencies)
    return build_plan(sdk, {KEY: {SHARE}}, holds, coverage, now)


def test_executor_dry_run_checks_identity_and_gate_never_calls_delete():
    before = plan()
    head = Mock(return_value={**ENTRY, 'ContentLength': ENTRY['Size']})
    deletion = Mock()
    approval = {'binding': before['binding'], 'keys': [KEY]}
    assert execute(before, approval, plan, head, atomic_remove=deletion) == {
        'status': 'dry_run', 'reviewed': 1, 'removed': 0,
    }
    head.assert_called_once_with(KEY)
    with pytest.raises(UnsafeBatch):
        execute(before, approval, plan, head, atomic_remove=deletion, apply=True)
    deletion.assert_not_called()


@pytest.mark.parametrize('changes', [
    {'now': NOW + 300}, {'now': NOW + 86400, 'stamp': NOW + 86400},
    {'holds': {'evidence': {KEY}, 'service': set()}}, {'dependencies': [KEY]},
    {'entry': {**ENTRY, 'ETag': 'different'}},
])
def test_executor_refuses_stale_plan_hold_dependency_and_replaced_generation(changes):
    before = plan()
    head = Mock()
    with pytest.raises(UnsafeBatch):
        execute(before, {'binding': before['binding'], 'keys': [KEY]}, lambda: plan(**changes), head)
    head.assert_not_called()


def test_executor_synthetic_adapter_receives_each_attempt_once_on_lost_response():
    before = plan()
    approval = {'binding': before['binding'], 'keys': [KEY]}
    active = False
    entries = set()

    @contextmanager
    def fence():
        nonlocal active
        active = True
        try:
            yield
        finally:
            active = False

    def record(key, identity, phase):
        assert active and phase == 'attempt'
        if key in entries:
            return False
        entries.add(key)
        return True

    def remove(key, identity):
        assert active and key in entries
        raise TimeoutError

    deletion = Mock(side_effect=remove)
    head = Mock(return_value={**ENTRY, 'ContentLength': ENTRY['Size']})
    with pytest.raises(TimeoutError):
        execute(before, approval, plan, head, journal=record, atomic_remove=deletion, fence=fence, apply=True)
    with pytest.raises(UnsafeBatch):
        execute(before, approval, plan, head, journal=record, atomic_remove=deletion, fence=fence, apply=True)
    deletion.assert_called_once()


@pytest.mark.parametrize('kind, mime, content', [
    ('image', 'image/png', b'\x89PNG\r\n\x1a\n'), ('audio', 'audio/mpeg', b'ID3'),
    ('video', 'video/mp4', b'\x00\x00\x00\x20ftyp'),
])
async def test_probe_verifies_each_media_type_without_redirect(kind, mime, content):
    url = 'https://fixture.example/media'
    attachment = SimpleNamespace(type=kind, payload=SimpleNamespace(url=url, token='synthetic'))
    bot = SimpleNamespace()

    async def get_video(token):
        assert token == 'synthetic'
        return SimpleNamespace(urls=SimpleNamespace(mp4_360=url))

    bot.get_video = get_video
    payload = content.ljust(24, b'\0')
    http = httpx.MockTransport(lambda req: httpx.Response(200, content=payload, headers={'content-type': mime}))
    async with httpx.AsyncClient(transport=http, follow_redirects=False) as client:
        assert await _fetch_attachment(bot, client, attachment, {'fixture.example'})
    redirect = httpx.MockTransport(lambda req: httpx.Response(302, headers={'location': 'https://unlisted.example/'}))
    async with httpx.AsyncClient(transport=redirect, follow_redirects=False) as client:
        assert not await _fetch_attachment(bot, client, attachment, {'fixture.example'})
    with pytest.raises(ValueError):
        _confined_url(url, {'unlisted.example'})


async def test_manual_handoff_and_retention_assets_are_positive_dependencies(tmp_path, monkeypatch):
    from media_dependency_inventory import ledger_dependencies, observe_manual_handoff
    from media_retention import Ledger

    tmp_path.chmod(0o700)
    path = tmp_path / 'ledger.sqlite'
    ledger = Ledger(path, initialize=True)
    ledger.begin('case', 'custom_order', 7, NOW)
    asset = ledger.attach('case', 'review_only', 'held/result.png', 'revision-1')
    ledger.protect(asset, 'incident')
    monkeypatch.setenv('BOTMAX_MEDIA_RETENTION_LEDGER', str(path))
    await observe_manual_handoff('case', [{'url': URL, 'message': 'never store this'}, {'url': 'https://off.example/'}])
    assert ledger_dependencies(path) == ({KEY}, {'held/result.png'})
    assert b'never store this' not in path.read_bytes() and b'sig=synthetic' not in path.read_bytes()


async def test_probe_matches_three_forwards_in_the_same_test_dialog(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from max_media_attachment_probe import TYPES, verify
    from media_legacy_plan import _write

    tmp_path.chmod(0o700)
    session = tmp_path / 'run.json'
    ids = {kind: 'test-' + kind for kind in TYPES}
    _write(session, {'complete': True, 'bot_id': 11, 'user_id': 33, 'original': ids})
    recipient = SimpleNamespace(chat_type='dialog', chat_id=7, user_id=33)
    originals, forwards = {}, []
    for kind, mid in ids.items():
        payload = SimpleNamespace(url='https://fixture.example/media')
        body = SimpleNamespace(mid=mid, attachments=[SimpleNamespace(type=kind, payload=payload)])
        originals[mid] = SimpleNamespace(recipient=recipient, sender=SimpleNamespace(user_id=11), body=body)
        link = SimpleNamespace(type='forward', message=body)
        forwards.append(SimpleNamespace(recipient=recipient, sender=SimpleNamespace(user_id=33), link=link,
                                        body=SimpleNamespace(mid='fwd-' + mid, attachments=[])))


    class Bot:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def get_me(self):
            return SimpleNamespace(user_id=11)

        async def get_message(self, mid):
            return originals[mid]

        async def get_messages(self, *, chat_id, count):
            assert chat_id == 7 and count == 50
            return SimpleNamespace(messages=forwards)

    monkeypatch.setenv('BOTMAX_TEST_MAX_TOKEN', 'synthetic-only-another-bot')
    monkeypatch.setattr('max_media_attachment_probe.create_max_bot', lambda token: Bot())
    fetch = AsyncMock(return_value=True)
    monkeypatch.setattr('max_media_attachment_probe._fetch_attachment', fetch)
    args = SimpleNamespace(session=session, bot_id=11, cdn_host=['fixture.example'], forward=[], discover_hosts=False)
    assert await verify(args) == {kind: {'after_source_removal': True, 'after_forward': True} for kind in TYPES}
    assert fetch.await_count == 6
    forwards[0].sender.user_id = 99
    with pytest.raises(ValueError):
        await verify(args)
