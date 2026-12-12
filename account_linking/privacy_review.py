"""Private operator intake, proof, restrictions and review. No media deletion."""
import time

from accounts.models import account_id
from accounts.storage import connect, transaction
from entitlements.errors import Conflict, InvalidOperation, NotFound
from entitlements.link_review import checked_evidence
from entitlements.models import token
from entitlements.repository import one


async def register(path, case, owner, kind):
    token(case)
    account_id(owner)
    if kind not in ('delete', 'restrict'):
        raise InvalidOperation('Unknown privacy request')
    async with connect(path, 10) as db, transaction(db):
        existing = await one(db, 'SELECT account_id,kind,state FROM account_privacy_cases WHERE id=?', (case,))
        if existing:
            if (existing['account_id'], existing['kind']) != (owner, kind):
                raise Conflict('Case already registered with different scope')
            return {'state': existing['state']}
        await db.execute("INSERT INTO account_privacy_cases VALUES(?,?,?,'received',?)",
                         (case, owner, kind, int(time.time())))
    return {'state': 'received'}


async def advance(path, case, phase, evidence):
    """The evidence digest points to an operator record held outside the CLI."""
    token(case)
    checked_evidence(evidence)
    transitions = {'verified': ('received',), 'restricted': ('verified',),
                   'reviewed': ('verified', 'restricted'), 'closed': ('reviewed',)}
    if phase not in transitions:
        raise InvalidOperation('Unknown review phase')
    now = int(time.time())
    async with connect(path, 10) as db, transaction(db):
        item = await one(db, 'SELECT * FROM account_privacy_cases WHERE id=?', (case,))
        if not item:
            raise NotFound('Privacy case missing')
        prior = await one(db, 'SELECT evidence FROM account_privacy_case_events WHERE case_id=? AND phase=?',
                          (case, phase))
        if prior:
            if prior['evidence'] != evidence:
                raise Conflict('Recorded decision differs')
            return {'state': item['state']}
        if item['state'] not in transitions[phase]:
            raise Conflict('Unexpected review phase')
        owner = item['account_id']
        if phase == 'restricted':
            await db.execute('INSERT INTO account_link_restrictions VALUES(?,?,?)', (owner, case, now))
            await db.execute('UPDATE auth_sessions SET revoked_at=? WHERE account_id=? AND revoked_at IS NULL',
                             (now, owner))
            await db.execute("""UPDATE account_link_operations SET state='cancelled',code_mac=NULL,
                invalidated_at=?,reason='privacy_restriction'
                WHERE account_id=? AND state IN ('pending','max_confirmed')""", (now, owner))
        if phase == 'closed' and await one(db, 'SELECT 1 FROM account_subject_plans WHERE case_id=?', (case,)):
            raise Conflict('Close the approved plan through the execution workflow')
        if phase == 'closed' and item['kind'] == 'delete':
            linked = await one(db, "SELECT 1 FROM account_identities WHERE account_id=? AND provider='max'", (owner,))
            if linked:
                raise Conflict('Resolve the linked account before closing the deletion review')
        await db.execute('INSERT INTO account_privacy_case_events VALUES(?,?,?,?)', (case, phase, evidence, now))
        await db.execute('UPDATE account_privacy_cases SET state=? WHERE id=?', (phase, case))
        return {'state': phase, 'media_deleted': False}


async def inventory(path, case):
    """Report Web-local metadata only. External and MAX inventories require review."""
    token(case)
    async with connect(path, 10, readonly=True) as db:
        await db.execute('BEGIN')
        item = await one(db, 'SELECT * FROM account_privacy_cases WHERE id=?', (case,))
        if not item:
            raise NotFound('Privacy case missing')
        owner = item['account_id']
        counts = {}
        for table in ('account_identities', 'account_link_operations', 'auth_sessions',
                      'account_data_orders', 'account_data_works'):
            if await one(db, "SELECT 1 FROM sqlite_schema WHERE name=?", (table,)):
                count = await one(db, f'SELECT count(*) AS n FROM {table} WHERE account_id=?', (owner,))
                counts[table] = count['n']
        linked = await one(db, "SELECT 1 FROM account_identities WHERE account_id=? AND provider='max'", (owner,))
        return {'state': item['state'], 'linked': bool(linked), 'web_counts': counts}
