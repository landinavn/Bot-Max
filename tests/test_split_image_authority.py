import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
import os
from uuid import uuid4

import pytest

import database
from accounts import AccountRepository
from accounts.errors import AccountStorageError
from accounts.migrations import inspect_schema, migrate
from accounts.storage import connect
from entitlements.errors import Conflict, InsufficientRights, InvalidTransition
from entitlements.image_authority import ImageAuthority, VerifiedImagePurchase
from entitlements.image_cutover import Cutover, migrate_image_rights
from entitlements.image_ipc import ImageClient, max_reserve, max_submit, wallet_action
from entitlements.models import VerifiedOutcome
from payment_receipts.guard import install_target_guard
from payment_receipts.registry import RegistryUnavailable
from payment_receipts.split import Endpoint, listen, request
from web_payment_checkout import WebCheckoutStore


@pytest.fixture
async def separate(tmp_path, monkeypatch):
    legacy, web, register = [tmp_path / name for name in ('max.sqlite3', 'web.sqlite3', 'image.sqlite3')]
    web.touch()
    register.touch(mode=0o600)
    monkeypatch.setattr(database, 'DATABASE_PATH', legacy)
    await database.init_db()
    await migrate(web)
    await WebCheckoutStore(web).install()
    owner = (await AccountRepository(web).create_account()).id
    other = (await AccountRepository(web).create_account()).id
    async with connect(web, 3) as db:
        await install_target_guard(db, 'fixture', 'web', '/unused-key', 'ed25519:fixture')
        await db.execute('INSERT INTO account_identities(id,account_id,provider,provider_subject,verified_at) VALUES(?,?,?,?,?)',
                         (str(uuid4()), owner, 'max', '42', '2026-12-03T00:00:00Z'))
        await db.execute('''INSERT INTO account_link_operations
            (operation_id,account_id,session_id,code_mac,created_at,expires_at,max_user_id,max_claimed_at,
             max_confirmed_at,completed_at,state) VALUES (?,?,?,'fixture',1,5,42,2,3,4,'completed')''',
                         (str(uuid4()), owner, str(uuid4())))
        await db.commit()
    async with connect(legacy, 3) as db:
        await db.execute('INSERT INTO users(user_id,balance,free_trial_used,total_generations) VALUES (42,1,1,2)')
        await db.execute('''INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name,
            status,provider_payment_id,paid_at) VALUES ('old-package',42,3,19900,'test','paid','original-receipt','2026-11-02')''')
        await db.commit()
    authority = ImageAuthority(register, clock=lambda: 100)
    await authority.install()
    return authority, Cutover(legacy, web, 'merchant.test', 'isolated-cutover'), owner, other


async def test_two_channels_share_the_same_remaining_legacy_credit_and_trial(separate):
    authority, config, owner, other = separate
    verified = {'old-package': (1, 'checked-allocation-digest')}
    await migrate_image_rights(authority, config, verified)
    await migrate_image_rights(authority, config, verified)
    assert await inspect_schema(config.web_database) == 'applied'
    assert not await authority.trial('web', owner, claim=True)
    assert not await authority.trial('max', 42, claim=True)
    assert await authority.trial('web', other, claim=True)
    assert not await authority.trial('web', other, claim=True)
    first, second = await asyncio.gather(
        authority.reserve('max', 42, 'postcard', 'max-image', 'max-reserve'),
        authority.reserve('web', owner, 'vision_board', 'web-image', 'web-reserve'),
        return_exceptions=True,
    )
    assert sum(isinstance(item, InsufficientRights) for item in (first, second)) == 1
    winner, channel, actor = (second, 'web', owner) if isinstance(first, InsufficientRights) else (first, 'max', 42)
    assert await authority.available('max', 42, 'postcard') == 0
    assert await authority.available('web', owner, 'vision_board') == 0
    with pytest.raises(InsufficientRights):
        await authority.hold_refund('max', 'old-package', 1, 'cannot-refund')
    await authority.move(channel, actor, winner.id, 'submitting', 'submit')
    await authority.move(channel, actor, winner.id, 'uncertain', 'timeout')
    with pytest.raises(InvalidTransition):
        await authority.move(channel, actor, winner.id, 'released', 'not-an-outcome',
                             VerifiedOutcome('not_submitted', 'timeout'))
    restarted = ImageAuthority(authority.path, clock=lambda: 101)
    assert (await restarted.find(channel, actor, generation=winner.generation_ref)).state == 'uncertain'
    await restarted.move(channel, actor, winner.id, 'released', 'confirmed-failed', VerifiedOutcome('failed', 'verified'))
    assert await restarted.available('web', owner, 'vision_board') == 1
    refund = await restarted.hold_refund('max', 'old-package', 1, 'max-refund')
    assert refund['amount'] == 6633
    assert await restarted.available('web', owner, 'vision_board') == 0
    # The independent refund journal and its original payment evidence remain
    # sufficient after losing the Web payment database.
    config.web_database.unlink()
    assert await restarted.hold_refund('max', 'old-package', 1, 'max-refund') == refund
    confirmed = await restarted.settle_refund('max-refund', 'confirmed', 'a' * 64, amount=6633)
    assert await restarted.settle_refund('max-refund', 'confirmed', 'a' * 64, amount=6633) == confirmed
    with pytest.raises(Conflict):
        await restarted.settle_refund('max-refund', 'cancelled', 'b' * 64)


async def test_repeated_receipts_partial_refunds_and_restore_without_web_database(separate, tmp_path):
    authority, config, owner, _ = separate
    await migrate_image_rights(authority, config)
    with pytest.raises(InsufficientRights):
        await authority.hold_refund('max', 'old-package', 1, 'unattributed')
    purchase = VerifiedImagePurchase('web', owner, 'web-payment-fingerprint', 'web-order', 3, 19900)
    await asyncio.gather(*(authority.record_purchase(purchase) for _ in range(10)))
    with pytest.raises(Conflict):
        await authority.record_purchase(replace(purchase, channel='max', owner=42))
    for index, expected in enumerate((6633, 6633, 6634)):
        refund = f'refund-{index}'
        assert (await authority.hold_refund('web', 'web-order', 1, refund))['amount'] == expected
        if index == 1:
            from entitlements.image_runtime import backup_register
            from hashlib import file_digest

            config.web_database.unlink()
            archived = tmp_path / 'last-rights-backup.sqlite3'
            checksum = await asyncio.to_thread(backup_register, authority.path, archived)
            with archived.open('rb') as source:
                assert file_digest(source, 'sha256').hexdigest() == checksum
            authority = ImageAuthority(archived)
            assert (await authority.hold_refund('web', 'web-order', 1, refund))['state'] == 'held'
        await authority.settle_refund(refund, 'confirmed', str(index) * 64, amount=expected)
    assert await authority.available('web', owner, 'vision_board') == 1


async def test_local_ipc_dispatch_fence_and_both_payment_db_spend_fences(separate, tmp_path, monkeypatch):
    authority, config, owner, _ = separate
    await migrate_image_rights(authority, config)
    assert await inspect_schema(config.web_database) == 'applied'
    with pytest.raises(AccountStorageError):
        async with connect(config.max_database, 3) as db:
            await db.execute('UPDATE users SET balance=balance-1 WHERE user_id=42')
    with pytest.raises(AccountStorageError):
        async with connect(config.web_database, 3) as db:
            await db.execute("""INSERT INTO entitlement_reservations
                VALUES ('id',?,'image_credit','postcard',1,NULL,'gen','reserved',1)""", (owner,))

    async with AsyncExitStack() as stack:
        clients = {}
        for role in ('max', 'web'):
            endpoint = Endpoint(tmp_path / (role + '.socket'), os.getuid())
            server = await listen(endpoint.path, os.getuid(), wallet_action(authority, config.web_database, role))
            await stack.enter_async_context(server)
            clients[role] = ImageClient(endpoint)
            await clients[role].require_cohort(config.cohort)
            with pytest.raises(RegistryUnavailable):
                await clients[role].require_cohort('another-cutover')
        monkeypatch.setenv('BOTMAX_IMAGE_AUTHORITY_SOCKET', str(clients['max'].endpoint.path))
        monkeypatch.setenv('BOTMAX_IMAGE_AUTHORITY_UID', str(os.getuid()))
        if os.getuid() != 0:
            assert (await database.get_user(42))['balance'] == 1
        await max_reserve(clients['max'], 42, 'postcard', 'operation')
        assert sorted(await asyncio.gather(*(max_submit(clients['max'], 42, 'operation') for _ in range(5)))) == [False]*4 + [True]
        with pytest.raises(InsufficientRights):
            await clients['web'].reserve(owner, 'image_credit', 'postcard', 1,
                                         generation_ref='web-generation', idempotency_key='web-key')
        assert await clients['web'].find(owner, 'operation') is None
        with pytest.raises(RegistryUnavailable):
            await request(Endpoint(clients['web'].endpoint.path, os.getuid()+1), {'owner': owner})


async def test_closed_web_endpoint_disallows_rights_mutation(separate, tmp_path):
    from payment_receipts.guard import PaymentAuthorizationError

    authority, config, owner, _ = separate
    await migrate_image_rights(authority, config)
    endpoint = Endpoint(tmp_path / 'readonly-web.socket', os.getuid())
    server = await listen(endpoint.path, os.getuid(), wallet_action(
        authority, config.web_database, 'web', max_path=config.max_database, read_only=True))
    async with server:
        web = ImageClient(endpoint, config.cohort)
        assert await web.call(42, 'registered_max')
        assert await web.get_available(owner, 'image_credit', 'postcard') == 1
        with pytest.raises(RegistryUnavailable):
            await ImageClient(endpoint, 'another-cohort').get_available(owner, 'image_credit', 'postcard')
        with pytest.raises(PaymentAuthorizationError):
            await web.reserve(owner, 'image_credit', 'postcard', 1,
                              generation_ref='forbidden', idempotency_key='forbidden')
        with pytest.raises(PaymentAuthorizationError):
            await web.call(owner, 'trial', claim=True)
        assert await web.get_available(owner, 'image_credit', 'postcard') == 1


async def test_two_sided_linking_over_sockets_without_max_table_in_web(separate, tmp_path):
    import re

    from account_linking import LinkingService, LinkingSettings
    from account_linking.errors import InvalidLink
    from account_linking.ipc import MaxLinkClient, link_action, registration_lookup
    from auth.email_sender import FakeEmailSender
    from auth.service import AuthService
    from auth.settings import AuthSettings

    authority, config, _, _ = separate
    await migrate_image_rights(authority, config)
    await database.add_credits(57, 1)
    # New native rows may exist without an image entitlement. Linking checks
    # registration using only a narrow authenticated read, never the native balance.
    rights = Endpoint(tmp_path / 'registration.socket', os.getuid())
    bridge = Endpoint(tmp_path / 'link.socket', os.getuid())
    mail = FakeEmailSender()
    auth = AuthService(config.web_database, AuthSettings(secret=b'auth-config-synthetic-' * 2, environment='test'), mail)
    async with AsyncExitStack() as stack:
        role = wallet_action(authority, config.web_database, 'web', max_path=config.max_database)
        await stack.enter_async_context(await listen(rights.path, os.getuid(), role))
        linking = LinkingService(config.web_database, LinkingSettings(secret=b'link-config-synthetic-' * 2),
                                 verify_max=registration_lookup(rights))
        await stack.enter_async_context(await listen(bridge.path, os.getuid(), link_action(linking)))
        max_linking = MaxLinkClient(bridge)
        auth_request = await auth.request_email_code('split@example.test', source='203.0.113.1')
        code = re.search(r'Ваш код для входа: ([0-9]+)', mail.messages[-1].body)[1]
        session = await auth.verify_email_code(auth_request.challenge_id, code, source='203.0.113.1')
        started = await linking.start(session.token, source='203.0.113.1')
        assert await max_linking.registered_max(57)
        assert not await max_linking.registered_max(58)
        with pytest.raises(InvalidLink):
            await max_linking.claim_from_max(58, started.code)
        claimed = await max_linking.claim_from_max(57, started.code)
        assert (await max_linking.confirm_from_max(57, claimed.operation_id)).status == 'max_confirmed'
        assert (await linking.confirm(session.token, claimed.operation_id, source='203.0.113.1')).status == 'completed'
        wallet = ImageClient(rights)
        assert await authority.trial('max', 57, claim=True)
        assert not await wallet.call(session.account.id, 'trial', claim=True)
        assert await wallet.get_available(session.account.id, 'image_credit', 'postcard') == 1


async def test_historical_allocation_is_idempotent_and_conserves_balance(separate):
    authority, config, owner, _ = separate
    await migrate_image_rights(authority, config)
    assert await authority.available('max', 42, 'postcard') == 1
    with pytest.raises(InsufficientRights):
        await authority.hold_refund('max', 'old-package', 1, 'refund')
    reservation = await authority.reserve('max', 42, 'postcard', 'generation-a', 'reserve-a')
    with pytest.raises(Conflict):
        await authority.allocate_historical('old-package', 1, 3, 19900, 'a'*64)
    await authority.move('max', 42, reservation.id, 'released', 'release-a',
                         VerifiedOutcome('not_submitted', 'proved'))
    await asyncio.gather(*(authority.allocate_historical('old-package', 1, 3, 19900, 'a'*64) for _ in range(3)))
    assert await authority.available('max', 42, 'postcard') == 1
    held = await authority.hold_refund('max', 'old-package', 1, 'refund')
    assert held['amount'] == 6633
    await authority.settle_refund('refund', 'confirmed', 'b'*64, amount=6633)
    assert await authority.available('max', 42, 'postcard') == 0


async def test_unlink_recovers_second_database_and_relink_preserves_trial(separate, monkeypatch):
    from entitlements import link_review
    from contextlib import asynccontextmanager

    authority, config, owner, _ = separate
    await migrate_image_rights(authority, config)
    reservation = await authority.reserve('max', 42, 'postcard', 'existing', 'existing')
    await link_review.open_case(authority, config.web_database, 'case-a', owner, 42, 'a'*64)
    with pytest.raises(Conflict):
        await link_review.finish(authority, config.web_database, 'case-a', 'b'*64)
    await authority.move('max', 42, reservation.id, 'released', 'existing-release',
                         VerifiedOutcome('not_submitted', 'proved'))
    await authority.record_purchase(VerifiedImagePurchase('max', 42, 'review-receipt', 'review-order', 1, 100))
    with pytest.raises(Conflict):
        await authority.reserve('max', 42, 'postcard', 'while-held', 'while-held')
    assert (await link_review.preview(authority, 'case-a'))['paid_and_legacy_by_origin'] == {'max': 2, 'web': 0}
    original = link_review.connect

    @asynccontextmanager
    async def crash(path, *args, **kwargs):
        if path == config.web_database:
            raise OSError('synthetic interruption between databases')
        async with original(path, *args, **kwargs) as connection:
            yield connection

    with monkeypatch.context() as patch:
        patch.setattr(link_review, 'connect', crash)
        with pytest.raises(OSError):
            await link_review.finish(authority, config.web_database, 'case-a', 'b'*64)
    assert (await link_review.preview(authority, 'case-a'))['state'] == 'ended'
    assert await authority.available('web', owner, 'postcard') == 0
    assert (await link_review.finish(authority, config.web_database, 'case-a', 'b'*64))['state'] == 'finished'
    assert (await link_review.finish(authority, config.web_database, 'case-a', 'b'*64))['state'] == 'finished'
    assert not await authority.trial('web', owner, claim=True)
    assert await authority.available('max', 42, 'postcard') == 2
    await authority.link(owner, 42, 'confirmed-operation:new-fixture')
    assert await authority.available('web', owner, 'postcard') == 2
    assert not await authority.trial('web', owner, claim=True)
