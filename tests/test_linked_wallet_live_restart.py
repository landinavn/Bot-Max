"""Loopback HTTP, actual permit signatures, SQLite journals and Unix writer sockets."""
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
import os
import socket
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import aiosqlite
from aiohttp import ClientSession
import pytest

import database
from accounts.migrations import migrate
from entitlements.image_authority import ImageAuthority
from entitlements.image_cutover import Cutover, migrate_image_rights
from payment_receipts import live_runtime
from payment_receipts.ed25519 import public_pin
from payment_receipts.errors import RegistryUnavailable
from payment_receipts.guard import install_target_guard
from payment_receipts.local_ipc import Endpoint, listen, request
from payment_receipts.split import SplitPayment, Writer, signer_action, writer_action
from payment_receipts.witness import IndependentWitness
from prodamus import PACKAGES, sign_payload


@pytest.mark.asyncio
async def test_live_http_switch_restarts_after_native_commit_and_replays_old_receipts(tmp_path, monkeypatch):
    cfg = SimpleNamespace(prodamus_domain='fixture.payform.ru', prodamus_secret_key='synthetic-restart-key',
                          prodamus_return_url='https://max.ru/example_bot',
                          prodamus_webhook_url='https://app.wish-bot.ru/prodamus/webhook', bot_link='https://max.ru/example_bot')
    max_db, web_db, rights = (tmp_path / name for name in ('max.sqlite', 'web.sqlite', 'rights.sqlite'))
    web_db.touch(mode=0o600)
    rights.touch(mode=0o600)
    monkeypatch.setattr(database, 'DATABASE_PATH', max_db)
    await database.init_db()
    await migrate(web_db)
    account = 42

    async def order(units, receipt):
        amount, label = PACKAGES[units]
        name = f'max-{account}-{uuid4().hex}'
        await database.create_payment_order(name, account, units, amount, label)
        price = f'{amount // 100}.{amount % 100:02}'
        return {'order_num': name, 'order_id': receipt, 'payment_status': 'success', 'sum': price,
                'products': [{'name': label, 'price': price, 'quantity': '1'}]}

    old = await order(1, 'historical-test-only')
    delayed = await order(3, 'new-test-only')
    await database.add_credits(account, 1, payment_order_id=old['order_num'], provider_payment_id=old['order_id'])

    from max_subject_requests import decide, install, permits

    await install(max_db)
    await decide(max_db, 'synthetic-hold', account, 'synthetic-case', 'restrict', 'a'*64)
    assert not await permits(account, path=max_db)

    # The fixture runs under one local UID. The IPC protocol still checks the kernel peer.
    # Production's distinct UIDs and ACLs are independently verified on the VPS.
    current_uid = os.geteuid()
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    private, public = tmp_path / 'permit.key', tmp_path / 'permit.pub'
    subprocess.run(['/usr/bin/openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(private)], check=True)
    subprocess.run(['/usr/bin/openssl', 'pkey', '-in', str(private), '-pubout', '-out', str(public)], check=True)
    private.chmod(0o600)
    witness = IndependentWitness.provision(tmp_path / 'witness', {})
    signer_path, max_path, web_path = (tmp_path / n for n in ('signer.sock', 'max.sock', 'web.sock'))
    profile = SplitPayment(public, public_pin(public), current_uid, Endpoint(signer_path, current_uid),
                           Writer(max_db, Endpoint(max_path, current_uid + 1)),
                           Writer(web_db, Endpoint(web_path, current_uid + 2)))
    monkeypatch.setattr(SplitPayment, 'verify_target', lambda *_: None)

    async def apply(self, target, payload):
        return await request(Endpoint(self.writer(target).endpoint.path, current_uid), payload)

    monkeypatch.setattr(SplitPayment, 'apply', apply)
    from payment_receipts.live import LiveSettlement
    from prodamus import ProdamusPayments

    payments = ProdamusPayments(cfg)
    root = tmp_path / 'payments'
    root.mkdir(mode=0o700)

    def scope():
        return LiveSettlement(root, payments, witness, profile)

    configured = scope()
    identity = configured.registry.provision()
    await configured.web.store.install()
    for audience, path in configured.target_paths.items():
        async with aiosqlite.connect(path) as db:
            await db.execute('CREATE TABLE live_payment_scope(identity TEXT NOT NULL) STRICT')
            await db.execute('INSERT INTO live_payment_scope VALUES (?)', (identity,))
            await install_target_guard(db, identity, audience, public, profile.public_pin)
            await db.commit()
    authority = ImageAuthority(rights)
    await authority.install()
    cohort = 'restart-fixture'
    await migrate_image_rights(authority, Cutover(max_db, web_db, configured.form.merchant_id, cohort))
    assert await authority.available('max', account, 'postcard') == 1

    monkeypatch.setattr(live_runtime, 'load_profile', lambda _: profile)
    monkeypatch.setattr(live_runtime, 'live_scope', lambda *_: (payments, scope()))
    stop = asyncio.Event()
    monkeypatch.setattr(live_runtime, 'wait_for_stop', lambda: stop.wait())
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    args = SimpleNamespace(role='controller', profile=Path('fixture'), root=root, witness=witness.path,
                           config=Path('fixture'), image_register=rights, image_cohort=cohort, port=port)

    async def notice(client, body):
        signature = sign_payload(body, cfg.prodamus_secret_key)
        async with client.post(f'http://127.0.0.1:{port}/prodamus/webhook', json=body,
                               headers={'Sign': signature}) as response:
            await response.read()
            return response.status

    async def start(stack):
        task = asyncio.create_task(live_runtime.run(args))

        async def shutdown():
            stop.set()
            await task
            stop.clear()

        stack.push_async_callback(shutdown)
        for _ in range(150):
            if task.done():
                await task
                raise AssertionError('Controller stopped before listening')
            try:
                _, writer = await asyncio.open_connection('127.0.0.1', port)
                writer.close()
                await writer.wait_closed()
                return
            except OSError:
                await asyncio.sleep(.02)
        raise AssertionError('Controller did not reach readiness')

    async def during_rights_commit(self, purchase, **kwargs):
        raise RegistryUnavailable('synthetic crash boundary')

    async with AsyncExitStack() as roles, ClientSession() as client:
        for path, action in (
            (signer_path, signer_action(configured.registry, private, configured.form.merchant_id)),
            (max_path, writer_action(profile, 'max', live_hostname=configured.form.hostname)),
            (web_path, writer_action(profile, 'web', live_hostname=configured.form.hostname)),
        ):
            await roles.enter_async_context(await listen(path, current_uid, action))
        with monkeypatch.context() as outage:
            async with AsyncExitStack() as controller:
                await start(controller)
                assert await notice(client, old) == 200
                assert await authority.available('max', account, 'postcard') == 1
                outage.setattr(ImageAuthority, 'record_purchase', during_rights_commit)
                assert await notice(client, delayed) == 503
                assert (await database.get_payment_order(delayed['order_num']))['status'] == 'paid'
                assert await configured.registry.order_state(delayed['order_num']) == 'settlement_pending'
                assert await authority.available('max', account, 'postcard') == 1
        async with AsyncExitStack() as controller:
            await start(controller)
            assert await authority.available('max', account, 'postcard') == 4
            assert await configured.registry.order_state(delayed['order_num']) == 'settled'
            assert await asyncio.gather(*(notice(client, delayed) for _ in range(5))) == [200] * 5
            assert await authority.available('max', account, 'postcard') == 4
            assert (await database.get_user(account))['total_purchases'] == 2
