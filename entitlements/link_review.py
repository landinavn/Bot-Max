"""Private, restartable disconnection. Wallet phase commits before Web phase."""
import re

from accounts.models import account_id
from accounts.storage import connect, transaction
from entitlements.errors import Conflict, InvalidOperation, NotFound
from entitlements.image_authority import member
from entitlements.models import token
from entitlements.repository import one
from shared_image_wallet import CONFIRMED_MAX


def checked_evidence(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise InvalidOperation('Verified evidence SHA-256 required')
    return value


async def open_case(authority, web_path, identifier, owner, max_id, evidence):
    token(identifier)
    account_id(owner)
    evidence = checked_evidence(evidence)
    web, max_actor = member('web', owner), member('max', max_id)
    async with connect(web_path, 10, readonly=True) as db:
        operation = await one(db, CONFIRMED_MAX + ' AND i.account_id=? AND i.provider_subject=?',
                              (owner, str(max_id)))
    if not operation:
        raise Conflict('Confirmed pair missing')
    proof = 'confirmed-operation:' + operation['operation_id']
    await authority.link(owner, max_id, proof)
    async with connect(authority.path, 10) as db, transaction(db):
        existing = await one(db, 'SELECT * FROM image_unlink_cases WHERE id=?', (identifier,))
        if existing:
            if (existing['web'], existing['max'], existing['ownership_evidence']) != (web, max_actor, evidence):
                raise Conflict('Case identifier already in use')
            return {'state': existing['state']}
        link = await one(db, 'SELECT proof FROM image_active_links WHERE web=? AND max=?', (web, max_actor))
        if not link:
            raise Conflict('Confirmed wallet link missing')
        await db.execute("""INSERT INTO image_unlink_cases
            (id,web,max,proof,web_operation,ownership_evidence,opened,state)
            VALUES(?,?,?,?,?,?,?,'review')""", (identifier, web, max_actor, link['proof'], proof,
                                              evidence, authority.now()))
        await authority._change(db, web, 'unlink_requested', max_actor, evidence, 'unlink:open:' + identifier)
        return {'state': 'review'}


async def preview(authority, identifier):
    token(identifier)
    async with connect(authority.path, 10, readonly=True) as db:
        await db.execute('BEGIN')
        case = await one(db, 'SELECT * FROM image_unlink_cases WHERE id=?', (identifier,))
        if case is None:
            raise NotFound('Case missing')
        members = case['web'], case['max']
        totals = {}
        for role, actor in zip(('web', 'max'), members):
            lots = await authority._availability(db, (actor, actor), product='postcard')
            totals[role] = sum(lot['available'] for lot in lots if lot['bucket'] != 'trial')
        return {'state': case['state'], 'paid_and_legacy_by_origin': totals,
                'open_reservations': await _reservations(db, members),
                'held_refunds': await _held_refunds(db, members)}


async def _reservations(db, members):
    result = await one(db, """SELECT count(*) n FROM image_reservations
        WHERE member IN (?,?) AND state IN ('reserved','submitting','uncertain')""", members)
    return result['n']


async def _held_refunds(db, members):
    result = await one(db, """SELECT count(*) n FROM image_refunds f JOIN image_purchases p ON p.id=f.purchase
        WHERE p.member IN (?,?) AND f.state='held'""", members)
    return result['n']


async def _preserve_trial(authority, db, members, identifier):
    if not await one(db, 'SELECT 1 FROM image_trials WHERE member IN (?,?)', members):
        return
    lots = await authority._availability(db, members, product='postcard')
    # The current linked policy exposes at most one unused trial.
    keep = next((lot['id'] for lot in lots if lot['bucket'] == 'trial' and lot['available'] > 0), None)
    for lot in lots:
        if lot['bucket'] == 'trial' and lot['id'] != keep:
            await db.execute('INSERT OR IGNORE INTO image_closed_trial_lots VALUES(?,?)', (lot['id'], identifier))
    for actor in members:
        await db.execute('INSERT OR IGNORE INTO image_trials VALUES(?,?)', (actor, authority.now()))


async def finish(authority, web_path, identifier, approval):
    token(identifier)
    approval = checked_evidence(approval)
    async with connect(authority.path, 10) as db, transaction(db):
        case = await one(db, 'SELECT * FROM image_unlink_cases WHERE id=?', (identifier,))
        if case is None:
            raise NotFound('Case missing')
        members = case['web'], case['max']
        if case['state'] == 'review':
            if await _reservations(db, members) or await _held_refunds(db, members):
                raise Conflict('Open calculations need reconciliation')
            await _preserve_trial(authority, db, members, identifier)
            await authority._change(db, case['web'], 'unlink_approved', case['max'], approval,
                                    'unlink:end:' + identifier)
            await db.execute("UPDATE image_unlink_cases SET approval=?,ended=?,state='ended' WHERE id=?",
                             (approval, authority.now(), identifier))
        elif case['approval'] != approval:
            raise Conflict('Approval differs from recorded evidence')
        elif case['state'] == 'finished':
            return {'state': 'finished'}
    owner, max_id = case['web'][4:], case['max'][4:]
    operation_id = case['web_operation'].removeprefix('confirmed-operation:')
    async with connect(web_path, 10) as db, transaction(db):
        ended = await one(db, 'SELECT case_id FROM account_link_endings WHERE operation_id=?', (operation_id,))
        if ended and ended['case_id'] != identifier:
            raise Conflict('Web identity belongs to another disconnection')
        if not ended:
            link = await one(db, CONFIRMED_MAX + ' AND i.account_id=?', (owner,))
            if not link or (link['operation_id'], link['subject']) != (operation_id, max_id):
                raise Conflict('Web identity changed during disconnection')
            await db.execute("DELETE FROM account_identities WHERE account_id=? AND provider='max' AND provider_subject=?",
                             (owner, max_id))
            await db.execute('INSERT INTO account_link_endings VALUES(?,?,?)',
                             (operation_id, identifier, authority.now()))
    async with connect(authority.path, 10) as db, transaction(db):
        await db.execute("""UPDATE image_unlink_cases SET finished=?,state='finished'
            WHERE id=? AND state='ended'""", (authority.now(), identifier))
    return {'state': 'finished'}
