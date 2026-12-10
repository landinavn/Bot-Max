"""Retention sweep for operations with no verified link or financial references."""
import argparse
import asyncio
import json
import time
from pathlib import Path

from accounts.migrations import inspect_schema
from accounts.storage import connect, transaction

DAY = 86400


async def sweep(database, *, now=None, retain_days=30, rate_window=3600, apply=False):
    if not 1 <= retain_days <= 3650 or not 1 <= rate_window <= DAY:
        raise ValueError('Invalid retention window')
    if await inspect_schema(database) != 'applied':
        raise ValueError('Run the accounts migration before maintenance')
    now = int(time.time()) if now is None else now
    cutoff = now - retain_days * DAY
    removable = """((state IN ('cancelled','expired','conflict') AND invalidated_at<=?)
                     OR (state IN ('pending','max_confirmed') AND expires_at<=?))"""
    async with connect(database, 5) as db, transaction(db):
        async with db.execute('SELECT count(*) FROM account_link_operations WHERE ' + removable,
                              (cutoff, cutoff)) as cursor:
            operations = (await cursor.fetchone())[0]
        async with db.execute('SELECT count(*) FROM account_link_limits WHERE created_at<=?',
                              (now - rate_window,)) as cursor:
            limits = (await cursor.fetchone())[0]
        if apply:
            await db.execute('DELETE FROM account_link_operations WHERE ' + removable, (cutoff, cutoff))
            await db.execute("""UPDATE account_link_operations
                SET state='expired',code_mac=NULL,invalidated_at=expires_at,reason='timeout'
                WHERE state IN ('pending','max_confirmed') AND expires_at<=?""", (now,))
            await db.execute('DELETE FROM account_link_limits WHERE created_at<=?', (now - rate_window,))
    return {'operations': operations, 'limits': limits, 'applied': apply}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--retain-days', type=int, default=30)
    parser.add_argument('--rate-window', type=int, default=3600)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    print(json.dumps(asyncio.run(sweep(args.database, retain_days=args.retain_days,
                                       rate_window=args.rate_window, apply=args.apply))))


if __name__ == '__main__':
    main()
