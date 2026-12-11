"""Remove an unused standalone Web trial and login after an approved closure."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import time
from uuid import UUID

from account_linking.retention_fence import external_exposure, fenced, has_row, pending, production_databases

from .image_authority import member
from .link_review import checked_evidence
from .models import token
from .repository import one, rows

# Other journal rows and all paid lots remain guarded. The temporary DDL change
# and the narrow deletes are part of the same SQLite transaction.
TRIAL_TABLES = ('image_trials', 'image_lots', 'image_changes')
TRIGGERS = tuple(
    (f'{table}_no_{verb}', f'''CREATE TRIGGER {table}_no_{verb}
        BEFORE {verb.upper()} ON {table} BEGIN SELECT RAISE(ABORT,'image_history_immutable'); END''')
    for table in TRIAL_TABLES for verb in ('update', 'delete')
)


async def _web_hold(web, case, owner, approval):
    action = await one(web, """SELECT 1 FROM account_privacy_cases c
        JOIN account_subject_plans p ON p.case_id=c.id
        JOIN account_link_restrictions r ON r.case_id=c.id AND r.account_id=c.account_id
        WHERE c.id=? AND c.account_id=? AND c.kind='delete'
        AND c.state IN ('restricted','reviewed','closed')
        AND p.approved_at IS NOT NULL AND p.approval_sha256=?
        AND EXISTS(SELECT 1 FROM account_subject_actions a WHERE a.case_id=c.id
                   AND a.kind='web_auth' AND a.state='verified')""", (case, owner, approval))
    if not action:
        return 'approved_closure_required'
    if (await has_row(web, 'account_subject_native', 'case_id=?', (case,)) or
            await has_row(web, 'account_link_operations', 'account_id=?', (owner,)) or
            await has_row(web, 'account_privacy_cases', "account_id=? AND id!=? AND state!='closed'", (owner, case)) or
            await has_row(web, 'auth_sessions', 'account_id=?', (owner,))):
        return 'shared_or_active_identity'
    identities = await rows(web, 'SELECT provider FROM account_identities WHERE account_id=?', (owner,))
    if any(row['provider'] != 'email' for row in identities):
        return 'shared_or_active_identity'
    for table, field in (
        ('entitlement_events', 'account_id'), ('entitlement_grants', 'account_id'),
        ('entitlement_reservations', 'account_id'), ('web_trial_claims', 'owner'),
        ('web_postcards', 'owner'), ('web_service_drafts', 'owner'), ('web_fulfillment_orders', 'owner'),
    ):
        if await has_row(web, table, f'{field}=?', (owner,), optional=table.startswith('web_')):
            return 'legacy_or_product_history'
    return None


async def _wallet_hold(wallet, actor):
    for table, predicate, parameters in (
        ('image_links', 'web=? OR max=?', (actor, actor)),
        ('image_link_successors', 'web=? OR max=?', (actor, actor)),
        ('image_unlink_cases', 'web=? OR max=?', (actor, actor)),
        ('image_trial_restrictions', 'member=?', (actor,)),
        ('image_reservations', 'member=?', (actor,)),
        ('image_changes', "(member=? OR subject=? OR id=?) AND NOT "
                          "(id=? AND action='trial_claimed' AND member=? AND subject=?)",
         (actor, actor, 'trial:' + actor, 'trial:' + actor, actor, actor)),
    ):
        if await has_row(wallet, table, predicate, parameters):
            return 'shared_used_or_retained_trial'
    return None


async def _remove_unused_trial(wallet, actor):
    identifier = 'trial:' + actor
    lot = await one(wallet, 'SELECT * FROM image_lots WHERE id=?', (identifier,))
    if (lot is None or lot['member'] != actor or lot['channel'] != 'web' or lot['quantity'] != 1
            or lot['bucket'] != 'trial' or lot['purchase'] is not None or lot['expires'] is not None
            or await has_row(wallet, 'image_lots', 'member=? AND id!=?', (actor, identifier))
            or await has_row(wallet, 'image_allocations', 'lot=?', (identifier,))
            or await has_row(wallet, 'image_closed_trial_lots', 'lot=?', (identifier,))
            or not await has_row(wallet, 'image_changes', "id=? AND action='trial_claimed' AND member=? AND subject=?",
                                 (identifier, actor, actor))):
        return False
    for name, statement in TRIGGERS:
        actual = await one(wallet, 'SELECT sql FROM sqlite_schema WHERE type=? AND name=?', ('trigger', name))
        if not actual or actual['sql'].split() != statement.split():
            raise ValueError('Unexpected trial journal trigger.')
    await wallet.execute('PRAGMA secure_delete=ON')
    for name, _ in TRIGGERS:
        await wallet.execute(f'DROP TRIGGER {name}')
    for query, values in (
        ('DELETE FROM image_lots WHERE id=? AND member=?', (identifier, actor)),
        ('DELETE FROM image_changes WHERE id=? AND member=?', (identifier, actor)),
        ('DELETE FROM image_trials WHERE member=?', (actor,)),
    ):
        if (await wallet.execute(query, values)).rowcount != 1:
            raise ValueError('Trial changed during checked erasure.')
    for _, statement in TRIGGERS:
        await wallet.execute(statement)
    return True


async def _step(databases, case, owner, operation, approval, clearance, *, clock=time.time):
    async with fenced(databases) as dbs:
        web, wallet = dbs['web'], dbs['rights']
        actor = member('web', owner)
        reason = await _web_hold(web, case, owner, approval)
        if reason is None:
            reason = await _wallet_hold(wallet, actor)
        if reason is None:
            reason = await pending(dbs, owner, None, int(clock()))
        if reason is not None:
            return reason
        if await external_exposure(dbs, owner, None):
            return 'external_obligation_exposure'
        job = await one(wallet, 'SELECT operation,approval,clearance FROM image_trial_erasure_pending WHERE member=?',
                        (actor,))
        login = await has_row(web, 'account_identities', 'account_id=?', (owner,))
        if job is not None and tuple(job.values()) != (operation, approval, clearance):
            return 'another_erasure_pending'
        if job is None:
            if not login and not await has_row(wallet, 'image_trials', 'member=?', (actor,)):
                result = await one(wallet, 'SELECT approval,clearance FROM image_trial_erasure_events WHERE operation=?',
                                   (operation,))
                return 'completed' if result == {'approval':approval, 'clearance':clearance} else 'no_matching_completion'
            if await has_row(wallet, 'image_trial_erasure_events', 'operation=?', (operation,)):
                return 'operation_already_bound'
            trial = await has_row(wallet, 'image_trials', 'member=?', (actor,))
            orphan = (await has_row(wallet, 'image_lots', 'member=?', (actor,)) or
                      await has_row(wallet, 'image_changes', 'member=? OR subject=?', (actor, actor)))
            if (trial and not await _remove_unused_trial(wallet, actor)) or (not trial and orphan):
                return 'trial_not_independently_erasable'
            await wallet.execute('INSERT INTO image_trial_erasure_pending VALUES(?,?,?,?)',
                                 (actor, operation, approval, clearance))
            await wallet.commit()
            return 'wallet_done'
        if login:
            await web.execute('PRAGMA secure_delete=ON')
            await web.execute("""DELETE FROM auth_challenges WHERE email IN (
                SELECT provider_subject FROM account_identities WHERE account_id=? AND provider='email')""", (owner,))
            await web.execute("DELETE FROM account_identities WHERE account_id=? AND provider='email'", (owner,))
            await web.commit()
            return 'login_done'
        await wallet.execute('PRAGMA secure_delete=ON')
        await wallet.execute('DELETE FROM image_trial_erasure_pending WHERE member=? AND operation=?', (actor, operation))
        await wallet.execute('INSERT INTO image_trial_erasure_events VALUES(?,?,?,?)',
                             (operation, approval, clearance, int(clock())))
        await wallet.commit()
        return 'completed'


async def erase(databases, case, owner, operation, approval, clearance):
    token(case)
    member('web', owner)
    if str(UUID(operation)) != operation:
        raise ValueError('Use an opaque, canonical operation UUID.')
    checked_evidence(approval)
    checked_evidence(clearance)
    for _ in range(3):
        state = await _step(databases, case, owner, operation, approval, clearance)
        if state not in ('wallet_done', 'login_done'):
            return {'state': state, 'identifiers_destroyed': False,
                    'online_web_login_and_trial_removed': state == 'completed'}
    raise RuntimeError('Erasure replay did not settle.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', type=Path)
    parser.add_argument('receipt_db', type=Path)
    parser.add_argument('image_register', type=Path)
    parser.add_argument('decision', type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('An approved root operator window is required.')
    from payment_receipts.registry import verify_private_file

    verify_private_file(args.decision)
    if args.decision.stat().st_size > 8192:
        parser.error('The private decision is too large.')
    decision = json.loads(args.decision.read_bytes())
    databases = production_databases(args.profile, args.receipt_db, args.image_register,
                                     Path('/etc/botmax-linked/allow-trial-erasure'))
    print(json.dumps(asyncio.run(erase(databases, **decision))))


if __name__ == '__main__':
    main()
