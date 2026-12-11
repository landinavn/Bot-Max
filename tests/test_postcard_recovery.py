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
    server = await listen(path, os.getuid(), wallet_action(wallet, web, 'max'))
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


def test_error_classification_is_bounded():
    from image_service import GenerationTimeoutError, ImageGenerationError

    assert classify(GenerationTimeoutError('private.example/secret')) == 'transport_timeout'
    assert classify(ImageGenerationError('private.example/secret', category='provider_http')) == 'provider_http'
    assert classify(ImageGenerationError('private.example/secret', category='input-data')) == 'unknown'
