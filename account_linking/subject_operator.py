"""Explicit protected CLI for approved privacy execution and evidentiary status."""
import argparse
import asyncio
import json
from pathlib import Path

from account_linking import subject_execution as execution
from accounts.errors import AccountError
from entitlements.errors import EntitlementError
from payment_receipts.registry import RegistryUnavailable, verify_private_file


async def run(args):
    verify_private_file(args.record)
    record = json.loads(args.record.read_bytes())
    if not isinstance(record, dict):
        raise ValueError('Expected private case metadata')
    if args.action == 'outcome' and args.ledger:
        from media_lifecycle_runtime import ManagedLedger
        from media_subject_execution import verified_outcome

        async def verify(binding, evidence, owners):
            return await asyncio.to_thread(lambda: verified_outcome(ManagedLedger(args.ledger), binding, owners=owners) == evidence)

        return await execution.outcome(args.database, **record, verify_local=verify)
    if args.action == 'close':
        return await execution.complete(args.database, **record, close=True)
    if args.action in ('bind_max','register_max'):
        if args.max_database is None:
            raise ValueError('The native identity database is required')
        return await getattr(execution, args.action)(args.database, args.max_database, **record)
    return await getattr(execution, args.action)(args.database, **record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('action', choices=('plan','approve','outcome','status','complete','close','act','bind_max','register_max'))
    parser.add_argument('record', type=Path)
    parser.add_argument('--ledger', type=Path)
    parser.add_argument('--max-database', type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(run(args)), sort_keys=True))
    except (ValueError, KeyError, TypeError, OSError, AccountError, EntitlementError, RegistryUnavailable):
        parser.exit(1, 'Subject action refused. Review the case, deadline, scope and evidence.\n')


if __name__ == '__main__':
    main()
