"""Collect a protected, read-only snapshot of historical media and its dependencies."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time

from media_dependency_inventory import assemble, ledger_dependencies
from media_legacy_inventory import _review, database_references
from media_legacy_plan import _protected, _read, _write, build_plan
from media_lifecycle_jobs import current_fsm
from media_lifecycle_runtime import STATE


def collect(args, config, sdk):
    report = args.output / 'plan.json'
    _protected(report)
    observed = int(time.time())
    refs = database_references(args.db, config, strict=True)
    review = _review(args.review)
    attestations = _read(args.attestations) if args.attestations else {}
    obtained, fsm = {}, []
    try:
        current_fsm(args.fsm, args.pid)
        snapshot = _read(args.fsm)
        if snapshot.get('process') == args.pid:
            fsm.append(snapshot)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        pass
    obtained['live_fsm'] = bool(fsm)
    try:
        manual, retained = ledger_dependencies(args.ledger)
        obtained['ledger'] = True
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        manual, retained = (), ()
        obtained['ledger'] = False
    snapshot = assemble(refs, review, attestations, fsm, expected_workers=1,
                        now=max(observed, int(time.time())), manual=manual, retained=retained)
    if not obtained['ledger']:
        for name in ('manual_orders', 'incident'):
            snapshot[name]['complete'] = False
    if args.review is None:
        snapshot['incident']['complete'] = False
    _write(args.output / 'dependencies.json', snapshot)
    plan = build_plan(sdk, refs, review, snapshot, int(time.time()))
    _write(report, plan)
    return {'status': 'coverage_incomplete' if plan['incomplete'] else 'prepared_for_review',
            'sources': {name: {'complete': row['complete'], 'references': len(row['keys'])}
                        for name, row in sorted(snapshot.items())},
            'automatically_observed': obtained, 'counts': plan['counts']}


def main():
    from config import Config
    from legacy_media import configured_bucket
    from legacy_photo_recovery import signed_legacy_sdk

    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('db', 'ledger', 'fsm', 'output'):
        parser.add_argument('--' + flag, required=True, type=Path)
    parser.add_argument('--pid', required=True, type=int)
    parser.add_argument('--review', type=Path)
    parser.add_argument('--attestations', type=Path)
    args = parser.parse_args()
    try:
        os.environ[STATE] = str(args.ledger)
        config = Config.from_env()
        if not configured_bucket(config):
            raise ValueError('Historical bucket configuration is unavailable')
        with closing(signed_legacy_sdk(config)) as sdk:
            report = collect(args, config, sdk)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(json.dumps({'status': 'blocked', 'error_type': type(error).__name__}))
        return 2
    except Exception:
        print(json.dumps({'status': 'storage_or_inventory_unavailable'}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
