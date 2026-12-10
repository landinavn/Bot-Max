"""Plan, apply and verify a single operator-reviewed subject request."""
import hashlib
import json
import time
from uuid import uuid4

from accounts.models import max_subject
from accounts.storage import connect, transaction
from entitlements.link_review import checked_evidence
from entitlements.models import token
from entitlements.repository import one, rows

KINDS = {'retain', 'web_auth', 'local_media', 'external', 'backup', 'max_records'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def now():
    return int(time.time())


async def _case(db, identifier):
    case = await one(db, 'SELECT * FROM account_privacy_cases WHERE id=?', (token(identifier),))
    if case is None:
        raise ValueError('Subject case missing')
    return case


async def plan(path, case, review_due, execute_due, inventory, obligations, items):
    checked_evidence(inventory)
    if obligations is not None:
        checked_evidence(obligations)
    canonical = []
    for item in items:
        if set(item) != {'ref','kind','binding','basis'} or item['kind'] not in KINDS:
            raise ValueError('Unexpected action')
        canonical.append((token(item['ref']), item['kind'], token(item['binding']), checked_evidence(item['basis'])))
    if not canonical or type(review_due) is not int or type(execute_due) is not int or execute_due < review_due:
        raise ValueError('Bounded actions and ordered deadlines required')
    async with connect(path, 10) as db, transaction(db):
        record = await _case(db, case)
        if review_due < record['created_at']:
            raise ValueError('Deadline predates case intake')
        saved = await one(db, 'SELECT * FROM account_subject_plans WHERE case_id=?', (case,))
        if saved:
            saved_actions = await rows(db, """SELECT ref,kind,binding,basis_sha256 FROM account_subject_actions
                                              WHERE case_id=? ORDER BY ref""", (case,))
            if (saved['inventory_sha256'], saved['review_due'], saved['execute_due'],
                    [tuple(row.values()) for row in saved_actions]) != (inventory, review_due, execute_due, sorted(canonical)):
                raise ValueError('Plan already bound to another inventory or scope')
            if obligations and not saved['obligations_sha256'] and not saved['approved_at']:
                await db.execute('UPDATE account_subject_plans SET obligations_sha256=? WHERE case_id=?', (obligations,case))
            elif obligations and obligations != saved['obligations_sha256']:
                raise ValueError('Obligation evidence already bound')
        else:
            await db.execute("""INSERT INTO account_subject_plans(case_id,review_due,execute_due,
                                inventory_sha256,obligations_sha256) VALUES(?,?,?,?,?)""",
                             (case, review_due, execute_due, inventory, obligations))
            await db.executemany("INSERT INTO account_subject_actions VALUES(?,?,?,?,?,'pending',NULL,?)",
                                 ((case, *item, now()) for item in canonical))
    return await status(path, case)


async def approve(path, case, evidence):
    checked_evidence(evidence)
    async with connect(path, 10) as db, transaction(db):
        record = await _case(db, case)
        if record['state'] not in ('verified','restricted','reviewed'):
            raise ValueError('Verify the requester before approving execution')
        current = await one(db, 'SELECT * FROM account_subject_plans WHERE case_id=?', (case,))
        if not current or not current['obligations_sha256']:
            raise ValueError('Reconcile open obligations before approval')
        if current['approval_sha256'] and current['approval_sha256'] != evidence:
            raise ValueError('Approval already bound')
        await db.execute("""UPDATE account_subject_plans SET approval_sha256=?,approved_at=?
                           WHERE case_id=? AND approved_at IS NULL""", (evidence,now(),case))
    return await status(path, case)


async def _auth_artifacts(db, owner):
    restriction = await one(db, 'SELECT 1 FROM account_link_restrictions WHERE account_id=?', (owner,))
    if not restriction:
        raise ValueError('Web account must be restricted before removing auth artifacts')
    linked = await one(db, "SELECT 1 FROM account_identities WHERE account_id=? AND provider='max'", (owner,))
    if linked:
        raise ValueError('Complete the controlled disconnection first')
    # Preserve rate budgets and the verified identity. They still fence re-registration.
    await db.execute('DELETE FROM auth_sessions WHERE account_id=?', (owner,))
    await db.execute("""DELETE FROM auth_challenges WHERE email IN (
                       SELECT provider_subject FROM account_identities WHERE account_id=? AND provider='email')""", (owner,))


async def outcome(path, case, ref, disposition, evidence, *, verify_local=None):
    checked_evidence(evidence)
    async with connect(path, 10) as db, transaction(db):
        owner = (await _case(db, case))['account_id']
        action = await one(db, """SELECT a.*,p.approved_at FROM account_subject_actions a
                               JOIN account_subject_plans p USING(case_id) WHERE case_id=? AND ref=?""", (case,ref))
        if not action or action['approved_at'] is None:
            raise ValueError('Approve an exact plan before execution')
        if action['state'] == disposition and action['evidence'] == evidence:
            return {'state': disposition}
        if action['state'] in ('retained','verified'):
            raise ValueError('Action already has a final outcome')
        kind = action['kind']
        if kind == 'retain':
            if disposition != 'retained':
                raise ValueError('Retention requires a recorded basis')
        elif kind == 'external':
            if ((disposition,action['state']) not in {('requested','pending'),('verified','requested')}
                    or evidence == action['evidence']):
                raise ValueError('External deletion needs separate outcome evidence')
        elif disposition != 'verified':
            raise ValueError('This action needs a verified outcome')
        elif kind == 'web_auth':
            if action['binding'] != 'account-auth-artifacts':
                raise ValueError('Unrecognized Web deletion scope')
            await _auth_artifacts(db, owner)
        elif kind == 'local_media':
            native = await one(db, 'SELECT max_user_id FROM account_subject_native WHERE case_id=?', (case,))
            owners = (owner, native['max_user_id']) if native else (owner,)
            if verify_local is None or not await verify_local(action['binding'], evidence, owners):
                raise ValueError('Exact lifecycle deletion evidence missing')
        elif kind in ('backup','max_records') and evidence == action['basis_sha256']:
            raise ValueError('Approval is not execution evidence')
        await db.execute("""INSERT INTO account_subject_action_events VALUES(?,?,?,?,?)""",
                         (case,ref,disposition,evidence,now()))
        await db.execute("""UPDATE account_subject_actions SET state=?,evidence=?,changed_at=?
                           WHERE case_id=? AND ref=?""", (disposition,evidence,now(),case,ref))
    return {'state': disposition}


async def status(path, case):
    async with connect(path, 10, readonly=True) as db:
        await db.execute('BEGIN')
        record = await _case(db, case)
        current = await one(db, 'SELECT * FROM account_subject_plans WHERE case_id=?', (case,))
        actions = await rows(db, 'SELECT kind,state,count(*) AS count FROM account_subject_actions WHERE case_id=? GROUP BY kind,state', (case,))
    states = {action['state'] for action in actions}
    if not current or not current['approval_sha256']:
        state = ('waiting_identity' if record['state']=='received' else 'processing_restricted' if not current
                 and record['state']=='restricted' else 'waiting_obligations' if current
                 and not current['obligations_sha256'] else 'under_review')
    elif current['closed_at']:
        state = 'closed'
    elif current['completed_at']:
        state = 'execution_completed'
    elif 'requested' in states:
        state = 'waiting_external'
    elif states.intersection({'retained','verified'}):
        state = 'partial_execution'
    else:
        state = 'plan_approved'
    return {'state': state, 'actions': actions,
            'review_overdue': bool(current and not current['approved_at'] and now() > current['review_due']),
            'execution_overdue': bool(current and not current['completed_at'] and now() > current['execute_due']),
            'completion_sha256': current['completion_sha256'] if current else None}


async def complete(path, case, *, close=False):
    async with connect(path, 10) as db, transaction(db):
        record = await _case(db, case)
        current = await one(db, 'SELECT * FROM account_subject_plans WHERE case_id=?', (case,))
        if not current or current['approved_at'] is None:
            raise ValueError('Approved plan missing')
        if close:
            if current['completed_at'] is None:
                raise ValueError('Complete execution before closing')
            await db.execute('UPDATE account_subject_plans SET closed_at=? WHERE case_id=? AND closed_at IS NULL', (now(),case))
        elif current['completed_at'] is None:
            actions = await rows(db, 'SELECT * FROM account_subject_actions WHERE case_id=? ORDER BY ref',(case,))
            if not actions or any(action['state'] not in ('retained','verified') for action in actions):
                raise ValueError('Mandatory actions are unresolved')
            if record['kind']=='delete' and await one(db, """SELECT 1 FROM account_identities
                                            WHERE account_id=? AND provider='max'""", (record['account_id'],)):
                raise ValueError('Resolve the linked account before completion')
            proof = digest({'case':case,'approval':current['approval_sha256'],'inventory':current['inventory_sha256'],
                            'obligations':current['obligations_sha256'],'actions':actions})
            await db.execute("""UPDATE account_subject_plans SET completion_sha256=?,completed_at=? WHERE case_id=?""",
                             (proof,now(),case))
    return await status(path, case)

async def _native_exists(path, user):
    max_subject(user)
    async with connect(path, 10, readonly=True) as db:
        if not await one(db, 'SELECT 1 FROM users WHERE user_id=?', (user,)):
            raise ValueError('Native subject is not registered')


async def _bind_native(db, case, user, evidence):
    existing = await one(db, 'SELECT max_user_id,identity_sha256 FROM account_subject_native WHERE case_id=?', (case,))
    if existing is not None:
        if (existing['max_user_id'], existing['identity_sha256']) != (user,evidence):
            raise ValueError('Native identity evidence already bound')
    else:
        await db.execute('INSERT INTO account_subject_native VALUES(?,?,?)', (case,user,evidence))


async def bind_max(path, native, case, user, evidence):
    """Snapshot the already verified live pair before disconnection."""
    checked_evidence(evidence)
    await _native_exists(native, user)
    async with connect(path, 10) as db, transaction(db):
        record = await _case(db, case)
        from shared_image_wallet import CONFIRMED_MAX

        matches = await one(db, CONFIRMED_MAX + ' AND i.account_id=? AND i.provider_subject=?',
                            (record['account_id'],str(user)))
        if not matches:
            raise ValueError('A verified active pair must be captured before disconnection')
        await _bind_native(db, case, user, evidence)
    return {'state': 'native_subject_bound'}


async def register_max(path, native, case, user, kind, evidence):
    """Register a MAX-only case with an opaque non-login internal owner reference."""
    checked_evidence(evidence)
    token(case)
    await _native_exists(native, user)
    if kind not in ('delete','restrict'):
        raise ValueError('Unknown subject request kind')
    async with connect(path, 10) as db, transaction(db):
        existing = await one(db, 'SELECT kind FROM account_privacy_cases WHERE id=?', (case,))
        if existing:
            binding = await one(db, 'SELECT max_user_id FROM account_subject_native WHERE case_id=?', (case,))
            if not binding or binding['max_user_id'] != user or existing['kind'] != kind:
                raise ValueError('Case scope already bound')
        else:
            linked = await one(db, "SELECT 1 FROM account_identities WHERE provider='max' AND provider_subject=?",
                               (str(user),))
            if linked:
                raise ValueError('Use the verified paired Web case')
            key = str(uuid4())
            await db.execute('INSERT INTO accounts(id) VALUES(?)', (key,))
            await db.execute("INSERT INTO account_privacy_cases VALUES(?,?,?,'received',?)", (case,key,kind,now()))
        await _bind_native(db, case, user, evidence)
    return {'state': 'received'}


async def act(path, case):
    async with connect(path, 10, readonly=True) as db:
        await db.execute('BEGIN')
        current = await one(db, 'SELECT * FROM account_subject_plans WHERE case_id=?', (case,))
        if not current or current['completed_at'] is None:
            raise ValueError('The execution act is not ready')
        actions = await rows(db, 'SELECT * FROM account_subject_actions WHERE case_id=? ORDER BY ref', (case,))
        proof = {'case':case,'approval':current['approval_sha256'],'inventory':current['inventory_sha256'],
                 'obligations':current['obligations_sha256'],'actions':actions}
        if digest(proof) != current['completion_sha256']:
            raise ValueError('Verified act no longer matches the recorded checksum')
    return {'act':proof,'sha256':current['completion_sha256'],'completed_at':current['completed_at']}
