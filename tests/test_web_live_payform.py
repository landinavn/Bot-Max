import asyncio
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import aiosqlite
import pytest

import database
from accounts import AccountRepository
from accounts.migrations import migrate
from entitlements.errors import InsufficientRights, InvalidOperation
from entitlements.models import VerifiedOutcome
from payment_receipts.ed25519 import public_pin
from payment_receipts.guard import install_target_guard
from payment_receipts.live import LiveSettlement
from payment_receipts.live_links import SplitWebCheckout, link_action
from payment_receipts.split import Endpoint, SplitPayment, Writer, signer_action, writer_action
from payment_receipts.witness import IndependentWitness
from payment_receipts.web_refunds import WebRefunds
from prodamus import ProdamusPayments, sign_payload
from web_api.commerce.core_checkout import CoreCheckout
from web_payment_checkout import ProdamusPayform


class LocalPayformReply:
    def __init__(self):
        self.requests = []

    async def content(self, size):
        assert size == 4096
        yield b'https://fixture.payform.ru/pay/synthetic'

    def session(self, *, timeout, trust_env):
        assert timeout.total == 30 and trust_env is False

        class Session:
            async def __aenter__(inner):
                return inner

            async def __aexit__(inner, *args):
                pass

            def get(inner, url, *, allow_redirects):
                assert allow_redirects is False
                self.requests.append(url)
                from contextlib import asynccontextmanager

                @asynccontextmanager
                async def reply():
                    yield SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=self.content))
                return reply()

        return Session()


async def live_payform(tmp_path, monkeypatch, *, split_rights, web_db=None, clock=None):
    existing_web = web_db is not None
    cfg = SimpleNamespace(prodamus_domain='fixture.payform.ru', prodamus_secret_key='synthetic-form-key',
                          prodamus_return_url='https://max.ru/example_bot',
                          prodamus_webhook_url='https://app.wish-bot.ru/prodamus/webhook', bot_link='https://max.ru/example_bot')
    payments = ProdamusPayments(cfg)
    payform = LocalPayformReply()
    witness = IndependentWitness.provision(tmp_path / 'witness', {})
    private, public = tmp_path / 'sign.key', tmp_path / 'verify.pub'
    subprocess.run(['/usr/bin/openssl','genpkey','-algorithm','ED25519','-out',str(private)], check=True)
    subprocess.run(['/usr/bin/openssl','pkey','-in',str(private),'-pubout','-out',str(public)], check=True)
    private.chmod(0o600)
    max_db, web_db = tmp_path / 'bot.sqlite3', web_db or tmp_path / 'accounts.sqlite3'
    for path in (max_db, web_db):
        if not path.exists():
            path.touch(mode=0o600)
    await database.init_db(database_path=max_db)
    await migrate(web_db)
    owner = None if existing_web else (await AccountRepository(web_db).create_account()).id
    profile = SplitPayment(public, public_pin(public), 10001, Endpoint(tmp_path/'signer',10001),
                           Writer(max_db, Endpoint(tmp_path/'max',10002)), Writer(web_db, Endpoint(tmp_path/'web',10003)))
    # This unit test exercises actual Ed25519 permits in-process. OS identity isolation
    # remains a property of the separately tested Unix-socket pilot.
    monkeypatch.setattr(SplitPayment, 'verify_target', lambda self, audience: None)
    root = tmp_path / 'registry'
    root.mkdir(mode=0o700)
    from time import time

    scope = LiveSettlement(root, payments, witness, profile, issue_enabled=True, clock=clock or time,
                           transport=ProdamusPayform(payments, session=payform.session))
    identifier = scope.registry.provision()
    await scope.web.store.install()
    for audience, path in scope.target_paths.items():
        async with aiosqlite.connect(path) as db:
            await db.execute('CREATE TABLE live_payment_scope(identity TEXT PRIMARY KEY NOT NULL) STRICT')
            await db.execute('INSERT INTO live_payment_scope VALUES (?)', (identifier,))
            await install_target_guard(db, identifier, audience, public, profile.public_pin)
            await db.commit()
    authority = None
    if split_rights:
        from entitlements.image_authority import ImageAuthority
        from entitlements.image_cutover import Cutover, migrate_image_rights

        path = tmp_path / 'independent-image-register.sqlite3'
        path.touch(mode=0o600)
        authority = ImageAuthority(path, clock=scope.clock)
        await authority.install()
        await migrate_image_rights(authority, Cutover(max_db, web_db, scope.form.merchant_id, 'linux-rehearsal'))
        scope.image_authority = authority
    signer = signer_action(scope.registry, private, scope.form.merchant_id)

    async def sign(self, reference, audience, operation, receipt, order_num, binding):
        return await signer(dict(merchant=reference.merchant_id, reference=reference.provider_payment_id,
                                 audience=audience, operation=operation, receipt=receipt, order_num=order_num, binding=binding))

    async def apply(self, audience, payload):
        return await writer_action(self, audience, live_hostname=scope.form.hostname)(payload)

    monkeypatch.setattr(SplitPayment, 'sign', sign)
    monkeypatch.setattr(SplitPayment, 'apply', apply)

    return SimpleNamespace(scope=scope, cfg=cfg, payform=payform, profile=profile, owner=owner, authority=authority,
                           max_db=max_db, web_db=web_db, witness=witness, root=root, payments=payments)


@pytest.mark.parametrize(('broker', 'split_rights'), [(False, False), (True, False), (True, True)])
async def test_production_shape_uses_common_form_signature_receipt_and_distinct_grants(
        tmp_path, monkeypatch, broker, split_rights):
    fixture = await live_payform(tmp_path, monkeypatch, split_rights=split_rights)
    scope, cfg, payform, profile, owner, authority, max_db, web_db, witness, root, payments = (
        fixture.scope, fixture.cfg, fixture.payform, fixture.profile, fixture.owner, fixture.authority,
        fixture.max_db, fixture.web_db, fixture.witness, fixture.root, fixture.payments)
    cmd = str(uuid4())
    if broker:
        dispatch = link_action(scope, issue_enabled=True)

        async def ipc(endpoint, data, *, timeout):
            assert endpoint == profile.signer and timeout >= 30
            return await dispatch(data)

        monkeypatch.setattr('payment_receipts.live_links.request_role', ipc)
        checkout_service = SplitWebCheckout(scope.web.store, profile.signer, issue_enabled=True)
        await asyncio.gather(*(checkout_service.create(owner, package='three', command=cmd) for _ in range(8)))
    else:
        checkout_service = scope.web
    checkout = await checkout_service.create(owner, package='three', command=cmd)
    assert checkout == await checkout_service.create(owner, package='three', command=cmd)
    if broker:
        with pytest.raises(ValueError):
            await dispatch({'owner': str(uuid4()), 'order_num': checkout.intent.order.order_num})
    assert len(payform.requests) == 1
    outgoing = payform.requests[0]
    assert outgoing.host == 'fixture.payform.ru'
    assert outgoing.query['urlNotification'] == cfg.prodamus_webhook_url
    assert outgoing.query['urlReturn'].startswith('https://app.wish-bot.ru/account?checkout=web-')
    assert checkout.intent.order.offer_version.startswith('WEB-')
    projection = CoreCheckout(scope, web_db)
    assert projection.link_token(checkout) is None
    with pytest.raises(ValueError):
        projection.fixture_notice(checkout)
    receipt = {'order_num':checkout.intent.order.order_num, 'order_id':'fixture-01',
               'payment_status':'success','sum':'199.00',
               'products':[{'name':checkout.intent.order.product_name,'price':'199.00','quantity':'1'}]}
    assert (await scope.receive(receipt, 'invalid')).outcome == 'rejected'
    assert not await scope.ledger.get_available(owner, 'image_credit', 'postcard')
    receipt_signature = sign_payload(receipt, cfg.prodamus_secret_key)
    if split_rights:
        from payment_receipts.registry import RegistryUnavailable

        async def offline(payment):
            raise RegistryUnavailable('Simulated failure after the guarded target commit')

        record = authority.record_purchase
        monkeypatch.setattr(authority, 'record_purchase', offline)
        with pytest.raises(RegistryUnavailable):
            await scope.receive(receipt, receipt_signature)
        assert await scope.registry.order_state(receipt['order_num']) == 'settlement_pending'
        assert await authority.available('web', owner, 'postcard') == 0
        monkeypatch.setattr(authority, 'record_purchase', record)
        await scope.recover_pending()
    await scope.receive(receipt, receipt_signature)
    await scope.receive(receipt, receipt_signature)
    assert await scope.registry.order_state(receipt['order_num']) == 'settled'
    async with aiosqlite.connect(web_db) as db:
        assert await (await db.execute('SELECT source FROM entitlement_events')).fetchall() == [('payment.prodamus',)]
    assert await scope.ledger.get_available(owner, 'image_credit', 'postcard') == 3
    if split_rights:
        assert await authority.available('web', owner, 'postcard') == 3
        monkeypatch.setattr(database, 'DATABASE_PATH', max_db)
        order_id = 'max-42-' + uuid4().hex
        from prodamus import PACKAGES

        amount, name = PACKAGES[3]
        assert amount == 19900
        await database.create_payment_order(order_id, 42, 3, amount, name)
        max_notice = {'order_num': order_id, 'order_id': 'fixture-max-only', 'payment_status': 'success',
                      'sum': '199.00', 'products': [{'name': name, 'price': '199.00', 'quantity': '1'}]}
        signature = sign_payload(max_notice, cfg.prodamus_secret_key)
        await asyncio.gather(*(scope.receive(max_notice, signature) for _ in range(5)))
        assert await scope.registry.order_state(order_id) == 'settled'
        assert await authority.available('max', 42, 'postcard') == 3
        assert await authority.available('web', owner, 'postcard') == 3
        reservation = await authority.reserve('web', owner, 'postcard', 'used', 'used:reserve')
        await authority.move('web', owner, reservation.id, 'submitting', 'used:submit')
        await authority.move('web', owner, reservation.id, 'committed', 'used:commit', VerifiedOutcome('success','saved'))
        ticket = await authority.hold_refund('web', receipt['order_num'], 2, 'refund-order')
        assert ticket['amount'] == 13266
        assert await authority.available('web', owner, 'postcard') == 0
        with pytest.raises(InvalidOperation):
            await WebRefunds.at(web_db).hold(owner, receipt['order_num'], 2, str(uuid4()))
        return

    if broker:
        split_projection = CoreCheckout(checkout_service, web_db)
        assert await split_projection.display(checkout) == 'paid'
        with pytest.raises(ValueError):
            await dispatch({'action':'status','owner':str(uuid4()),'order_num':receipt['order_num']})

        repository = WebRefunds.at(web_db)
        grant = await scope.ledger.reserve(owner,'image_credit','postcard',1,generation_ref='used',idempotency_key='used:reserve')
        await scope.ledger.commit(owner,grant.id,verification=VerifiedOutcome('success','saved'),idempotency_key='used:commit')
        refund_id = str(uuid4())
        with pytest.raises(InvalidOperation,match='использованы'):
            await repository.hold(owner,receipt['order_num'],3,refund_id)
        hold = await repository.hold(owner,receipt['order_num'],2,refund_id)
        assert (hold['state'],hold['amount']) == ('held',13266)
        assert await scope.ledger.get_available(owner,'image_credit','postcard') == 0
        with pytest.raises(InsufficientRights):
            await scope.ledger.reserve(owner,'image_credit','postcard',1,generation_ref='after',idempotency_key='after:reserve')
        with pytest.raises(InvalidOperation,match='Сумма'):
            await repository.complete(refund_id,confirmation=True,evidence='verified-refund',amount=13265)
        assert await repository.hold(owner,receipt['order_num'],2,refund_id) == hold
        confirmed = await repository.complete(refund_id,confirmation=True,evidence='verified-refund',amount=13266)
        assert confirmed['state'] == 'confirmed'
        assert await WebRefunds.at(web_db).complete(refund_id,confirmation=True,evidence='verified-refund',amount=13266) == confirmed
        await scope.receive(receipt, receipt_signature)
        assert await scope.ledger.get_available(owner,'image_credit','postcard') == 0

        original = LocalPayformReply.content

        async def lost(self, size):
            async for _ in original(self, size):
                yield b"partial"
                raise TimeoutError

        monkeypatch.setattr(LocalPayformReply, 'content', lost)
        command = str(uuid4())
        failed = await checkout_service.create(owner, package='one', command=command)
        assert failed.state == 'link_unknown'
        restarted = SplitWebCheckout(scope.web.store, profile.signer, issue_enabled=True)
        assert failed == await restarted.create(owner, package='one', command=command)
        assert len(payform.requests) == 2
