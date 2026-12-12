from dataclasses import replace
from hashlib import file_digest
import json
import os
import subprocess

import pytest

import database
from accounts.migrations import migrate
from accounts.storage import connect
from entitlements.repository import one
from payment_receipts.ed25519 import public_pin
from payment_receipts.live_provision import bind_target, prepare_authority
from payment_receipts.live_runtime import live_scope
from payment_receipts.registry import RegistryUnavailable
from payment_receipts.split import Endpoint, SplitPayment, Writer
from payment_receipts.witness import IndependentWitness


async def test_offline_pinned_split_targets_preserve_history_and_reject_wrong_snapshot(tmp_path, monkeypatch):
    maximum, web = tmp_path / 'max.sqlite3', tmp_path / 'web.sqlite3'
    for path in (maximum, web):
        path.touch(mode=0o600)
    await database.init_db(database_path=maximum)
    await migrate(web)
    async with connect(maximum, 5) as db:
        await db.execute("INSERT INTO users(user_id,balance,free_trial_used) VALUES(42,3,1)")
        await db.execute("""INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name,
            status,provider_payment_id,paid_at) VALUES ('before',42,3,19900,'test','paid','signed-in-past','2026-11-01')""")
        await db.commit()
    with maximum.open('rb') as original:
        max_sha = file_digest(original, 'sha256').hexdigest()
    with web.open('rb') as original:
        web_sha = file_digest(original, 'sha256').hexdigest()
    witness = IndependentWitness.provision(tmp_path / 'independent', {})
    config = tmp_path / 'form.json'
    config.write_text(json.dumps(dict(prodamus_domain='fixture.payform.ru', prodamus_secret_key='synthetic-key',
        prodamus_return_url='https://max.ru/example_bot', prodamus_webhook_url='https://app.wish-bot.ru/prodamus/webhook',
        bot_link='https://max.ru/example_bot', witness_pin=witness.key_pin)))
    config.chmod(0o600)
    key, public = tmp_path / 'permit.pem', tmp_path / 'verify.pub'
    subprocess.run(['/usr/bin/openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(key)], check=True)
    subprocess.run(['/usr/bin/openssl', 'pkey', '-in', str(key), '-pubout', '-out', str(public)], check=True)
    uid = os.getuid()
    profile = SplitPayment(public, public_pin(public), uid, Endpoint(tmp_path/'signer', uid),
        Writer(maximum, Endpoint(tmp_path/'max-socket', uid+1)), Writer(web, Endpoint(tmp_path/'web-socket', uid+2)))
    # Tests run with one UID. Use distinct configured roles and an explicit
    # fixture exception for ownership; subprocess isolation belongs to deployment.
    monkeypatch.setattr(SplitPayment, 'verify_target', lambda self, audience: None)
    root = tmp_path / 'receipts'
    identity = await prepare_authority(root, witness.path, profile, config)
    max_writer = replace(profile, max=replace(profile.max, endpoint=replace(profile.max.endpoint, uid=uid)))
    web_writer = replace(profile, web=replace(profile.web, endpoint=replace(profile.web.endpoint, uid=uid)))
    with pytest.raises(RegistryUnavailable):
        await bind_target(max_writer, 'max', identity, '0' * 64)
    assert not (tmp_path / 'max.sqlite3.mandatory').exists()
    await bind_target(max_writer, 'max', identity, max_sha)
    await bind_target(max_writer, 'max', identity, max_sha)
    await bind_target(web_writer, 'web', identity, web_sha)
    _, scope = live_scope(root, witness.path, profile, config)
    assert await scope._verify_scope() == identity
    async with connect(maximum, 5, readonly=True) as db:
        assert await one(db, 'SELECT balance,free_trial_used FROM users WHERE user_id=42') == {
            'balance': 3, 'free_trial_used': 1,
        }
        assert await one(db, 'SELECT status,provider_payment_id FROM payment_orders WHERE order_id=?', ('before',)) == {
            'status': 'paid', 'provider_payment_id': 'signed-in-past',
        }
