import time
from uuid import uuid4

import pytest

from accounts import AccountRepository
from accounts.migrations import migrate
from accounts.storage import connect
from account_linking import disconnection_retention, privacy_review, subject_execution as execution
from max_subject_requests import decide, install, permits, queue_condition


def stamp(char):
    return char * 64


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


async def test_disconnection_minimization_preserves_evidence_and_active_operation(tmp_path):
    path = tmp_path / 'accounts.sqlite'
    path.touch()
    await migrate(path)
    owner = (await AccountRepository(path).create_account()).id
    ended, active = str(uuid4()), str(uuid4())
    async with connect(path, 10) as db:
        await db.executemany("""INSERT INTO account_link_operations
        (operation_id,account_id,created_at,expires_at,max_user_id,max_claimed_at,max_confirmed_at,completed_at,state)
        VALUES(?,?,1,10,42,2,3,?,'completed')""", [(ended,owner,4),(active,owner,30)])
        await db.execute('INSERT INTO account_link_endings VALUES(?,?,?)', (ended,'case',8))
        await db.execute("INSERT INTO account_link_evidence VALUES(?,?,?,?,?,'web','accept')",
                         (ended,str(uuid4()),'version',stamp('a'),4))
        await db.commit()
    assert await disconnection_retention.sweep(path, 1, now=90000) == {'eligible':1,'applied':0}
    assert (await disconnection_retention.sweep(path, 1, apply=True, clearance={ended:stamp('b')}, now=90000))['applied'] == 1
    async with connect(path, 10) as db:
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

async def test_scheduled_ended_link_requires_fresh_clearance_and_rechecks_web_holds(tmp_path):
    import json

    path = tmp_path / 'accounts.sqlite'
    path.touch()
    await migrate(path)
    owner = (await AccountRepository(path).create_account()).id
    key = str(uuid4())
    clear = tmp_path / 'clearance'
    async with connect(path, 10) as db:
        await db.execute("""INSERT INTO account_link_operations
        (operation_id,account_id,created_at,expires_at,max_user_id,max_claimed_at,max_confirmed_at,completed_at,state)
        VALUES(?,?,1,10,42,2,3,4,'completed')""", (key,owner))
        await db.execute('INSERT INTO account_link_endings VALUES(?,?,?)', (key,'finished-link',8))
        await db.commit()
    stamp_now = 30*86400 + 8
    clear.write_text(json.dumps({'reviewed_at':stamp_now,'operations':{key:stamp('c')}}))
    clear.chmod(0o600)
    assert (await disconnection_retention.scheduled(path,clear,apply=True,now=stamp_now-1))['applied'] == 0
    assert (await disconnection_retention.scheduled(path,clear,apply=True,now=stamp_now+3600))['applied'] == 0
    await privacy_review.register(path,'test-hold',owner,'restrict')
    assert (await disconnection_retention.scheduled(path,clear,apply=True,now=stamp_now))['applied'] == 0
    async with connect(path,10) as db:
        await db.execute("UPDATE account_privacy_cases SET state='closed' WHERE id='test-hold'")
        await db.commit()
    for expected in [1,0]:
        assert (await disconnection_retention.scheduled(path,clear,apply=True,now=stamp_now))['applied'] == expected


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
