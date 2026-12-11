import json
import sqlite3
import time
from uuid import uuid4

import pytest

from accounts import AccountRepository
from accounts.migrations import migrate
from accounts.storage import connect
from account_linking import disconnection_retention, privacy_review, subject_execution as execution
from account_linking.retention_fence import Databases, fenced
from entitlements.image_authority import ImageAuthority
from entitlements.trial_privacy_control import restrict
from max_subject_requests import decide, install, permits, queue_condition
from payment_receipts.registry import ReceiptRegistry


def stamp(char):
    return char * 64


@pytest.fixture
async def retention_databases(tmp_path):
    import database
    import ded_moroz
    import ded_moroz_sales

    native = tmp_path / 'native.sqlite'
    await database.init_db(database_path=native)
    native.chmod(0o600)
    await install(native)
    async with connect(native, 10) as db:
        await ded_moroz.init_tables(db)
        await ded_moroz_sales.init_tables(db)
        await db.commit()
    receipt_root = tmp_path / 'receipts'
    receipt_root.mkdir()
    registry = ReceiptRegistry(receipt_root)
    registry.provision()
    rights = tmp_path / 'rights.sqlite'
    rights.touch(mode=0o600)
    await ImageAuthority(rights).install()
    web = tmp_path / 'web.sqlite'
    web.touch(mode=0o600)
    await migrate(web)
    return Databases(registry.path, rights, native, web)


def clearance(tmp_path, operation, reviewed_at):
    path = tmp_path / 'clearance'
    path.write_text(json.dumps({'reviewed_at': reviewed_at, 'operations': {operation: stamp('c')}}))
    path.chmod(0o600)
    return path


async def eligible_link(path, *, same_account=False):
    owner = (await AccountRepository(path).create_account()).id
    key = str(uuid4())
    async with connect(path, 10) as db:
        await db.execute("""INSERT INTO account_link_operations
        (operation_id,account_id,created_at,expires_at,max_user_id,max_claimed_at,max_confirmed_at,completed_at,state)
        VALUES(?,?,1,10,42,2,3,4,'completed')""", (key, owner))
        await db.execute('INSERT INTO account_link_endings VALUES(?,?,?)', (key, key, 8))
        await db.execute("INSERT INTO account_link_evidence VALUES(?,?,?,?,?,'web','accept')",
                         (key, str(uuid4()), 'version', stamp('a'), 4))
        if same_account:
            await db.execute("""INSERT INTO account_link_operations
                (operation_id,account_id,created_at,expires_at,max_user_id,max_claimed_at,max_confirmed_at,completed_at,state)
                VALUES(?,?,20,29,42,21,22,23,'completed')""", (str(uuid4()), owner))
        await db.commit()
    return owner, key


async def test_max_restriction_is_persistent_and_order_exception_is_exact(tmp_path):
    path = tmp_path / 'native.sqlite'
    path.touch()
    await install(path)
    await decide(path, 'restrict', 42, 'case', 'restrict', stamp('a'))
    await decide(path, 'restrict', 42, 'case', 'restrict', stamp('a'))
    assert not await permits(42, path=path)
    assert await permits(43, path=path)
    await decide(path, 'allow', 42, 'case', 'allow_order', stamp('b'), operation='song:old')
    assert not await permits(42, operation='song:new', path=path)
    assert await permits(42, operation='song:old', path=path)
    async with connect(path, 10) as db:
        await db.execute("CREATE TABLE queued(user_id INTEGER, order_id TEXT)")
        await db.executemany("INSERT INTO queued VALUES(?,?)", [(42,'new'),(42,'old'),(43,'new')])
        guard = await queue_condition(db, 'queued.user_id', "'song:' || queued.order_id")
        async with db.execute(f'SELECT user_id,order_id FROM queued WHERE {guard} ORDER BY user_id') as cursor:
            assert [tuple(row) for row in await cursor.fetchall()] == [(42,'old'), (43,'new')]
    await decide(path, 'release', 42, 'case', 'release', stamp('c'))
    await decide(path, 'new-case', 42, 'case-two', 'restrict', stamp('d'))
    assert not await permits(42, operation='song:old', path=path)


async def test_request_separates_external_request_evidence_and_completion(tmp_path):
    path = tmp_path / 'web.sqlite'
    path.touch()
    await migrate(path)
    owner = (await AccountRepository(path).create_account()).id
    case = 'privacy-test'
    await privacy_review.register(path, case, owner, 'delete')
    await privacy_review.advance(path, case, 'verified', stamp('1'))
    await privacy_review.advance(path, case, 'restricted', stamp('2'))
    now = int(time.time())
    items = [
        {'ref':'auth','kind':'web_auth','binding':'account-auth-artifacts','basis':stamp('3')},
        {'ref':'mail','kind':'external','binding':'case-at-provider','basis':stamp('4')},
        {'ref':'money','kind':'retain','binding':'receipts','basis':stamp('5')},
    ]
    await execution.plan(path, case, now+60, now+120, stamp('6'), None, items)
    with pytest.raises(ValueError):
        await execution.approve(path, case, stamp('7'))
    await execution.plan(path, case, now+60, now+120, stamp('6'), stamp('8'), items)
    await execution.approve(path, case, stamp('7'))
    await execution.outcome(path, case, 'mail', 'requested', stamp('a'))
    assert (await execution.status(path, case))['state'] == 'waiting_external'
    with pytest.raises(ValueError):
        await execution.complete(path, case)
    with pytest.raises(ValueError):
        await execution.outcome(path, case, 'mail', 'verified', stamp('a'))
    await execution.outcome(path, case, 'mail', 'verified', stamp('b'))
    await execution.outcome(path, case, 'auth', 'verified', stamp('c'))
    await execution.outcome(path, case, 'money', 'retained', stamp('d'))
    result = await execution.complete(path, case)
    assert result['state'] == 'execution_completed'
    assert len(result['completion_sha256']) == 64
    assert (await execution.complete(path, case))['completion_sha256'] == result['completion_sha256']
    assert (await execution.act(path, case))['sha256'] == result['completion_sha256']
    assert (await execution.complete(path, case, close=True))['state'] == 'closed'


async def test_disconnection_minimization_preserves_evidence_and_active_operation(retention_databases, tmp_path):
    dbs = retention_databases
    _, ended = await eligible_link(dbs.web, same_account=True)
    moment = 30*86400 + 8
    clear = clearance(tmp_path, ended, moment)
    assert await disconnection_retention.sweep(dbs.web, 1, now=90000) == {'eligible':1,'applied':0}
    assert (await disconnection_retention.apply_one(dbs, ended, clear, clock=lambda: moment))['state'] == 'applied'
    async with connect(dbs.web, 10) as db:
        async with db.execute('SELECT max_user_id FROM account_link_operations ORDER BY completed_at') as cursor:
            assert [row[0] for row in await cursor.fetchall()] == [None,42]
        async with db.execute('SELECT count(*) FROM account_link_evidence') as cursor:
            assert (await cursor.fetchone())[0] == 1

async def test_max_only_case_and_profile_minimization_leave_financial_state(tmp_path):
    native = tmp_path / 'native.sqlite'
    web = tmp_path / 'web.sqlite'
    native.touch()
    web.touch()
    await migrate(web)
    await install(native)
    async with connect(native, 10) as db:
        await db.execute("""CREATE TABLE users(user_id INTEGER PRIMARY KEY,
            balance INTEGER,free_trial_used INTEGER,is_active INTEGER,last_active_at TEXT)""")
        await db.execute("INSERT INTO users VALUES(42,3,1,1,'fixture')")
        await db.commit()
    assert (await execution.register_max(web,native,'max-case',42,'delete',stamp('a')))['state'] == 'received'
    await decide(native,'restrict',42,'max-case','restrict',stamp('b'))
    await decide(native,'minimize',42,'max-case','minimize_activity',stamp('c'))
    async with connect(native, 10, readonly=True) as db:
        async with db.execute('SELECT balance,free_trial_used,is_active,last_active_at FROM users') as cursor:
            assert tuple(await cursor.fetchone()) == (3,1,0,None)
    assert (await execution.status(web,'max-case'))['state'] == 'waiting_identity'

async def test_scheduled_ended_link_requires_fresh_clearance_and_rechecks_web_holds(retention_databases, tmp_path):
    dbs = retention_databases
    owner, key = await eligible_link(dbs.web)
    moment = 30*86400 + 8
    clear = clearance(tmp_path, key, moment)
    for time in (moment-1, moment+3600):
        result = await disconnection_retention.apply_one(dbs, key, clear, clock=lambda: time)
        assert result == {'state':'held','reason':'clearance_missing_or_expired'}
    await privacy_review.register(dbs.web,'test-hold',owner,'restrict')
    assert (await disconnection_retention.apply_one(dbs, key, clear, clock=lambda: moment))['reason'] == 'link_ineligible'
    async with connect(dbs.web,10) as db:
        await db.execute("UPDATE account_privacy_cases SET state='closed' WHERE id='test-hold'")
        await db.commit()
    for expected in ['applied', 'already_applied']:
        assert (await disconnection_retention.apply_one(dbs, key, clear, clock=lambda: moment))['state'] == expected


async def test_payment_writer_cannot_write_after_review_and_can_retry(retention_databases, tmp_path, monkeypatch):
    from account_linking.retention_fence import pending

    dbs = retention_databases
    _, key = await eligible_link(dbs.web)
    moment = 30*86400 + 8
    clear = clearance(tmp_path, key, moment)
    sql = """INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name)
             VALUES('invoice',42,1,1,'synthetic')"""

    async def racing_writer(*args):
        assert await pending(*args) is None
        for path in (dbs.receipts, dbs.rights, dbs.web):
            with sqlite3.connect(path, timeout=0) as writer:
                with pytest.raises(sqlite3.OperationalError, match='locked'):
                    writer.execute('BEGIN IMMEDIATE')
        with sqlite3.connect(dbs.max, timeout=0) as writer:
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                writer.execute(sql)
        return None

    with monkeypatch.context() as patch:
        patch.setattr(disconnection_retention, 'pending', racing_writer)
        assert (await disconnection_retention.apply_one(dbs, key, clear, clock=lambda: moment))['state'] == 'applied'
    with sqlite3.connect(dbs.max, timeout=0) as writer:
        writer.execute(sql)
    _, second = await eligible_link(dbs.web)
    clear = clearance(tmp_path, second, moment)
    assert (await disconnection_retention.apply_one(dbs, second, clear, clock=lambda: moment))['reason'] == 'max_invoice'


async def test_fence_releases_all_partial_locks_and_aborts_uncommitted_update(retention_databases):
    dbs = retention_databases
    with sqlite3.connect(dbs.web, timeout=0) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        from accounts.errors import AccountStoreBusy

        with pytest.raises(AccountStoreBusy):
            async with fenced(dbs):
                pytest.fail('A competing writer must prevent the operation')
        for path in (dbs.receipts, dbs.rights, dbs.max):
            with sqlite3.connect(path, timeout=0) as writer:
                writer.execute('BEGIN IMMEDIATE')
    with pytest.raises(RuntimeError, match='interrupted'):
        async with fenced(dbs) as sources:
            await sources['web'].execute("CREATE TABLE roll_back(value)")
            raise RuntimeError('interrupted')
    with sqlite3.connect(dbs.web, timeout=0) as writer:
        assert writer.execute("SELECT name FROM sqlite_schema WHERE name='roll_back'").fetchone() is None


async def test_terminated_web_trial_is_restricted_and_paid_rights_stay(retention_databases):
    from entitlements.image_authority import VerifiedImagePurchase
    from entitlements.errors import Conflict

    dbs = retention_databases
    owner = (await AccountRepository(dbs.web).create_account()).id
    wallet = ImageAuthority(dbs.rights)
    assert await wallet.trial('web', owner, claim=True)
    await wallet.record_purchase(VerifiedImagePurchase('web', owner, stamp('e'), 'invoice', 4, 500))
    async with connect(dbs.web, 10) as db:
        await db.execute("INSERT INTO account_privacy_cases VALUES('case',?,'delete','restricted',1)", (owner,))
        await db.execute("INSERT INTO account_link_restrictions VALUES(?,'case',1)", (owner,))
        await db.execute("""INSERT INTO account_subject_plans(case_id,review_due,execute_due,approved_at,approval_sha256)
            VALUES('case',20,30,1,?)""", (stamp('b'),))
        await db.commit()
    result = await restrict(dbs,'case','web',owner,stamp('f'),stamp('a'),'financial_evidence',100,clock=lambda:2)
    assert result == {'state':'processing_restricted','identifiers_destroyed':False}
    assert not await wallet.trial('web', owner, claim=True)
    assert await wallet.available('web', owner, 'postcard') == 4
    with pytest.raises(Conflict, match='terminated'):
        await wallet.link(owner,42,'link')
    assert (await restrict(dbs,'case','web',owner,stamp('f'),stamp('a'),'financial_evidence',
                           100,clock=lambda:3))['state'] == 'already_restricted'
    with sqlite3.connect(dbs.rights) as db:
        assert db.execute('SELECT count(*) FROM image_purchases').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM image_trials').fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM image_changes WHERE action='trial_claimed'").fetchone()[0] == 1


async def test_trial_review_does_not_change_wallet_history(tmp_path):
    from entitlements.image_authority import ImageAuthority
    from entitlements.trial_privacy_review import inspect

    path = tmp_path/'wallet.sqlite'
    path.touch()
    wallet = ImageAuthority(path)
    await wallet.install()
    assert await wallet.trial('max',42,claim=True)
    before = path.read_bytes()
    result = await inspect(path,'max',42)
    assert result['counts']['trial_markers']==1 and result['counts']['journal_references']==1
    assert result['identifiers_destroyed'] is False
    assert path.read_bytes()==before


async def test_killed_writer_leaves_link_for_safe_retry(retention_databases, tmp_path):
    import asyncio
    import sys

    dbs = retention_databases
    _, key = await eligible_link(dbs.web)
    moment = 30*86400 + 8
    clear = clearance(tmp_path, key, moment)
    worker = await asyncio.create_subprocess_exec(
        sys.executable, '-c', '''
import sqlite3, sys, time
db = sqlite3.connect(sys.argv[1])
db.execute('BEGIN IMMEDIATE')
db.execute("UPDATE account_link_operations SET max_user_id=NULL WHERE operation_id=?", (sys.argv[2],))
print('locked', flush=True)
time.sleep(30)
''', str(dbs.web), key, stdout=asyncio.subprocess.PIPE)
    try:
        assert await asyncio.wait_for(worker.stdout.readline(), 5) == b'locked\n'
    finally:
        if worker.returncode is None:
            worker.kill()
        await worker.wait()
    assert await disconnection_retention.sweep(dbs.web, 30, now=moment) == {'eligible':1,'applied':0}
    assert (await disconnection_retention.apply_one(dbs, key, clear, clock=lambda: moment))['state'] == 'applied'


async def test_restriction_upgrade_preserves_existing_journal(retention_databases):
    path = retention_databases.rights
    wallet = ImageAuthority(path)
    assert await wallet.trial('max', 42, claim=True)
    with sqlite3.connect(path) as db:
        db.execute('DROP TABLE image_trial_restrictions')
        before = db.execute('SELECT * FROM image_changes').fetchall()
    await wallet.install()
    await wallet.install()
    assert not await wallet.trial('max', 42, claim=True)
    with sqlite3.connect(path) as db:
        assert before == db.execute('SELECT * FROM image_changes').fetchall()
        assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]


async def test_terminal_invoice_still_holds_minimization(retention_databases, tmp_path):
    dbs = retention_databases
    _, key = await eligible_link(dbs.web)
    moment = 30*86400 + 8
    clear = clearance(tmp_path, key, moment)
    with sqlite3.connect(dbs.max) as db:
        db.execute("""INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name,status)
                      VALUES('paid',42,1,1,'synthetic','paid')""")
    result = await disconnection_retention.apply_one(dbs, key, clear, clock=lambda: moment)
    assert result == {'state':'held','reason':'external_obligation_exposure'}


async def test_erase_web_trial_recovers_each_phase_and_preserves_unrelated_finance(retention_databases, tmp_path):
    from datetime import datetime, timezone

    from accounts import VerifiedIdentity
    from entitlements.image_authority import VerifiedImagePurchase
    from entitlements.trial_erasure import _step, erase

    dbs = retention_databases
    email = 'closed@example.test'
    repository = AccountRepository(dbs.web)
    owner = (await repository.create_account_with_verified_email(email, verification=VerifiedIdentity(
        'email', email, datetime.now(timezone.utc)))).id
    other = (await repository.create_account()).id
    wallet = ImageAuthority(dbs.rights)
    assert await wallet.trial('web', owner, claim=True)
    await wallet.record_purchase(VerifiedImagePurchase('web', other, stamp('e'), 'other-invoice', 4, 500))
    async with connect(dbs.web, 10) as db:
        await db.execute("INSERT INTO account_privacy_cases VALUES('erase',?,'delete','restricted',1)", (owner,))
        await db.execute("INSERT INTO account_link_restrictions VALUES(?,'erase',1)", (owner,))
        await db.execute("""INSERT INTO account_subject_plans(case_id,review_due,execute_due,approved_at,approval_sha256)
            VALUES('erase',20,30,1,?)""", (stamp('b'),))
        await db.execute("""INSERT INTO account_subject_actions
            VALUES('erase','auth','web_auth','account-auth-artifacts',?,'verified',?,2)""",
            (stamp('c'), stamp('d')))
        await db.commit()
    # Copy a consistent pre-erasure snapshot using the real SQLite backup API.
    backups = [tmp_path/'backup-web', tmp_path/'backup-rights']
    for source, target in zip((dbs.web, dbs.rights), backups, strict=True):
        with sqlite3.connect(source) as source_db, sqlite3.connect(target) as copy:
            source_db.backup(copy)
        target.chmod(0o600)
    op = str(uuid4())
    args = ('erase', owner, op, stamp('b'), stamp('e'))
    assert await _step(dbs, *args) == 'wallet_done'
    assert not await wallet.trial('web', owner, claim=True)
    assert await _step(dbs, *args) == 'login_done'
    assert not await wallet.trial('web', owner, claim=True)
    result = {'state':'completed','identifiers_destroyed':False,'online_web_login_and_trial_removed':True}
    assert await erase(dbs, *args) == result
    assert await erase(dbs, *args) == result
    async with connect(dbs.rights, 5, readonly=True) as db:
        for query in ("SELECT count(*) FROM image_changes WHERE member=? OR subject=?",
                      "SELECT count(*) FROM image_lots WHERE member=? OR id='trial:'||?"):
            async with db.execute(query, ('web:'+owner,)*2) as cursor:
                assert (await cursor.fetchone())[0] == 0
    assert await wallet.available('web', other, 'postcard') == 4
    with sqlite3.connect(dbs.rights) as db:
        with pytest.raises(sqlite3.IntegrityError, match='image_history_immutable'):
            db.execute("DELETE FROM image_lots")
    restored = Databases(dbs.receipts, backups[1], dbs.max, backups[0])
    assert await erase(restored, *args) == result
    other_login = (await repository.create_account_with_verified_email(email, verification=VerifiedIdentity(
        'email', email, datetime.now(timezone.utc)))).id
    assert other_login != owner and await wallet.trial('web', other_login, claim=True)
