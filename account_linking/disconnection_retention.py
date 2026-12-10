"""Minimize eligible, ended link operations without changing evidence or money journals."""
import argparse
import asyncio
import json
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
  WHERE c.account_id=o.account_id AND (c.state!='closed' AND (p.closed_at IS NULL OR p.case_id IS NULL))
)
AND NOT EXISTS (
  SELECT 1 FROM account_identities i WHERE i.account_id=o.account_id AND i.provider='max'
    AND i.provider_subject=CAST(o.max_user_id AS TEXT)
    AND NOT EXISTS (
      SELECT 1 FROM account_link_operations other WHERE other.account_id=o.account_id
      AND other.state='completed' AND other.max_user_id=o.max_user_id AND other.completed_at>o.completed_at
      AND NOT EXISTS (SELECT 1 FROM account_link_endings newer WHERE newer.operation_id=other.operation_id)
    )
)
ORDER BY e.ended_at,e.operation_id
"""


async def sweep(path, days, *, apply=False, evidence=None, now=None):
    if type(days) is not int or not 1 <= days <= 1096:
        raise ValueError('Specify an approved period between 1 and 1096 days')
    if apply:
        checked_evidence(evidence)
    stamp = int(time.time()) if now is None else now
    async with connect(path, 10, readonly=not apply) as db:
        if not apply:
            async with db.execute('SELECT COUNT(*) FROM (' + ELIGIBLE + ')', (stamp-days*DAY,)) as cursor:
                return {'eligible':(await cursor.fetchone())[0],'applied':0}
        async with transaction(db):
            async with db.execute(ELIGIBLE, (stamp-days*DAY,)) as cursor:
                operations = [row[0] for row in await cursor.fetchall()]
            for operation in operations:
                await db.execute("""UPDATE account_link_operations
                    SET max_user_id=NULL,max_claimed_at=NULL,max_confirmed_at=NULL,session_id=NULL,
                        code_mac=NULL,attempts=0,reason=NULL WHERE operation_id=?""", (operation,))
                await db.execute('INSERT INTO account_link_minimized VALUES(?,?,?)', (operation,stamp,evidence))
    return {'eligible':len(operations),'applied':len(operations)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--days', type=int, required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--evidence')
    args = parser.parse_args()
    print(json.dumps(asyncio.run(sweep(args.database,args.days,apply=args.apply,evidence=args.evidence))))


if __name__ == '__main__':
    main()
