"""Restrict a terminated subject's trial processing while retaining required evidence."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import time

from account_linking.retention_fence import fenced, pending, production_databases
from max_subject_requests import active

from .image_authority import member
from .link_review import checked_evidence
from .models import token
from .repository import one, rows


async def restrict(databases, case, channel, owner, termination, basis, purpose, review_due, *, clock=time.time):
    token(case)
    actor = member(channel, owner)
    checked_evidence(termination)
    checked_evidence(basis)
    if purpose not in ('financial_evidence', 'legal_claim', 'statutory_obligation'):
        raise ValueError('Specify an approved independent purpose.')
    async with fenced(databases) as dbs:
        web, native, rights = (dbs[role] for role in ('web', 'max', 'rights'))
        prior = await one(rights, 'SELECT * FROM image_trial_restrictions WHERE member=?', (actor,))
        if prior:
            if tuple(prior[name] for name in ('case_id', 'termination', 'basis', 'purpose', 'review_due')) != (
                    case, termination, basis, purpose, review_due):
                raise ValueError('An existing restriction has different evidence.')
            return {'state': 'already_restricted', 'identifiers_destroyed': False}
        now = int(clock())
        if type(review_due) is not int or review_due <= now:
            raise ValueError('An approved future review date is required.')
        record = await one(web, """SELECT c.account_id,n.max_user_id FROM account_privacy_cases c
            JOIN account_subject_plans p ON p.case_id=c.id
            LEFT JOIN account_subject_native n ON n.case_id=c.id
            WHERE c.id=? AND c.kind='delete' AND p.approved_at IS NOT NULL AND p.approval_sha256 IS NOT NULL
            AND c.state IN ('restricted','reviewed','closed')""", (case,))
        if record is None:
            raise ValueError('An approved termination case is required.')
        web_id, max_id = record['account_id'], record['max_user_id']
        if channel == 'web':
            if member('web', web_id) != actor or not await one(web, """SELECT 1 FROM account_link_restrictions
                 WHERE account_id=? AND case_id=?""", (web_id, case)):
                raise ValueError('The case does not restrict this Web account.')
            if await one(web, 'SELECT 1 FROM auth_sessions WHERE account_id=? AND revoked_at IS NULL', (web_id,)):
                return {'state': 'held', 'reason': 'web_sessions_present', 'identifiers_destroyed': False}
        else:
            if max_id is None or member('max', max_id) != actor:
                raise ValueError('The case does not bind this MAX account.')
            hold = await active(native, max_id)
            if (not hold or hold['case_id'] != case or
                    not await one(native, 'SELECT 1 FROM users WHERE user_id=? AND is_active=0', (max_id,))):
                return {'state': 'held', 'reason': 'max_account_active', 'identifiers_destroyed': False}
        if await one(web, """SELECT 1 FROM account_identities WHERE provider='max'
                        AND (account_id=? OR provider_subject=?)""", (web_id, str(max_id))):
            return {'state': 'held', 'reason': 'web_link', 'identifiers_destroyed': False}
        if await one(web, """SELECT 1 FROM account_link_operations WHERE state IN ('pending','max_confirmed')
                         AND (account_id=? OR max_user_id=?)""", (web_id, max_id)):
            return {'state': 'held', 'reason': 'web_link', 'identifiers_destroyed': False}
        reason = await pending(dbs, web_id, max_id, now, check_native_hold=False)
        if reason is not None:
            return {'state': 'held', 'reason': reason, 'identifiers_destroyed': False}
        lots = await rows(rights, "SELECT id FROM image_lots WHERE member=? AND bucket='trial'", (actor,))
        await rights.execute('INSERT INTO image_trial_restrictions VALUES(?,?,?,?,?,?,?)',
                             (actor, case, termination, basis, purpose, review_due, now))
        await rights.executemany('INSERT OR IGNORE INTO image_closed_trial_lots VALUES(?,?)',
                                 [(lot['id'], 'termination:' + case) for lot in lots])
        await rights.commit()
    return {'state': 'processing_restricted', 'identifiers_destroyed': False}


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
                                     Path('/etc/botmax-linked/allow-trial-restriction'))
    print(json.dumps(asyncio.run(restrict(databases, **decision))))


if __name__ == '__main__':
    main()
