"""Minimize eligible, ended link operations without changing evidence or money journals."""
import argparse
import asyncio
import json
import os
import stat
from pathlib import Path
import time

from accounts.storage import connect, transaction
from entitlements.link_review import checked_evidence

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


async def sweep(path, days, *, apply=False, now=None, clearance=None):
    if type(days) is not int or not 1 <= days <= 1096:
        raise ValueError('Specify an approved period between 1 and 1096 days')
    if apply and clearance is None:
        raise ValueError('Applying minimization requires per-operation clearance.')
    if apply:
        for proof in clearance.values():
            checked_evidence(proof)
    stamp = int(time.time()) if now is None else now
    async with connect(path, 10, readonly=not apply) as db:
        if not apply:
            async with db.execute('SELECT COUNT(*) FROM (' + ELIGIBLE + ')', (stamp-days*DAY,)) as cursor:
                return {'eligible':(await cursor.fetchone())[0],'applied':0}
        async with transaction(db):
            async with db.execute(ELIGIBLE, (stamp-days*DAY,)) as cursor:
                operations = [row[0] for row in await cursor.fetchall()]
            eligible = len(operations)
            if clearance is not None:
                operations = [operation for operation in operations if operation in clearance]
            for operation in operations:
                await db.execute("""UPDATE account_link_operations
                    SET max_user_id=NULL,max_claimed_at=NULL,max_confirmed_at=NULL,session_id=NULL,
                        code_mac=NULL,attempts=0,reason=NULL WHERE operation_id=?""", (operation,))
                await db.execute('INSERT INTO account_link_minimized VALUES(?,?,?)', (operation,stamp,clearance[operation]))
    return {'eligible':eligible,'applied':len(operations)}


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
    if set(manifest) != {'reviewed_at','operations'} or type(manifest['reviewed_at']) is not int:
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


async def scheduled(path, clearance_file, *, apply=False, now=None):
    stamp = int(time.time()) if now is None else now
    entries = read_clearance(clearance_file, stamp) if os.path.lexists(clearance_file) else {}
    return await sweep(path, 30, apply=apply, now=stamp, clearance=entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--days', type=int, default=30)
    parser.add_argument('--clearance', type=Path, help='Current private operator clearance for scheduled mode')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if args.clearance is not None:
        if args.days != 30:
            parser.error('Scheduled mode uses the approved 30-day rule and per-operation evidence.')
        result = scheduled(args.database, args.clearance, apply=args.apply)
    else:
        if args.apply:
            parser.error('Applying minimization requires current per-operation clearance.')
        result = sweep(args.database,args.days)
    print(json.dumps(asyncio.run(result)))


if __name__ == '__main__':
    main()
