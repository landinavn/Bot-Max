"""Minimize eligible, ended link operations without changing evidence or money journals."""
import argparse
import asyncio
import json
import os
import stat
from pathlib import Path
import time

from accounts.storage import connect
from entitlements.link_review import checked_evidence
from entitlements.repository import one

from .retention_fence import external_exposure, fenced, pending, production_databases

DAY = 86400
ELIGIBLE = """
SELECT e.operation_id FROM account_link_endings e JOIN account_link_operations o USING(operation_id)
WHERE e.ended_at<=? AND o.state='completed' AND o.max_user_id IS NOT NULL
AND NOT EXISTS (SELECT 1 FROM account_link_minimized m WHERE m.operation_id=e.operation_id)
AND NOT EXISTS (SELECT 1 FROM account_link_restrictions r WHERE r.account_id=o.account_id)
AND NOT EXISTS (
  SELECT 1 FROM account_privacy_cases c LEFT JOIN account_subject_plans p ON p.case_id=c.id
  LEFT JOIN account_subject_native n ON n.case_id=c.id
  WHERE (c.account_id=o.account_id OR n.max_user_id=o.max_user_id)
  AND ((c.state!='closed' AND p.closed_at IS NULL) OR EXISTS (
    SELECT 1 FROM account_link_restrictions r WHERE r.case_id=c.id
  ))
)
AND NOT EXISTS (
  SELECT 1 FROM account_identities i WHERE i.provider='max'
  AND (i.account_id=o.account_id OR i.provider_subject=CAST(o.max_user_id AS TEXT))
)
AND NOT EXISTS (
  SELECT 1 FROM account_link_operations other WHERE other.state IN ('pending','max_confirmed')
    AND (other.account_id=o.account_id OR other.max_user_id=o.max_user_id)
)
ORDER BY e.ended_at,e.operation_id
"""


async def sweep(path, days, *, now=None):
    if type(days) is not int or not 1 <= days <= 1096:
        raise ValueError('Specify an approved period between 1 and 1096 days')
    stamp = int(time.time()) if now is None else now
    async with connect(path, 10, readonly=True) as db:
        row = await one(db, 'SELECT COUNT(*) n FROM (' + ELIGIBLE + ')', (stamp-days*DAY,))
    return {'eligible': row['n'], 'applied': 0}


async def apply_one(databases, operation, clearance_file, *, clock=time.time):
    async with fenced(databases) as dbs:
        web = dbs['web']
        if await one(web, 'SELECT 1 FROM account_link_minimized WHERE operation_id=?', (operation,)):
            return {'state': 'already_applied'}
        now = int(clock())
        evidence = read_clearance(clearance_file, now).get(operation)
        if evidence is None:
            return {'state': 'held', 'reason': 'clearance_missing_or_expired'}
        link = await one(web, """SELECT account_id,max_user_id FROM account_link_operations
            WHERE operation_id=? AND operation_id IN (""" + ELIGIBLE + ')',
                         (operation, now-30*DAY))
        if link is None:
            return {'state': 'held', 'reason': 'link_ineligible'}
        reason = await pending(dbs, link['account_id'], link['max_user_id'], now)
        if reason is not None:
            return {'state': 'held', 'reason': reason}
        if await external_exposure(dbs, link['account_id'], link['max_user_id']):
            return {'state': 'held', 'reason': 'external_obligation_exposure'}
        await web.execute("""UPDATE account_link_operations
            SET max_user_id=NULL,max_claimed_at=NULL,max_confirmed_at=NULL,session_id=NULL,
                code_mac=NULL,attempts=0,reason=NULL WHERE operation_id=?""", (operation,))
        await web.execute('INSERT INTO account_link_minimized VALUES(?,?,?)', (operation, now, evidence))
        await web.commit()
    return {'state': 'applied'}


def read_clearance(path, stamp):
    """Read an operator-verified, short-lived list. Absence or expiry grants nothing."""
    from uuid import UUID

    if path.resolve(strict=True) != path:
        raise ValueError('Clearance must be a canonical private file.')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 65536):
            raise ValueError('Clearance file has unsafe permissions or size.')
        manifest = json.load(stream)
    if (not isinstance(manifest, dict) or set(manifest) != {'reviewed_at', 'operations'}
            or type(manifest['reviewed_at']) is not int):
        raise ValueError('Invalid clearance metadata.')
    entries = manifest['operations']
    if not isinstance(entries, dict):
        raise ValueError('Expected operation evidence by UUID.')
    for operation, proof in entries.items():
        if str(UUID(operation)) != operation:
            raise ValueError('Expected a canonical operation UUID.')
        checked_evidence(proof)
    if not 0 <= stamp - manifest['reviewed_at'] < 3600:
        return {}
    return entries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--days', type=int, default=30)
    parser.add_argument('--apply-operation', type=str)
    parser.add_argument('--clearance', type=Path)
    parser.add_argument('--payment-profile', type=Path)
    parser.add_argument('--receipt-db', type=Path)
    parser.add_argument('--image-register', type=Path)
    args = parser.parse_args()
    apply_options = (args.clearance, args.payment_profile, args.receipt_db, args.image_register)
    if args.apply_operation is None and not any(apply_options):
        result = sweep(args.database, args.days)
    else:
        if args.apply_operation is None or not all(apply_options) or args.days != 30 or os.geteuid() != 0:
            parser.error('An approved root operator window and all four authoritative databases are required.')
        databases = production_databases(args.payment_profile, args.receipt_db, args.image_register,
                                         Path('/etc/botmax-linked/allow-ended-link-minimization'))
        if databases.web != args.database:
            parser.error('The given Web database does not match the payment writer profile.')
        result = apply_one(databases, args.apply_operation, args.clearance)
    print(json.dumps(asyncio.run(result)))


if __name__ == '__main__':
    main()
