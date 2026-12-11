import asyncio
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from privacy import PrivacyService
from privacy.errors import RegistryUnavailable
from privacy.marketing_gate import MarketingStatus, MessageKind, allows_max_message, send_marketing
from privacy.models import Permission, Scope
from privacy.registry_executor import RegistryBusy
from privacy.working_owner import WorkingRegistryOwner, owner_for
from test_privacy_gates import MAX, USER, apply, owned_working, publish_document, working


async def test_withdrawal_overtakes_full_normal_queue_and_next_part_is_blocked(owned_working):
    owner = owner_for(owned_working.path)
    doc = publish_document(owned_working, Permission.MARKETING)
    apply(PrivacyService(owned_working), MAX, doc)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=object()))
    assert (await send_marketing(bot, user_id=USER, campaign='TEST-priority', part=0)).confirmed

    started, release = Event(), Event()

    def in_progress():
        started.set()
        assert release.wait(5)

    running = asyncio.create_task(owner.run(in_progress))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        jobs = [asyncio.create_task(send_marketing(bot, user_id=USER, campaign='TEST-priority', part=n))
                for n in range(1, 5)]
        # Marketing now checks the native restriction SQLite before it can
        # enter the registry executor. One event-loop turn cannot fill the queue.
        async with asyncio.timeout(3):
            while True:
                with owner.executor._ready:
                    if len(owner.executor._queues[False]) == len(jobs):
                        break
                await asyncio.sleep(0.005)
        assert (await send_marketing(bot, user_id=USER, campaign='TEST-over-limit')).status is MarketingStatus.HOLD

        revoke = asyncio.create_task(owner.withdraw(MAX, doc.kind, Scope(), doc.reference, str(uuid4())))
        await asyncio.sleep(0)
        assert owner.executor.withdrawal_pending()
        release.set()
        assert (await revoke).event.action.value == 'revoke'
        assert [job.status for job in await asyncio.gather(*jobs)] == [MarketingStatus.BLOCKED] * 4
        bot.send_message.assert_awaited_once()
    finally:
        release.set()
        await running


async def test_cancelled_withdrawal_waiter_does_not_cancel_durable_work(owned_working):
    owner = owner_for(owned_working.path)
    doc = publish_document(owned_working, Permission.MARKETING)
    apply(PrivacyService(owned_working), MAX, doc)
    release = Event()
    running = owner.executor.submit(release.wait, 5)
    try:
        revoke = asyncio.create_task(owner.withdraw(MAX, doc.kind, Scope(), doc.reference, str(uuid4())))
        await asyncio.sleep(0)
        revoke.cancel()
        with pytest.raises(asyncio.CancelledError):
            await revoke
    finally:
        release.set()
    assert await asyncio.wrap_future(running)
    assert not await allows_max_message(USER, MessageKind.MARKETING)
    history = await owner.run(PrivacyService(owned_working).history, MAX)
    assert history[0].action.value == 'revoke'


async def test_failed_withdrawal_is_not_acknowledged_and_hold_survives_stop(working, monkeypatch):
    from privacy import journal_checkpoint
    from privacy.activation_fence import FENCE_ROOT

    state = FENCE_ROOT / 'registry-owner'
    state.mkdir(mode=0o700)
    doc = publish_document(working, Permission.MARKETING)
    apply(PrivacyService(working), MAX, doc)
    with WorkingRegistryOwner(working.path) as owner:
        assert await allows_max_message(USER, MessageKind.MARKETING)
        with monkeypatch.context() as failure:
            def disk_error(path, data):
                raise OSError('TEST disk full')

            failure.setattr(journal_checkpoint, '_replace_checkpoint', disk_error)
            with pytest.raises(RegistryUnavailable):
                await owner.withdraw(MAX, doc.kind, Scope(), doc.reference, str(uuid4()))
        assert not await allows_max_message(USER, MessageKind.MARKETING)
        assert await allows_max_message(USER, MessageKind.SERVICE)
    assert (state / 'running').is_file()
    with pytest.raises(RegistryUnavailable):
        with WorkingRegistryOwner(working.path):
            pytest.fail('A held registry reopened automatically.')
    assert PrivacyService(working).allows_marketing_messages(MAX)  # Offline evidence before reconciliation.


async def test_reserved_withdrawal_queue_overload_latches_hold(owned_working):
    owner = owner_for(owned_working.path)
    doc = publish_document(owned_working, Permission.MARKETING)
    apply(PrivacyService(owned_working), MAX, doc)
    release = Event()
    blocker = owner.executor.submit(release.wait, 5)
    # Ensure the blocker has entered the worker, so all four withdrawals wait.
    while owner.executor._queues[False]:
        await asyncio.sleep(0)
    jobs = [asyncio.create_task(owner.withdraw(MAX, doc.kind, Scope(), doc.reference, str(uuid4()))) for _ in range(4)]
    try:
        await asyncio.sleep(0)
        with pytest.raises(RegistryBusy):
            await owner.withdraw(MAX, doc.kind, Scope(), doc.reference, str(uuid4()))
    finally:
        release.set()
    await asyncio.wrap_future(blocker)
    assert all(result.event.action.value == 'revoke' for result in await asyncio.gather(*jobs))
    assert not await allows_max_message(USER, MessageKind.MARKETING)
    assert (owner.directory / 'running').is_file()


def test_second_process_cannot_access_owned_registry(owned_working):
    owner = owner_for(owned_working.path)
    code = '''
import asyncio
import sys
from pathlib import Path
from privacy import activation_fence
from privacy.errors import RegistryUnavailable
from privacy.repository import WorkingPrivacyRepository
from privacy.working_owner import WorkingRegistryOwner
from privacy.marketing_gate import allows_max_message, MessageKind

path = Path(sys.argv[1])
activation_fence.FENCE_ROOT = Path(sys.argv[2])
assert not asyncio.run(allows_max_message(int(sys.argv[3]), MessageKind.MARKETING))
for operation in (lambda: WorkingPrivacyRepository(path), lambda: WorkingRegistryOwner(path).__enter__()):
    try:
        operation()
    except RegistryUnavailable:
        continue
    raise AssertionError('Another process used the online registry.')
'''
    child = subprocess.run([sys.executable, '-c', code, str(owner.path), str(owner.directory.parent), str(USER)],
                           capture_output=True, timeout=10)
    assert child.returncode == 0, child.stderr


def test_process_exit_after_marker_prevents_another_post_and_retains_hold(working):
    from privacy.activation_fence import FENCE_ROOT
    from privacy.dispatch import DispatchJournal, Operation, State

    (FENCE_ROOT / 'registry-owner').mkdir(mode=0o700)
    code = '''
import os
import sys
from pathlib import Path
from privacy import activation_fence
from privacy.dispatch import DispatchJournal, Operation
from privacy.working_owner import WorkingRegistryOwner
path = Path(sys.argv[1])
activation_fence.FENCE_ROOT = Path(sys.argv[2])
with WorkingRegistryOwner(path) as owner:
    def write_marker():
        journal = DispatchJournal(owner.repository)
        op = Operation.create('provider', 'TEST crash', 'TEST binding')
        claim = journal.claim(op, lambda db: True)
        assert journal.begin(claim, lambda db: True)
        os._exit(71)
    owner.executor.submit(write_marker).result()
'''
    child = subprocess.run([sys.executable, '-c', code, str(working.path), str(FENCE_ROOT)],
                           capture_output=True, timeout=10)
    assert child.returncode == 71, child.stderr
    op = Operation.create('provider', 'TEST crash', 'TEST binding')
    journal = DispatchJournal(working)
    assert journal.state(op) is State.STARTED
    assert journal.claim(op, lambda db: True) is None
    with pytest.raises(RegistryUnavailable):
        with WorkingRegistryOwner(working.path):
            pytest.fail('Unclean ownership was accepted.')


async def test_running_owner_remembers_channels_if_root_and_settings_disappear(owned_working, monkeypatch):
    from shutil import rmtree

    owner = owner_for(owned_working.path)
    doc = publish_document(owned_working, Permission.MARKETING)
    apply(PrivacyService(owned_working), MAX, doc)
    assert await allows_max_message(USER, MessageKind.MARKETING)
    rmtree(owner.directory.parent)
    for name in ('PRIVACY_GATE_MODE', 'PRIVACY_GATE_CHANNELS', 'PRIVACY_MARKETING_ENFORCEMENT',
                 'PRIVACY_ANALYTICS_ENFORCEMENT', 'PRIVACY_WORKING_REGISTRY'):
        monkeypatch.delenv(name)
    assert not await allows_max_message(USER, MessageKind.MARKETING)
    assert await allows_max_message(USER, MessageKind.TRANSACTIONAL)
