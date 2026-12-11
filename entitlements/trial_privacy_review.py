"""Read-only assessment of the trial identifiers retained by the wallet history."""
import argparse
import asyncio
import json
from pathlib import Path

from accounts.storage import connect
from entitlements.image_authority import member
from entitlements.repository import one
from payment_receipts.registry import verify_private_file


async def inspect(register, channel, owner):
    actor = member(channel, owner)
    async with connect(register, 10, readonly=True) as db:
        await db.execute('BEGIN')
        counts = {}
        for label, query in (
            ('trial_markers', 'SELECT count(*) n FROM image_trials WHERE member=?'),
            ('trial_lots', "SELECT count(*) n FROM image_lots WHERE member=? AND bucket='trial'"),
            ('journal_references', 'SELECT count(*) n FROM image_changes WHERE member=? OR subject=?'),
            ('active_links', 'SELECT count(*) n FROM image_active_links WHERE web=? OR max=?'),
            ('prior_links', 'SELECT count(*) n FROM image_unlink_cases WHERE web=? OR max=?'),
            ('purchases', 'SELECT count(*) n FROM image_purchases WHERE member=?'),
            ('open_reservations', """SELECT count(*) n FROM image_reservations
                WHERE member=? AND state IN ('reserved','submitting','uncertain')"""),
        ):
            counts[label] = (await one(db, query, (actor,) * query.count('?')))['n']
    return {'state':'review_required','counts':counts,'identifiers_destroyed':False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('register', type=Path)
    parser.add_argument('request', type=Path)
    args = parser.parse_args()
    verify_private_file(args.register)
    verify_private_file(args.request)
    record = json.loads(args.request.read_bytes())
    print(json.dumps(asyncio.run(inspect(args.register, **record))))


if __name__ == '__main__':
    main()
