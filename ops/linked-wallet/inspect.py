#!/usr/bin/env python3
"""Aggregate private image balances without printing any client or payment identifiers."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def database(path):
    path = path.resolve(strict=True)
    return closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5))


def tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def table_count(db, known, name, condition):
    if name not in known:
        return 0
    return db.execute(f'SELECT COUNT(*) FROM {name} WHERE {condition}').fetchone()[0]


def inspect_max(db):
    count, regular, promo, trials, invalid = db.execute("""SELECT count(*), coalesce(sum(balance),0),
        coalesce(sum(promo_image_balance),0), coalesce(sum(CASE WHEN free_trial_used=1 THEN 1 ELSE 0 END),0),
        coalesce(sum(CASE WHEN typeof(balance)!='integer' OR typeof(promo_image_balance)!='integer'
                          OR balance<0 OR promo_image_balance<0 THEN 1 ELSE 0 END),0)
        FROM users""").fetchone()
    known = tables(db)
    return {
        'profiles': count, 'ordinary_units': regular, 'promo_units': promo, 'claimed_trials': trials,
        'invalid_balances': invalid,
        'known_paid_invoices': table_count(db, known, 'payment_orders',
            "status='paid' AND provider_payment_id IS NOT NULL AND paid_at IS NOT NULL"),
        'open_initial_images': table_count(db, known, 'postcard_requests',
            "status IN ('reserved','submitting','awaiting_credit') AND COALESCE(credit_source,'')!='admin'"),
        'open_recovery_images': table_count(db, known, 'postcard_recovery_runs', "state IN ('submitting','review')"),
        'open_shared_images': table_count(db, known, 'shared_max_image_reservations',
            "state IN ('reserved','submitting','uncertain')"),
        'payment_target_bound': 'live_payment_scope' in known and 'payment_write_guard' in known,
        'cutover_marker': 'image_rights_cutover' in known,
    }


def inspect_web(db):
    known = tables(db)
    local_grants = 0
    if 'entitlement_grants' in known:
        local_grants = db.execute("""SELECT COALESCE(SUM(g.quantity - COALESCE(
            (SELECT sum(a.quantity) FROM entitlement_allocations a
             JOIN entitlement_reservations r ON r.id=a.reservation_id
             WHERE a.grant_id=g.id AND r.state='committed'),0)),0)
            FROM entitlement_grants g WHERE g.kind='image_credit'""").fetchone()[0]
    return {
        'profiles': table_count(db, known, 'accounts', '1'),
        'stored_unspent_units_before_expiry_or_refund': local_grants,
        'open_images': table_count(db, known, 'entitlement_reservations',
            "kind='image_credit' AND state IN ('reserved','submitting','uncertain')"),
        'payment_target_bound': 'live_payment_scope' in known and 'payment_write_guard' in known,
        'cutover_marker': 'image_rights_cutover' in known,
    }


def inspect_register(db):
    by_channel = {channel: {'lots': count, 'imported_units': units, 'restricted_units': restricted}
                  for channel, count, units, restricted in db.execute("""
        SELECT channel, count(*), sum(quantity), sum(CASE WHEN bucket='restricted' THEN quantity ELSE 0 END)
        FROM image_lots GROUP BY channel ORDER BY channel""")}
    return {'sources': by_channel, 'totals_before_link_and_spend': True,
            'imported_channels': db.execute('SELECT count(*) FROM image_imports').fetchone()[0]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-db', required=True, type=Path)
    parser.add_argument('--web-db', required=True, type=Path)
    parser.add_argument('--register', type=Path)
    parser.add_argument('--verify-import', action='store_true',
                        help='compare gross source units on the offline copy immediately after import')
    args = parser.parse_args()
    if args.verify_import and args.register is None:
        parser.error('--verify-import requires the image register')
    paths = [path.resolve() for path in (args.max_db, args.web_db, args.register) if path is not None]
    if len(set(paths)) != len(paths):
        parser.error('MAX, Web and the register must be separate files')
    with database(args.max_db) as db:
        source_max = inspect_max(db)
    with database(args.web_db) as db:
        source_web = inspect_web(db)
    report = {'max': source_max, 'web': source_web}
    if args.register:
        with database(args.register) as db:
            report['register'] = inspect_register(db)
    if args.verify_import:
        max_rights = report['register']['sources'].get('max', {})
        web_rights = report['register']['sources'].get('web', {})
        report['source_totals_match'] = (
            report['register']['imported_channels'] == 2
            and source_max['cutover_marker'] and source_web['cutover_marker']
            and not source_max['invalid_balances']
            and max_rights.get('imported_units', 0) == source_max['ordinary_units'] + source_max['promo_units']
            and max_rights.get('restricted_units', 0) == source_max['promo_units']
            and web_rights.get('imported_units', 0) == source_web['stored_unspent_units_before_expiry_or_refund'])
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 2 if report.get('source_totals_match') is False else 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, sqlite3.Error):
        raise SystemExit('Inventory stopped. Check database paths, read access and schema.') from None
