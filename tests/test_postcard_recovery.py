"""Builder failure and recovery with a real synthetic wallet socket."""
import asyncio
import os

import pytest

import database
from accounts.errors import AccountStorageError
from accounts.storage import connect
from entitlements.errors import InvalidOperation
from entitlements.image_authority import ImageAuthority, VerifiedImagePurchase
from entitlements.image_ipc import ImageClient, wallet_action
from entitlements.models import VerifiedOutcome
from payment_receipts.split import Endpoint, listen
from postcard_recovery import authority_release, classify, finish, record, register_failure


@pytest.fixture
async def builder_wallet(credit_db, tmp_path, monkeypatch):
    from accounts.migrations import migrate

    register = tmp_path/'wallet.db'
    register.touch(mode=0o600)
    web = tmp_path/'web.db'
    web.touch(mode=0o600)
    await migrate(web)
    wallet = ImageAuthority(register)
    await wallet.install()
    await credit_db.add_credits(123, 2)
    await wallet.record_purchase(VerifiedImagePurchase('max', 123, 'a'*64, 'invoice', 2, 200))
    path = tmp_path/'rights.sock'
    server = await listen(path, os.getuid(), wallet_action(wallet, web, 'max', max_path=credit_db.DATABASE_PATH))
    endpoint = ImageClient(Endpoint(path, os.getuid()))
    monkeypatch.setattr('entitlements.image_ipc.max_client', lambda: endpoint)
    async with server:
        yield credit_db.DATABASE_PATH, wallet, endpoint


async def submitted(key):
    await database.create_postcard_request(key, 123, {'event':'birthday'})
    assert await database.reserve_postcard_credit(key, 123)
    assert await database.postcard_submission(key, 123)


async def test_unknown_preserves_reserved_unit_and_does_not_repeat_backend_dispatch(builder_wallet):
    path, wallet, client = builder_wallet
    await submitted('old')
    assert await register_failure(path, client, 123, 'old', 'transport_timeout') == 'waiting'
    await register_failure(path, client, 123, 'old', 'transport_timeout')
    assert await wallet.available('max', 123, 'postcard') == 1
    assert (await wallet.find('max', 123, generation='builder:old')).state == 'uncertain'
    assert not await database.postcard_submission('old', 123)
    await submitted('new')
    assert await wallet.available('max', 123, 'postcard') == 0


async def test_definitive_rejection_releases_once_without_credit_mint(builder_wallet):
    path, wallet, client = builder_wallet
    await submitted('declined')
    for _ in range(2):
        assert await register_failure(path, client, 123, 'declined', 'moderation') == 'closed'
    assert (await database.get_postcard_request('declined', 123))['status'] == 'failed'
    assert await wallet.available('max', 123, 'postcard') == 2


async def test_operator_compensation_replays_after_wallet_commit_and_blocks_late_result(builder_wallet):
    path, wallet, client = builder_wallet
    await submitted('late')
    await register_failure(path, client, 123, 'late', 'transport_failure')
    assert await record(path, 123, 'late', 'unknown', decision='operator_compensation', evidence='b'*64) == 'decided'
    entry = await wallet.find('max', 123, generation='builder:late')
    with pytest.raises(InvalidOperation):
        await wallet.move('max', 123, entry.id, 'released', 'not-operator', VerifiedOutcome('compensated', 'b'*64))
    release = authority_release(wallet)

    async def interrupted(*args):
        await release(*args)
        raise RuntimeError('controller interrupted')

    with pytest.raises(RuntimeError, match='interrupted'):
        await finish(path, 123, 'late', interrupted)
    assert (await database.get_postcard_request('late', 123))['status'] == 'reconciling'
    assert not await database.postcard_generated('late', 123, 'https://synthetic.example/card.png')
    assert await asyncio.gather(*(finish(path, 123, 'late', release) for _ in range(2))) == ['closed','closed']
    assert await wallet.available('max', 123, 'postcard') == 2
    async with connect(wallet.path, 5, readonly=True) as db:
        async with db.execute("SELECT COUNT(*) FROM image_changes WHERE action='released' AND subject=?", (entry.id,)) as cursor:
            assert (await cursor.fetchone())[0] == 1
    with pytest.raises(ValueError, match='different decision'):
        await record(path, 123, 'late', 'unknown', decision='operator_compensation', evidence='c'*64)


async def test_saved_result_is_recoverable_after_wallet_commit_connection_loss(builder_wallet, monkeypatch):
    from entitlements.image_ipc import max_commit

    path, wallet, client = builder_wallet
    await submitted('saved')
    url = 'https://synthetic.example/card.png'

    async def commit_then_fail(*args):
        await max_commit(*args)
        raise AccountStorageError('connection lost')

    with monkeypatch.context() as patch:
        patch.setattr('entitlements.image_ipc.max_commit', commit_then_fail)
        with pytest.raises(AccountStorageError):
            await database.postcard_generated('saved', 123, url)
    row = await database.get_postcard_request('saved', 123)
    assert (row['status'], row['result_url']) == ('awaiting_credit', url)
    assert await record(path, 123, 'saved', 'unknown', decision='operator_compensation',
                        evidence='d'*64) == 'result_or_state_changed'
    assert await database.postcard_generated('saved', 123, url)
    assert not await database.postcard_generated('saved', 123, url)
    assert await wallet.available('max', 123, 'postcard') == 1


async def recovery_pass(path, client, bot=None):
    from postcard_recovery import recovery_pass as run

    return await run(path, client, bot, 123 if bot is not None else None, alert_after=0, reminder_after=60)


async def test_worker_resumes_operator_approval_before_native_write(builder_wallet):
    path, wallet, client = builder_wallet
    await submitted('approved')
    await wallet.approve_builder_compensation(123, 'approved', 'b'*64)
    assert (await database.get_postcard_request('approved', 123))['status'] == 'submitting'
    assert not await client.call(123, 'resume_builder_compensation', request_id='approved')
    await recovery_pass(path, client)
    await recovery_pass(path, client)
    assert (await database.get_postcard_request('approved', 123))['status'] == 'failed'
    assert await wallet.available('max', 123, 'postcard') == 2


async def test_native_decision_without_wallet_approval_cannot_compensate(builder_wallet):
    path, wallet, client = builder_wallet
    await submitted('unapproved')
    await record(path, 123, 'unapproved', 'unknown', decision='operator_compensation', evidence='b'*64)
    assert not await client.call(123, 'resume_builder_compensation', request_id='unapproved')
    await recovery_pass(path, client)
    assert (await database.get_postcard_request('unapproved', 123))['status'] == 'reconciling'
    assert await wallet.available('max', 123, 'postcard') == 1


async def test_repeated_operator_replays_share_the_same_wallet_release(builder_wallet):
    path, wallet, client = builder_wallet
    await submitted('race')
    await wallet.approve_builder_compensation(123, 'race', 'b'*64)
    await record(path, 123, 'race', 'unknown', decision='operator_compensation', evidence='b'*64)
    results = await asyncio.gather(*(client.call(123, 'resume_builder_compensation', request_id='race')
                                     for _ in range(2)))
    assert results == [True, True]
    await recovery_pass(path, client)
    assert (await database.get_postcard_request('race', 123))['status'] == 'failed'
    assert not await database.postcard_generated('race', 123, 'https://synthetic.example/card.png')
    entry = await wallet.find('max', 123, generation='builder:race')
    async with connect(wallet.path, 5, readonly=True) as db:
        async with db.execute("SELECT COUNT(*) FROM image_changes WHERE action='released' AND subject=?",
                              (entry.id,)) as cursor:
            assert (await cursor.fetchone())[0] == 1


async def test_worker_replays_legacy_release_after_native_closure_failed(builder_wallet):
    path, wallet, client = builder_wallet
    await submitted('legacy')
    await record(path, 123, 'legacy', 'unknown', decision='operator_compensation', evidence='b'*64)
    await authority_release(wallet)(123, 'builder:legacy', 'operator_compensation', 'b'*64)
    await recovery_pass(path, client)
    assert (await database.get_postcard_request('legacy', 123))['status'] == 'failed'
    assert await wallet.available('max', 123, 'postcard') == 2


async def test_saved_result_wins_before_operator_fence(builder_wallet, monkeypatch):
    from entitlements.image_ipc import max_commit

    path, wallet, client = builder_wallet
    await submitted('wins')
    await wallet.approve_builder_compensation(123, 'wins', 'b'*64)
    url = 'https://synthetic.example/card.png'

    async def commit_then_fail(*args):
        await max_commit(*args)
        raise AccountStorageError('connection lost')

    with monkeypatch.context() as patch:
        patch.setattr('entitlements.image_ipc.max_commit', commit_then_fail)
        with pytest.raises(AccountStorageError):
            await database.postcard_generated('wins', 123, url)
    await recovery_pass(path, client)
    assert (await database.get_postcard_request('wins', 123))['status'] == 'generated'
    assert not await client.call(123, 'resume_builder_compensation', request_id='wins')
    assert await wallet.available('max', 123, 'postcard') == 1


async def test_worker_revisits_unknown_after_notifying_operator(builder_wallet, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    path, wallet, client = builder_wallet
    await submitted('unknown')
    bot = Mock(send_message=AsyncMock(return_value=object()))
    await recovery_pass(path, client, bot)
    await recovery_pass(path, client, bot)
    assert bot.send_message.await_count == 1
    assert (await wallet.find('max', 123, generation='builder:unknown')).state == 'uncertain'
    url = 'https://synthetic.example/card.png'
    saved = AsyncMock(return_value=url)
    monkeypatch.setattr('postcard_recovery.recover_private_result', saved)
    await recovery_pass(path, client, bot)
    saved.assert_awaited_once_with(123, 'unknown')
    assert (await database.get_postcard_request('unknown', 123))['status'] == 'generated'
    assert await wallet.available('max', 123, 'postcard') == 1


def test_error_classification_is_bounded():
    from image_service import GenerationTimeoutError, ImageGenerationError

    assert classify(GenerationTimeoutError('private.example/secret')) == 'transport_timeout'
    assert classify(ImageGenerationError('private.example/secret', category='provider_http')) == 'provider_http'
    assert classify(ImageGenerationError('private.example/secret', category='input-data')) == 'unknown'
