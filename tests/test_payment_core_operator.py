"""Mandatory writer, independent witness, history and operator tests with synthetic data."""

import asyncio
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from unittest.mock import AsyncMock
from uuid import uuid4

import aiosqlite
from aiohttp.test_utils import TestClient, TestServer
import pytest

import database
import ded_moroz_sales
import payment_recovery
from entitlements import GrantSpec, VerifiedGrantEvent
from payment_identity import PaymentReference
from payment_receipts.guard import PaymentAuthorizationError
from payment_receipts.history import audit_history, import_history
from payment_receipts.operator import OperatorService, ReviewConflict, VerifiedEvidence, evidence_tag
from payment_receipts.settlement import SyntheticSettlement
from payment_receipts.witness import IndependentWitness
from test_payment_core_settlement import (
    NOW, OWNER, RECEIPT, SECRET, USER, balance, clock, copy_snapshot,
    deliver, make_order, max_notice, query, receipt_rows, web_balance, web_notice,
)
from webhook import create_webhook_app


OPERATOR = 'fixture1'
OTHER = 'fixture2'
TOKEN = 'synthetic-operator-credential-1'
OTHER_TOKEN = 'synthetic-operator-credential-2'
PENDING_NUMBER = 'synthetic-support-recovery'
PHOTO_ORDER = 'photo_synthetic_historical_recovery'


@pytest.fixture
async def guarded(tmp_path, monkeypatch):
    independent = IndependentWitness.provision(tmp_path / 'outside-snapshot', {OPERATOR: TOKEN, OTHER: OTHER_TOKEN})
    scope = await SyntheticSettlement.provision(tmp_path / 'snapshotted-data', SECRET, clock=clock, witness=independent)
    monkeypatch.setattr(database, 'DATABASE_PATH', scope.max_path)
    async with aiosqlite.connect(scope.rights_path) as db:
        await db.execute('INSERT INTO accounts VALUES (?)', (OWNER,))
        await db.commit()
    return scope


@pytest.fixture
async def client(guarded):
    async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=guarded))) as client:
        yield client


@pytest.fixture
def recovery_values(monkeypatch):
    monkeypatch.setattr(payment_recovery, 'RECOVERY_NUMBER', PENDING_NUMBER)
    monkeypatch.setattr(payment_recovery, 'PROVIDER_PAYMENT_ID', RECEIPT)
    monkeypatch.setattr(payment_recovery, 'PHOTO_ORDER_ID', PHOTO_ORDER)
    monkeypatch.setattr(payment_recovery, 'EMAIL_DIGEST', sha256(b'fixture@example.invalid').hexdigest())


async def issue(service):
    [item] = await service.pending(OPERATOR, TOKEN)
    return item


def proof(scope, event, order_num, *, owner=str(USER), amount=19900, outcome='paid'):
    evidence = VerifiedEvidence(event['event_key'], event['receipt'], outcome, order_num, owner, amount, 'RUB', NOW)
    return evidence, evidence_tag(scope.witness, evidence)


def decision(scope, event, order_num, **kwargs):
    evidence, tag = proof(scope, event, order_num, **kwargs)
    return {'decision_id': str(uuid4()), 'action': 'settle' if evidence.outcome == 'paid' else 'close',
            'reason': 'fixture_confirmed', 'evidence': evidence, 'tag': tag}


async def test_operator_replays_and_keeps_original_event(guarded, client):
    order = await make_order(database, 'credit', 3)
    notice = dict(max_notice(order), order_num='unknown-order')
    assert await deliver(client, notice) == 200
    service = OperatorService(guarded)
    event = await issue(service)
    invocation = decision(guarded, event, order['order_id'])
    with pytest.raises(PermissionError):
        await service.pending(OPERATOR, 'invalid')
    with pytest.raises(PermissionError):
        await service.decide(OPERATOR, TOKEN, **{**invocation, 'tag': 'a' * 64})
    with pytest.raises(ReviewConflict):
        await service.decide(OPERATOR, TOKEN, **decision(guarded, event, order['order_id'], owner='999'))
    for _ in range(2):
        await service.decide(OPERATOR, TOKEN, **invocation)
    assert await balance() == (3, 1)
    assert await service.pending(OPERATOR, TOKEN) == []
    assert await query(guarded.registry.path, 'SELECT order_num,state FROM receipts') == [('unknown-order', 'settled')]
    assert await query(guarded.registry.path, 'SELECT order_num,actor,reason FROM operator_decisions') == [
        (order['order_id'], OPERATOR, 'fixture_confirmed'),
    ]
    assert await deliver(client, max_notice(order)) == 200
    assert await balance() == (3, 1)


async def test_concurrent_operator_and_closed_unconfirmed_item(guarded, client):
    order = await make_order(database, 'credit', 3)
    assert await deliver(client, dict(max_notice(order), sum='1.00')) == 200
    service = OperatorService(guarded)
    item = await issue(service)
    assert (item['amount_kopecks'], item['currency'], item['channel']) == (100, 'RUB', 'max')
    results = await asyncio.gather(
        service.decide(OPERATOR, TOKEN, **decision(guarded, item, order['order_id'])),
        service.decide(OTHER, OTHER_TOKEN, **decision(guarded, item, order['order_id'])),
        return_exceptions=True,
    )
    assert sum(value is None for value in results) == 1
    assert sum(isinstance(value, ReviewConflict) for value in results) == 1
    assert await balance() == (3, 1)
    assert await deliver(client, dict(max_notice(order, 'uncertain-no-payment'), order_num='still-unknown')) == 200
    item = await issue(service)
    closing = decision(guarded, item, None, outcome='not_confirmed')
    await service.decide(OPERATOR, TOKEN, **closing)
    await service.decide(OPERATOR, TOKEN, **closing)
    assert await balance() == (3, 1)
    assert not await service.pending(OPERATOR, TOKEN)


async def test_mandatory_writers_require_exact_permit_and_keep_balances_separate(guarded, client):
    order = await make_order(database, 'credit', 3)
    kwargs = {'payment_order_id': order['order_id'], 'provider_payment_id': RECEIPT}
    for arguments in ({}, {'payment_permit': 'a' * 64, 'check_order': AsyncMock()}):
        with pytest.raises(PaymentAuthorizationError):
            await database.add_credits(USER, 3, **kwargs, **arguments)
    with pytest.raises(PaymentAuthorizationError):
        await database.add_credits(USER, 5)
    with pytest.raises(PaymentAuthorizationError):
        await database.increment_purchases(USER)
    with pytest.raises(PaymentAuthorizationError):
        await database.increment_counter('buy_credit_199', user_id=USER)
    with pytest.raises(PaymentAuthorizationError):
        await guarded.ledger.grant(
            VerifiedGrantEvent(OWNER, 'support', RECEIPT, NOW,
                               (GrantSpec('image_credit', 3, ('postcard',), package_ref='web-forged'),)),
            idempotency_key='fixture-unbound',
        )
    async with TestClient(TestServer(create_webhook_app(
        type('LegacyPayments', (), {'secret': SECRET, 'validate_payment': AsyncMock(return_value=(dict(order), RECEIPT))})(),
    ))) as old_worker:
        assert await deliver(old_worker, max_notice(order)) == 503
    assert await balance() == (0, 0)
    assert await web_balance(guarded) == 0
    assert await deliver(client, max_notice(order)) == 200
    assert await deliver(client, await web_notice(guarded, 'web-unique')) == 200
    assert await balance() == (3, 1)
    assert await web_balance(guarded) == 3


async def test_historical_recovery_creates_one_photo_bonus_and_sale(guarded, client, recovery_values):
    with pytest.raises(payment_recovery.RecoveryUnavailable):
        await payment_recovery.claim_photo_recovery(USER, PENDING_NUMBER, 'fixture@example.invalid',
                                                   payment_authority=guarded)
    service = OperatorService(guarded)
    item = await issue(service)
    assert item['channel'] == 'max' and item['amount_kopecks'] == 59000
    invocation = decision(guarded, item, PHOTO_ORDER, amount=59000)
    for _ in range(2):
        await service.decide(OPERATOR, TOKEN, **invocation)
    assert await balance() == (1, 1)
    assert len(await database.get_pending_photo_jobs()) == 1
    assert await query(guarded.max_path, 'SELECT bonus_credits FROM payment_recoveries') == [(1,)]
    assert (await database.get_photo_order(PHOTO_ORDER))['status'] == 'paid'
    assert await receipt_rows(guarded) == [(RECEIPT, None, 'settled')]
    assert await query(guarded.registry.path, 'SELECT channel,product FROM operator_decisions') == [('max', 'photo_recovery')]


async def test_manual_race_webhook_same_receipt(guarded, client, recovery_values):
    async def hold():
        with pytest.raises(payment_recovery.RecoveryUnavailable):
            await payment_recovery.claim_photo_recovery(USER, PENDING_NUMBER, 'fixture@example.invalid',
                                                       payment_authority=guarded)

    order = await make_order(database, 'credit', 3)
    await asyncio.gather(hold(), deliver(client, max_notice(order)))
    assert not await query(guarded.max_path, 'SELECT 1 FROM payment_recoveries')
    assert await balance() in ((0, 0), (3, 1))
    assert len(await receipt_rows(guarded)) == 1


async def test_recovery_rejects_legacy_ded_moroz_receipt(credit_db, recovery_values, monkeypatch):
    monkeypatch.setattr(ded_moroz_sales, 'enabled', lambda: True)
    monkeypatch.setattr(ded_moroz_sales, 'price_at', lambda: 99000)
    order = await ded_moroz_sales.checkout(USER)
    await ded_moroz_sales.mark_paid(order['order_id'], RECEIPT)
    with pytest.raises(payment_recovery.RecoveryUnavailable):
        await payment_recovery.claim_photo_recovery(USER, PENDING_NUMBER, 'fixture@example.invalid')
    assert await balance() == (0, 1)


async def test_receipt_collision_between_products_and_web(guarded, client):
    order = await make_order(database, 'credit', 3)
    audio = await make_order(database, 'audio', 'fun')
    assert await deliver(client, max_notice(order)) == 200
    assert await deliver(client, max_notice(audio)) == 200
    assert await deliver(client, await web_notice(guarded)) == 200
    assert await balance() == (3, 1)
    assert await web_balance(guarded) == 0
    assert (await database.get_audio_order(audio['order_id']))['status'] == 'pending'
    assert len(await query(guarded.registry.path, 'SELECT 1 FROM reconciliation_required')) == 2


async def test_target_rollback_and_paired_registry_local_rollback(guarded, client, tmp_path):
    max_data = max_notice(await make_order(database, 'credit', 3))
    web_data = await web_notice(guarded, 'web-unique')
    local_files = {'registry': guarded.registry.path, 'local': guarded.registry.checkpoint,
                   'max': guarded.max_path, 'web': guarded.rights_path}
    for name, path in local_files.items():
        copy_snapshot(path, tmp_path / (name + '-old'))
    assert await deliver(client, max_data) == 200
    assert await deliver(client, web_data) == 200
    for name, path in local_files.items():
        copy_snapshot(path, tmp_path / (name + '-latest'))
    for names in (('registry', 'local'), ('max',), ('web',)):
        for name in names:
            shutil.copyfile(tmp_path / (name + '-old'), local_files[name])
        assert await deliver(client, max_data) == 503
        for name in names:
            shutil.copyfile(tmp_path / (name + '-latest'), local_files[name])
        assert await deliver(client, max_data) == 200
    assert await balance() == (3, 1) and await web_balance(guarded) == 3


async def test_independent_checkpoint_absence_corruption_and_substitution(guarded, client, tmp_path):
    data = max_notice(await make_order(database, 'credit', 3))
    target = guarded.witness.database
    retained = tmp_path / 'retained-witness'
    target.rename(retained)
    assert await deliver(client, data) == 503 and not target.exists()
    retained.rename(target)
    with sqlite3.connect(target) as db:
        payload = db.execute('SELECT payload FROM checkpoint').fetchone()[0]
        db.execute("UPDATE checkpoint SET payload='{}'")
    assert await deliver(client, data) == 503
    with sqlite3.connect(target) as db:
        db.execute('UPDATE checkpoint SET payload=?', (payload,))
    other = IndependentWitness.provision(tmp_path / 'unrelated', {})
    restarted = SyntheticSettlement(guarded.root, SECRET, clock=clock, witness=other)
    async with TestClient(TestServer(create_webhook_app(None, synthetic_settlement=restarted))) as invalid:
        assert await deliver(invalid, data) == 503
    assert await balance() == (0, 0)
    assert await deliver(client, data) == 200


async def seed_historical(scope, suffix, receipt):
    # Represent a pre-registry sale on a fresh synthetic fixture; no legacy writer is enabled.
    order = await make_order(database, 'credit', 3, suffix=suffix)
    async with aiosqlite.connect(scope.max_path) as db:
        await db.execute("UPDATE payment_orders SET status='paid',paid_at='2026-01-01',provider_payment_id=? WHERE order_id=?",
                         (receipt, order['order_id']))
        await db.execute("""INSERT INTO users(user_id,balance,total_purchases) VALUES (?,3,1)
                         ON CONFLICT(user_id) DO UPDATE SET balance=balance+3,total_purchases=total_purchases+1""", (USER,))
        await db.commit()
    evidence = VerifiedEvidence('synthetic-history-' + suffix, receipt, 'historical_paid',
                                order['order_id'], str(USER), 19900, 'RUB', NOW)
    return evidence, evidence_tag(scope.witness, evidence)


async def test_history_is_read_only_and_import_does_not_regrant(guarded, client):
    historical = await seed_historical(guarded, 'history1', RECEIPT)
    data_before = guarded.max_path.read_bytes()
    findings = await audit_history(guarded.max_path)
    assert [finding.categories for finding in findings] == [('unique_paid',)]
    assert guarded.max_path.read_bytes() == data_before
    assert await import_history(guarded, OPERATOR, TOKEN, [historical]) == 1
    assert await import_history(guarded, OPERATOR, TOKEN, [historical]) == 0
    order = await database.get_payment_order(historical[0].order_num)
    assert await deliver(client, max_notice(order)) == 200
    assert await balance() == (3, 1)
    assert guarded.max_path.read_bytes() == data_before
    assert await receipt_rows(guarded) == [(RECEIPT, 'max', 'settled')]


async def test_ambiguous_historical_order_cannot_import(guarded):
    historical = await seed_historical(guarded, 'ambiguous', RECEIPT)
    async with aiosqlite.connect(guarded.max_path) as db:
        await db.execute('UPDATE payment_orders SET user_id=0 WHERE order_id=?', (historical[0].order_num,))
        await db.commit()
    findings = await audit_history(guarded.max_path)
    assert len(findings) == 1 and 'unverified_owner' in findings[0].categories
    assert await import_history(guarded, OPERATOR, TOKEN, [historical]) == 0
    assert not await receipt_rows(guarded)
    assert await query(guarded.registry.path, 'SELECT reason FROM reconciliation_required') == [
        ('historical_unverified_owner',),
    ]
    assert await balance() == (3, 1)


async def test_history_groups_recovery_and_classifies_collisions(guarded, recovery_values):
    # A historically fulfilled recovery is represented by its two real native rows.
    async with aiosqlite.connect(guarded.max_path) as db:
        await db.execute('INSERT INTO users(user_id,balance,total_purchases) VALUES (?,1,1)', (USER,))
        await db.execute("""INSERT INTO photo_orders(order_id,user_id,tariff,amount_kopecks,product_name,
                         status,provider_payment_id,paid_at,generation_status)
                         VALUES (?, ?,590,59000,?,'paid',?,'2026-01-01','queued')""",
                         (PHOTO_ORDER, USER, database.PHOTO_TARIFFS[590][1], RECEIPT))
        await db.execute("""INSERT INTO payment_recoveries(provider_payment_id,order_number,user_id,photo_order_id,
                         bonus_credits) VALUES (?,?,?,?,1)""", (RECEIPT, PENDING_NUMBER, USER, PHOTO_ORDER))
        await db.commit()
    findings = await audit_history(guarded.max_path)
    assert len(findings) == 1 and {'manual_recovery', 'unique_paid'} <= set(findings[0].categories)
    historical = await seed_historical(guarded, 'conflicting', RECEIPT)
    findings = await audit_history(guarded.max_path)
    assert len(findings) == 2 and all('receipt_in_multiple_products' in finding.categories for finding in findings)
    assert await import_history(guarded, OPERATOR, TOKEN, [historical]) == 0


CHILD = """
import asyncio
import json
import os
from pathlib import Path
import sys
import database
from payment_receipts.history import import_history
from payment_receipts.operator import OperatorService, VerifiedEvidence
from payment_receipts.registry import ReceiptRegistry
from payment_receipts.settlement import SyntheticSettlement
from payment_receipts.witness import IndependentWitness
from prodamus import sign_payload

root, outside, pin, payload, mode = sys.argv[1:]
data = json.loads(Path(payload).read_text())
secret = 'synthetic-prodamus-key'
scope = SyntheticSettlement(Path(root), secret, clock=lambda: 1795000040,
                            witness=IndependentWitness(Path(outside), pin))

async def main():
    if mode == 'history':
        original = scope.registry.accept
        async def fail(observation):
            await original(observation)
            os._exit(73)
        scope.registry.accept = fail
        await import_history(scope, 'fixture1', 'synthetic-operator-credential-1',
                             [(VerifiedEvidence(**entry), tag) for entry, tag in data])
    elif mode == 'operator':
        original = database.increment_purchases
        async def fail(*args, **kwargs):
            await original(*args, **kwargs)
            os._exit(73)
        database.increment_purchases = fail
        data['evidence'] = VerifiedEvidence(**data['evidence'])
        await OperatorService(scope).decide('fixture1', 'synthetic-operator-credential-1', **data)
    elif mode == 'between_checkpoints':
        original = ReceiptRegistry._transaction
        def fail(self, action):
            result = original(self, action)
            if result == 'received':
                os._exit(73)
            return result
        ReceiptRegistry._transaction = fail
        await scope.receive(data, sign_payload(data, secret))
    else:
        await scope.receive(data, sign_payload(data, secret))

asyncio.run(main())
"""


async def subprocess_operation(scope, tmp_path, payload, mode):
    path = tmp_path / 'fixture-operation.json'
    path.write_text(json.dumps(payload))
    child = await asyncio.create_subprocess_exec(
        sys.executable, '-c', CHILD, str(scope.root), str(scope.witness.path), scope.witness.key_pin, str(path), mode,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=Path(__file__).resolve().parent.parent,
    )
    try:
        _, error = await child.communicate()
        assert child.returncode == 73, error.decode()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def test_interrupted_history_import_resumes_idempotently(guarded, tmp_path):
    attestations = [await seed_historical(guarded, 'history1', RECEIPT),
                    await seed_historical(guarded, 'history2', 'second-historical')]
    await subprocess_operation(guarded, tmp_path, [(asdict(evidence), tag) for evidence, tag in attestations], 'history')
    assert len(await receipt_rows(guarded)) == 1
    assert await import_history(guarded, OPERATOR, TOKEN, attestations) == 1
    assert await import_history(guarded, OPERATOR, TOKEN, attestations) == 0
    assert await balance() == (6, 2)


async def test_operator_crash_during_native_transaction(guarded, client, tmp_path):
    order = await make_order(database, 'credit', 3)
    assert await deliver(client, dict(max_notice(order), sum='1.00')) == 200
    service = OperatorService(guarded)
    item = await issue(service)
    invocation = decision(guarded, item, order['order_id'])
    await subprocess_operation(guarded, tmp_path, {**invocation, 'evidence': asdict(invocation['evidence'])}, 'operator')
    assert await balance() == (0, 0)
    assert await receipt_rows(guarded) == [(RECEIPT, 'max', 'settlement_pending')]
    await service.decide(OPERATOR, TOKEN, **invocation)
    assert await balance() == (3, 1)
    assert await query(guarded.registry.path, 'SELECT COUNT(*) FROM operator_decisions') == [(1,)]


async def test_crash_between_registry_commit_and_witness_publication(guarded, tmp_path, client):
    notice = max_notice(await make_order(database, 'credit', 3))
    await subprocess_operation(guarded, tmp_path, notice, 'between_checkpoints')
    assert await receipt_rows(guarded) == [(RECEIPT, 'max', 'received')]
    assert await balance() == (0, 0)
    assert await deliver(client, notice) == 200
    assert await balance() == (3, 1)


async def test_stale_independent_database_is_detected_by_publication_seal(guarded, client, tmp_path):
    data = max_notice(await make_order(database, 'credit', 3))
    previous, current = tmp_path / 'old-external.sqlite', tmp_path / 'current-external.sqlite'
    witness = guarded.witness.database
    copy_snapshot(witness, previous)
    assert await deliver(client, data) == 200
    copy_snapshot(witness, current)
    shutil.copyfile(previous, witness)
    assert await deliver(client, data) == 503
    shutil.copyfile(current, witness)
    assert await deliver(client, data) == 200
    assert await balance() == (3, 1)


@pytest.mark.parametrize(('kind', 'plan', 'writer', 'table'), [
    ('photo', 590, database.mark_photo_paid, 'photo_orders'),
    ('audio', 'fun', database.mark_audio_paid, 'audio_orders'),
    ('musical', 'upsell', database.mark_musical_paid, 'musical_orders'),
    ('cartoon', 'short', database.mark_cartoon_paid, 'cartoon_orders'),
    ('animation', 'three', database.mark_animation_paid, 'animation_orders'),
    ('ded_moroz', 'family', ded_moroz_sales.mark_paid, 'ded_moroz_payments'),
])
async def test_every_native_family_rejects_unbound_writer(guarded, client, monkeypatch, kind, plan, writer, table):
    if kind == 'animation':
        order = await database.create_animation_order(USER, plan)
    elif kind == 'ded_moroz':
        monkeypatch.setattr(ded_moroz_sales, 'enabled', lambda: True)
        monkeypatch.setattr(ded_moroz_sales, 'family_price_at', lambda: 149000)
        order = await ded_moroz_sales.checkout(USER, variant=plan, children_count=3)
    else:
        order = await make_order(database, kind, plan)
    with pytest.raises(PaymentAuthorizationError):
        await writer(order['order_id'], RECEIPT, payment_permit='0' * 64, check_order=AsyncMock())
    assert await deliver(client, max_notice(order)) == 200
    assert await deliver(client, max_notice(order)) == 200
    assert await balance() == (0, 1)
    assert await query(guarded.max_path, f'SELECT status,provider_payment_id FROM {table} WHERE order_id=?',
                       (order['order_id'],)) == [('paid', RECEIPT)]
    assert await query(guarded.max_path, 'SELECT count(*) FROM payment_target_events') == [(1,)]


async def test_operator_verified_web_payment_uses_the_canonical_attempt(guarded, client, monkeypatch):
    monkeypatch.setattr(guarded.web.transport, 'respond', AsyncMock(side_effect=TimeoutError))
    notice = await web_notice(guarded)
    assert await deliver(client, notice) == 200
    service = OperatorService(guarded)
    item = await issue(service)
    assert item['reason'] == 'web_entitlement_unverified'
    assert await web_balance(guarded) == 0
    invocation = decision(guarded, item, notice['order_num'], owner=OWNER)
    await service.decide(OPERATOR, TOKEN, **invocation)
    await service.decide(OPERATOR, TOKEN, **invocation)
    assert await web_balance(guarded) == 3
    assert await balance() == (0, 0)
    assert await query(guarded.rights_path, 'SELECT count(*) FROM payment_target_events') == [(1,)]


async def test_imported_history_detects_an_older_native_target_without_new_grants(guarded, client, tmp_path):
    old, latest = tmp_path / 'old-native.sqlite', tmp_path / 'latest-native.sqlite'
    copy_snapshot(guarded.max_path, old)
    proof_pair = await seed_historical(guarded, 'history-restore', RECEIPT)
    assert await import_history(guarded, OPERATOR, TOKEN, [proof_pair]) == 1
    assert await query(guarded.max_path, 'SELECT count(*) FROM payment_target_events') == [(0,)]
    saved = await database.get_payment_order(proof_pair[0].order_num)
    notice = max_notice(saved)
    copy_snapshot(guarded.max_path, latest)
    shutil.copyfile(old, guarded.max_path)
    assert await deliver(client, notice) == 503
    shutil.copyfile(latest, guarded.max_path)
    assert await deliver(client, notice) == 200
    assert await balance() == (3, 1)


async def test_native_paid_without_timestamp_stays_in_review(guarded, client):
    historical = await seed_historical(guarded, 'history-without-date', RECEIPT)
    order_num = historical[0].order_num
    async with aiosqlite.connect(guarded.max_path) as db:
        await db.execute('UPDATE payment_orders SET paid_at=NULL WHERE order_id=?', (order_num,))
        await db.commit()
    assert await deliver(client, max_notice(await database.get_payment_order(order_num))) == 200
    assert await receipt_rows(guarded) == [(RECEIPT, 'max', 'reconciliation_required')]
    other = await make_order(database, 'credit', 3)
    assert await deliver(client, max_notice(other, 'separate-safe-payment')) == 200
    assert await balance() == (6, 2)
