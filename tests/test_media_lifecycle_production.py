from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock

from botocore.exceptions import ClientError
import pytest

from media_lifecycle_graph import dependencies
from media_lifecycle_jobs import sweep, clean_metadata
from media_lifecycle_runtime import APPLY, STATE, GRACE, ManagedLedger, _lock, digest, operation_hash
from media_legacy_executor import historical_journal
from media_retention import PRODUCTS, RetentionError, observe_delivery
from media_retention_storage import exact_local_remover, exact_s3_remover
from media_safe_backup import backup, prepare_restore

URL = 'https://storage.yandexcloud.net/vision-board-bot-images/test/source.png'
REFERENCE = 'legacy:test/source.png'
BUCKET = 'vision-board-bot-images'
TIMESTAMP = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
IDENTITY = {'etag': '"v1"', 'size': 15, 'modified': TIMESTAMP.isoformat(), 'version': None}
OWNER = 72


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    path = tmp_path / 'ledger.sqlite'
    ledger = ManagedLedger(path, initialize=True)
    ledger.initialize_managed()
    ledger.publish_checkpoint(initialize=True)
    monkeypatch.setenv(STATE, str(path))
    return ledger


def receipt(slot, *, owner=OWNER, kind='image'):
    attachment = SimpleNamespace(type=kind, payload=SimpleNamespace(token=f'fixture-token-{slot}'))
    reply = SimpleNamespace(message=SimpleNamespace(
        recipient=SimpleNamespace(user_id=owner, chat_type='dialog'),
        body=SimpleNamespace(mid=f'synthetic-msg-{slot}', attachments=[attachment]),
    ))
    return reply, attachment


@pytest.mark.parametrize('product', sorted(PRODUCTS))
def test_exact_asset_lifecycle_for_ten_products(ledger, monkeypatch, product):
    ref = digest(REFERENCE)
    ledger.register(REFERENCE, 's3:'+BUCKET, 'test/source.png', IDENTITY, OWNER, 1)
    ledger.observe_managed(product, 'op', OWNER, 0, 2, 'one', [('input', REFERENCE)], 10)
    remover = Mock(return_value=True)
    backends = {'s3:'+BUCKET: remover}
    assert sweep(ledger, {}, set(), PRODUCTS, backends, GRACE+20)['incomplete_delivery'] == 1
    ledger.observe_managed(product, 'op', OWNER, 1, 2, 'two', [], 11)
    if product == 'multstudio':
        assert sweep(ledger, {}, set(), PRODUCTS, backends, GRACE+20)['dependent'] == 1
        with ledger._write() as db:
            db.execute('INSERT INTO manual_cases VALUES(?,?,?,?)', (product, operation_hash(product, 'op', OWNER), 'test', 11))
    assert sweep(ledger, {}, {ref}, PRODUCTS, backends, GRACE+20)['held'] == 1
    assert sweep(ledger, {ref: {None}}, set(), PRODUCTS, backends, GRACE+20)['dependent'] == 1
    assert sweep(ledger, {}, set(), PRODUCTS, backends, GRACE+20)['eligible'] == 1
    remover.assert_not_called()
    with pytest.raises(RetentionError):
        sweep(ledger, {}, set(), PRODUCTS, backends, GRACE+20, apply=True)
    monkeypatch.setenv(APPLY, 'true')
    with _lock(exclusive=True):
        assert sweep(ledger, {}, set(), PRODUCTS, backends, GRACE+20, apply=True)['deleted'] == 1
    remover.assert_called_once_with('test/source.png', IDENTITY)
    with pytest.raises(RetentionError):
        ledger.require_readable(REFERENCE)


@pytest.mark.asyncio
async def test_real_receipt_hook_binds_two_phases_and_ignores_foreign_message(ledger):
    ledger.register(REFERENCE, 's3:'+BUCKET, 'test/source.png', IDENTITY, OWNER, 1)
    await observe_delivery('postcards', 'op', OWNER, *receipt(0, owner=85), inputs=(URL,), slots=2)
    assert sweep(ledger, {}, set(), PRODUCTS, {}, GRACE+20)['no_delivery'] == 1
    await observe_delivery('postcards', 'op', OWNER, *receipt(0), inputs=(URL,), slots=2)
    await observe_delivery('postcards', 'op', OWNER, *receipt(1), slot=1, slots=2, outputs=(URL,))
    with ledger._connection() as db:
        group, = ledger.delivery_groups(db, digest(REFERENCE))
        assert group['received'] == group['expected'] == 2


def test_retry_is_fenced_and_held_after_lost_reply(ledger, monkeypatch):
    monkeypatch.setenv(APPLY, 'true')
    ledger.register(REFERENCE, 's3:'+BUCKET, 'test/source.png', IDENTITY, OWNER, 1)
    ledger.observe_managed('postcards', 'op', OWNER, 0, 1, 'done', [('output', REFERENCE)], 2)
    remove = Mock(side_effect=[TimeoutError(), True])
    stores = {'s3:'+BUCKET: remove}
    with _lock(exclusive=True):
        assert sweep(ledger, {}, set(), PRODUCTS, stores, GRACE+3, apply=True)['retry'] == 1
        assert sweep(ledger, {}, set(), PRODUCTS, stores, GRACE+4, apply=True)['deferred'] == 1
        assert sweep(ledger, {}, {digest(REFERENCE)}, PRODUCTS, stores, GRACE+100, apply=True)['held'] == 1
        assert sweep(ledger, {}, set(), PRODUCTS, stores, GRACE+100, apply=True)['deleted'] == 1
    assert remove.call_count == 2
    with ledger._connection() as db:
        assert [row[0] for row in db.execute('SELECT action FROM managed_events ORDER BY seq')] == [
            'attempted', 'retry', 'attempted', 'deleted']


def test_old_archive_approval_is_at_most_once_and_can_be_held(ledger):
    ref = digest(REFERENCE)
    with ledger._write() as db:
        db.execute('INSERT INTO managed_holds VALUES(?,?)', (ref, 'incident'))
    assert not historical_journal(ledger, 'test/source.png', IDENTITY, 'attempt')
    with ledger._write() as db:
        db.execute('DELETE FROM managed_holds')
    assert historical_journal(ledger, 'test/source.png', IDENTITY, 'attempt')
    assert not historical_journal(ledger, 'test/source.png', IDENTITY, 'attempt')
    assert historical_journal(ledger, 'test/source.png', IDENTITY, 'confirmed')
    with pytest.raises(RetentionError):
        ledger.require_readable(REFERENCE)


def unavailable():
    return ClientError({'Error': {'Code': 'NoSuchKey'}, 'ResponseMetadata': {'HTTPStatusCode': 404}}, 'HeadObject')


def test_conditional_s3_never_removes_replacement_and_confirms_absence():
    sdk = Mock()
    head = {'ETag': IDENTITY['etag'], 'LastModified': TIMESTAMP, 'ContentLength': IDENTITY['size']}
    sdk.head_object.return_value = {**head, 'ETag': '"changed"'}
    assert not exact_s3_remover(sdk, BUCKET, conditional_verified=True)('test/source.png', IDENTITY)
    sdk.delete_object.assert_not_called()
    assert not exact_s3_remover(sdk, BUCKET)('test/source.png', IDENTITY)
    sdk.delete_object.assert_not_called()
    sdk.head_object.side_effect = [head, unavailable()]
    assert exact_s3_remover(sdk, BUCKET, conditional_verified=True)('test/source.png', IDENTITY)
    sdk.delete_object.assert_called_once_with(Bucket=BUCKET, Key='test/source.png', IfMatch='"v1"')


def test_local_remover_rejects_replaced_inode_and_symlink(tmp_path):
    from media_lifecycle_runtime import local_identity

    tmp_path.chmod(0o700)
    file = tmp_path / 'fixture.png'
    file.write_bytes(b'old')
    expected = local_identity(file.stat(), digest('old'))
    file.write_bytes(b'new')
    remove = exact_local_remover(tmp_path)
    assert not remove(file.name, expected)
    link = tmp_path / 'link.png'
    link.symlink_to(file)
    with pytest.raises(OSError):
        remove(link.name, expected)
    assert not remove('../fixture.png', expected)
    assert remove(file.name, local_identity(file.stat(), digest('new')))
    assert not file.exists()


def business_db(path, *, delivered):
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE postcard_requests(request_id TEXT PRIMARY KEY,user_id INTEGER,status TEXT,data TEXT,result_url TEXT)')
        db.execute('CREATE TABLE payment_orders(order_id TEXT PRIMARY KEY,amount INTEGER,status TEXT)')
        db.execute('INSERT INTO payment_orders VALUES(?,?,?)', ('paid', 14900, 'paid'))
        db.execute('INSERT INTO postcard_requests VALUES(?,?,?,?,?)', ('card', OWNER, 'delivered' if delivered else 'submitting',
                   json.dumps({'photo': URL, 'text': 'synthetic-personal-text'}), URL))


def test_backup_and_restore_prevent_resurrecting_retired_client_data(ledger, tmp_path, monkeypatch):
    monkeypatch.setenv(APPLY, 'true')
    terminal = tmp_path / 'terminal.sqlite'
    active = tmp_path / 'active.sqlite'
    business_db(terminal, delivered=True)
    business_db(active, delivered=False)
    old = BytesIO()
    backup(old, terminal)
    old_active = BytesIO()
    backup(old_active, active)
    ledger.register(REFERENCE, 's3:'+BUCKET, 'test/source.png', IDENTITY, OWNER, 1)
    ledger.observe_managed('postcards', 'card', OWNER, 0, 1, 'done', [('output', REFERENCE)], 2)
    with _lock(exclusive=True):
        assert sweep(ledger, dependencies(terminal), set(), PRODUCTS,
                     {'s3:'+BUCKET: Mock(return_value=True)}, GRACE+10, apply=True,
                     publish_checkpoint=ledger.publish_checkpoint)['deleted'] == 1
        assert clean_metadata(terminal, ledger) == 1
    fresh = BytesIO()
    backup(fresh, terminal, lifecycle=ledger)
    fresh.seek(0)
    with tarfile.open(fileobj=fresh, mode='r:gz') as archive:
        assert b'synthetic-personal-text' not in archive.extractfile('database.sqlite3').read()
    old.seek(0)
    prepared = tmp_path / 'prepared'
    prepare_restore(old, prepared, ledger, ledger.checkpoint())
    with sqlite3.connect(prepared / 'database.sqlite3') as db:
        assert db.execute('SELECT data,result_url FROM postcard_requests').fetchone() == ('{}', None)
        assert db.execute('SELECT amount,status FROM payment_orders').fetchone() == (14900, 'paid')
    old_active.seek(0)
    with pytest.raises(ValueError):
        prepare_restore(old_active, tmp_path / 'would_revive', ledger, ledger.checkpoint())
    assert not (tmp_path / 'would_revive').exists()


def test_unversioned_fallback_requires_real_fence_and_unchanged_policy(ledger):
    policy = {'Statement': [{'Effect': 'Deny', 'Action': ['s3:PutObject'], 'Principal': '*'}]}
    pin = digest(json.dumps(policy, sort_keys=True, separators=(',', ':'), ensure_ascii=True))
    sdk = Mock()
    sdk.get_bucket_policy.return_value = {'Policy': json.dumps(policy)}
    head = {'ETag': IDENTITY['etag'], 'LastModified': TIMESTAMP, 'ContentLength': IDENTITY['size']}
    remove = exact_s3_remover(sdk, BUCKET, exclusive_policy=pin)
    assert not remove('test/source.png', IDENTITY)
    sdk.delete_object.assert_not_called()
    with _lock(exclusive=True):
        sdk.get_bucket_policy.return_value = {'Policy': '{"Statement":[]}'}
        assert not remove('test/source.png', IDENTITY)
        sdk.delete_object.assert_not_called()
        sdk.get_bucket_policy.return_value = {'Policy': json.dumps(policy)}
        sdk.head_object.side_effect = [head, unavailable()]
        assert remove('test/source.png', IDENTITY)
    sdk.delete_object.assert_called_once_with(Bucket=BUCKET, Key='test/source.png')


def test_checkpoint_requires_update_before_the_remover_is_reached(ledger, monkeypatch):
    monkeypatch.setenv(APPLY, 'true')
    ledger.register(REFERENCE, 's3:'+BUCKET, 'test/source.png', IDENTITY, OWNER, 1)
    ledger.observe_managed('postcards', 'op', OWNER, 0, 1, 'done', [('output', REFERENCE)], 2)
    remover = Mock(return_value=True)
    with _lock(exclusive=True):
        def fail_checkpoint():
            raise OSError('Synthetic disk failure')

        with pytest.raises(OSError):
            sweep(ledger, {}, set(), PRODUCTS, {'s3:'+BUCKET: remover}, GRACE+3,
                  apply=True, publish_checkpoint=fail_checkpoint)
    remover.assert_not_called()
    with pytest.raises(RetentionError):
        ledger.verify_checkpoint()


def test_live_sqlite_keeps_request_unchanged_while_a_paid_child_can_use_the_asset(ledger, tmp_path):
    path = tmp_path / 'business.sqlite'
    business_db(path, delivered=True)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE musical_orders(order_id TEXT PRIMARY KEY,user_id INTEGER,status TEXT,delivered INTEGER,image_url TEXT)')
        db.execute('INSERT INTO musical_orders VALUES(?,?,?,?,?)', ('paid-child', OWNER, 'paid', 0, URL))
    ledger.register(REFERENCE, 's3:'+BUCKET, 'test/source.png', IDENTITY, OWNER, 1)
    ledger.observe_managed('postcards', 'card', OWNER, 0, 1, 'done', [('output', REFERENCE)], 2)
    report = sweep(ledger, dependencies(path), set(), PRODUCTS, {}, GRACE+3)
    assert report['dependent'] == 1
    assert clean_metadata(path, ledger) == 0


@pytest.mark.asyncio
async def test_custom_handoff_requires_independent_closure_and_reinstates_hold_on_new_handoff(ledger, tmp_path):
    from media_lifecycle_manual import close_case
    from media_lifecycle_runtime import hold_manual

    ledger.register(REFERENCE, 's3:'+BUCKET, 'test/source.png', IDENTITY, OWNER, 1)
    hold_manual('custom-case', OWNER, [{'url': URL}])
    assert sweep(ledger, {}, set(), PRODUCTS, {}, GRACE+20)['held'] == 1
    evidence = {'product': 'custom_order', 'order': 'custom-case', 'owner': OWNER, 'delivery_sha256': digest('proof'),
                'confirmed_at': 7, 'references': [URL], 'no_open_work': True}
    assert close_case(ledger, tmp_path / 'unused', evidence, 9) == 1
    assert sweep(ledger, {}, set(), PRODUCTS, {}, GRACE+20)['eligible'] == 1
    hold_manual('custom-case', OWNER, [{'url': URL}])
    assert sweep(ledger, {}, set(), PRODUCTS, {}, GRACE+20)['held'] == 1


async def test_live_snapshot_excludes_only_same_finished_context_after_grace(ledger, monkeypatch):
    import asyncio
    import time
    from maxapi.context import MemoryContext
    from media_dependency_inventory import fsm_snapshot, install_fsm_snapshot, stop_fsm_snapshot
    from media_lifecycle_jobs import current_fsm

    from os import getpid
    completed = MemoryContext(1, OWNER)
    active = MemoryContext(2, OWNER)
    await completed.update_data(photo=URL, lifecycle_completed={'at': int(time.time()) - GRACE, 'state': 'None',
                                                               'refs': [digest(REFERENCE)]})
    await active.update_data(photo=URL)
    target = ledger.path.with_name('fsm.json')
    monkeypatch.setenv('BOTMAX_FSM_MEDIA_SNAPSHOT', str(target))
    assert fsm_snapshot([completed])[0]['managed'] == []
    assert fsm_snapshot([completed, active])[0]['managed'] == [digest(REFERENCE)]
    # Rehearse recovery of a socket left by an interrupted process.
    import socket
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(target.with_suffix('.json.sock')))
    service = await install_fsm_snapshot(SimpleNamespace(contexts={1: completed, 2: active}))
    assert service
    try:
        assert await asyncio.to_thread(current_fsm, target, getpid()) == {digest(REFERENCE)}
        with pytest.raises(RetentionError):
            await asyncio.to_thread(current_fsm, target, getpid() + 1)
    finally:
        await stop_fsm_snapshot(service)
