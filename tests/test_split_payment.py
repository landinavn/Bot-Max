"""Offline payment authority and target-process regression tests."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import os
import subprocess
import sys

import aiosqlite
import pytest

import database
from payment_identity import PaymentReference
from payment_receipts.ed25519 import public_pin
from payment_receipts.guard import PaymentAuthorizationError
from payment_receipts.registry import RegistryUnavailable
from payment_receipts.settlement import SyntheticSettlement
from payment_receipts.split import Endpoint, SplitPayment, Writer, request
from payment_receipts.witness import IndependentWitness
from prodamus import sign_payload
from test_payment_core_settlement import OWNER, max_notice, query, web_notice
from test_sales_stats import make_order
from test_payment_core_operator import recovery_values

CHILD = """
import asyncio, json, os, sys
from pathlib import Path
from payment_receipts.settlement import MERCHANT, SyntheticSettlement
from payment_receipts.split import Endpoint, SplitPayment, Writer, listen, signer_action, writer_action
from payment_receipts.witness import IndependentWitness

async def main():
    import traceback
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: traceback.print_exception(context['exception']))
    directory, private, raw, role, allowed = sys.argv[1:]
    root = Path(directory)
    public = root / 'public.pem'
    data = json.loads(raw)
    uid = os.geteuid()
    profile = SplitPayment(public, data['pin'], uid, Endpoint(root/'s', uid),
       Writer(root/'max.sqlite3', Endpoint(root/'m', uid)),
       Writer(root/'web.sqlite3', Endpoint(root/'w', uid)))
    endpoint = profile.signer if role == 'signer' else profile.writer(role).endpoint
    if role == 'signer':
        witness = IndependentWitness(root/'witness', data['witness'])
        scope = SyntheticSettlement(root/'authority', 'fixture-secret', witness=witness, split=profile)
        action = signer_action(scope.registry, Path(private), MERCHANT)
    else:
        action = writer_action(profile, role)
    async with await listen(endpoint.path, int(allowed), action):
        print('ready', flush=True)
        await asyncio.Future()

asyncio.run(main())
"""


@pytest.fixture
async def separated(tmp_path, monkeypatch):
    # Short Linux socket paths, even when pytest's node IDs are long.
    from tempfile import TemporaryDirectory
    from pathlib import Path
    import json

    with TemporaryDirectory(prefix='pcpilot-', dir='/tmp') as tmp:
        root = Path(tmp)
        private = root / 'key.pem'
        public = root / 'public.pem'
        descriptor = os.open(private, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, 'wb') as key:
            subprocess.run(['/usr/bin/openssl', 'genpkey', '-algorithm', 'ED25519'], stdout=key, check=True)
        subprocess.run(['/usr/bin/openssl', 'pkey', '-in', str(private), '-pubout', '-out', str(public)], check=True)
        uid = os.geteuid()
        profile = SplitPayment(public, public_pin(public), uid, Endpoint(root/'s', uid),
            Writer(root/'max.sqlite3', Endpoint(root/'m', uid)), Writer(root/'web.sqlite3', Endpoint(root/'w', uid)))
        from test_payment_core_operator import OPERATOR, TOKEN
        witness = IndependentWitness.provision(root/'witness', {OPERATOR: TOKEN})
        scope = await SyntheticSettlement.provision(root/'authority', 'fixture-secret', witness=witness, split=profile)
        monkeypatch.setattr(database, 'DATABASE_PATH', scope.max_path)
        async with aiosqlite.connect(scope.rights_path) as db:
            await db.execute('INSERT INTO accounts VALUES (?)', (OWNER,))
            await db.commit()
        raw = json.dumps({'pin': profile.public_pin, 'witness': witness.key_pin})
        processes = []

        async def start(role, allowed=uid):
            endpoint = profile.signer if role == 'signer' else profile.writer(role).endpoint
            endpoint.path.unlink(missing_ok=True)
            process = await asyncio.create_subprocess_exec(sys.executable, '-c', CHILD, tmp,
                str(private) if role == 'signer' else '', raw, role, str(allowed),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            processes.append(process)
            async with asyncio.timeout(8):
                line = await process.stdout.readline()
                assert line == b'ready\n', (await process.stderr.read()).decode()
            return process

        try:
            for role in ('signer', 'max', 'web'):
                await start(role)
            yield scope, profile, processes, start
        finally:
            for process in processes:
                if process.returncode is None:
                    process.terminate()
            for _, stderr in await asyncio.gather(*(process.communicate() for process in processes)):
                if stderr:
                    print(stderr.decode())


async def test_distinct_processes_require_exact_permit_and_keep_balances_separate(separated, monkeypatch):
    scope, profile, processes, _ = separated
    assert len({os.getpid(), *(process.pid for process in processes)}) == 4
    with pytest.raises(ValueError, match='separate OS users'):
        profile.check_roles()
    order = await make_order(database, 'credit', 3)
    native = max_notice(order, 'synthetic-native-receipt')
    web = await web_notice(scope)
    known = await scope.orders.lookup(native['order_num'], PaymentReference(scope.form.merchant_id, native['order_id']))
    snapshot = known.matches[0].identity.snapshot

    # A writer cannot send arbitrary commands or mint a permit for an unobserved payment.
    with pytest.raises(PaymentAuthorizationError):
        await profile.sign(PaymentReference(scope.form.merchant_id, native['order_id']),
                           'max', 'credits', native['order_id'], native['order_num'], snapshot)
    for endpoint in (profile.max.endpoint, profile.web.endpoint):
        with pytest.raises(PaymentAuthorizationError):
            await request(endpoint, {'type': 'grant', 'permit': 'ed25519:' + '0'*128})
    with pytest.raises(RegistryUnavailable):
        await request(replace(profile.signer, uid=profile.signer.uid + 1), {})

    async def deliver(notice):
        await scope.receive(notice, sign_payload(notice, scope.form.secret))

    captured = {}
    original = SplitPayment.apply

    async def record(self, audience, payload):
        captured[audience] = payload
        await original(self, audience, payload)

    monkeypatch.setattr(SplitPayment, 'apply', record)
    await asyncio.gather(deliver(native), deliver(web))
    with pytest.raises(PaymentAuthorizationError):
        await request(profile.max.endpoint, {**captured['max'], 'receipt': 'different-receipt'})
    changed = deepcopy(captured['web'])
    changed['event']['grants'][0]['quantity'] = 15
    with pytest.raises(PaymentAuthorizationError):
        await request(profile.web.endpoint, changed)
    assert await request(profile.web.endpoint, captured['web']) == 'committed'
    assert await request(profile.max.endpoint, captured['max']) == 'committed'
    await deliver(native)
    await deliver(web)
    assert (await database.get_user(order['user_id']))['balance'] == 3
    assert await scope.ledger.get_available(OWNER, 'image_credit', 'postcard') == 3
    for target in scope.target_paths.values():
        assert await query(target, 'SELECT count(*) FROM payment_target_events') == [(1,)]
        assert await query(target, 'SELECT key_path,key_pin FROM payment_write_guard') == [
            (str(profile.public_key), profile.public_pin),
        ]

    # A real permit for a settled operation is no longer issued.
    with pytest.raises(PaymentAuthorizationError):
        await profile.sign(PaymentReference(scope.form.merchant_id, native['order_id']),
                           'max', 'credits', native['order_id'], native['order_num'], snapshot)


async def test_missing_signer_leaves_pending_and_recovers_without_second_credit(separated):
    scope, profile, processes, resume = separated
    signer = processes[0]
    signer.terminate()
    await signer.communicate()
    notice = await web_notice(scope)
    with pytest.raises(RegistryUnavailable):
        await scope.receive(notice, sign_payload(notice, scope.form.secret))
    assert await scope.ledger.get_available(OWNER, 'image_credit', 'postcard') == 0
    assert await scope.registry.order_state(notice['order_num']) == 'settlement_pending'

    # The server also checks the connecting UID, independent of the client's checks.
    wrong_peer = await resume('signer', allowed=profile.controller_uid + 1)
    with pytest.raises(RegistryUnavailable):
        await request(profile.signer, {})
    wrong_peer.terminate()
    await wrong_peer.communicate()
    await resume('signer')
    await scope.recover_pending()
    assert await scope.ledger.get_available(OWNER, 'image_credit', 'postcard') == 3
    assert await query(scope.rights_path, 'SELECT count(*) FROM payment_target_events') == [(1,)]


async def test_operator_verified_recovery_reuses_the_max_writer(separated, recovery_values):
    import payment_recovery
    from payment_receipts.operator import OperatorService
    from test_payment_core_operator import OPERATOR, PENDING_NUMBER, PHOTO_ORDER, TOKEN, decision, issue
    from test_payment_core_settlement import USER

    scope, _, _, _ = separated
    with pytest.raises(payment_recovery.RecoveryUnavailable):
        await payment_recovery.claim_photo_recovery(USER, PENDING_NUMBER, 'fixture@example.invalid',
                                                   payment_authority=scope)
    operator = OperatorService(scope)
    item = await issue(operator)
    invocation = decision(scope, item, PHOTO_ORDER, amount=59000)
    await operator.decide(OPERATOR, TOKEN, **invocation)
    await operator.decide(OPERATOR, TOKEN, **invocation)
    assert (await database.get_photo_order(PHOTO_ORDER))['status'] == 'paid'
    assert await query(scope.max_path, 'SELECT bonus_credits FROM payment_recoveries') == [(1,)]
    assert await query(scope.max_path, 'SELECT count(*) FROM payment_target_events') == [(1,)]


async def test_closed_pilot_cabinet_disables_checkout_emulator_and_provider_calls(tmp_path):
    from test_web_account_data import client, error, login
    from test_web_postcard_commerce import positive_terms, ROOT
    from uuid import uuid4
    from web.fixtures.account_server import make_preview
    from auth.email_sender import FakeEmailSender

    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True,
                             sales_open=False, payment_emulator=False)
    assert type(app.state.auth.sender) is FakeEmailSender
    async with client(app) as own:
        _, headers = await login(own, app, 'new@example.test')
        await positive_terms(own, headers)
        assert not (await own.get(ROOT + '/packages')).json()['sales_open']
        error(await own.post(ROOT+'/checkout', headers=headers, json={'package': 'three',
              'idempotency_key': str(uuid4())}), 409, 'web_sales_paused')
        error(await own.post('/__account-test/payments/' + str(uuid4()), headers=headers, json={}), 404, 'not_found')
    assert await query(app.state.payment_scope.registry.path, 'SELECT count(*) FROM receipts') == [(0,)]
