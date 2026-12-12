"""Inventory schema fields and exact scalar matches on off-host SQLite copies."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat

RULES = {
    'accounts': {'id': 'case_and_order_join'},
    'account_identities': {'provider_subject': 'authentication_or_link', 'account_id': 'case_and_order_join'},
    'auth_sessions': {'account_id': 'authentication', 'token_hash': 'authentication'},
    'auth_challenges': {'email': 'authentication', 'email_key': 'authentication', 'code_mac': 'authentication'},
    'auth_rate_limits': {'subject_hash': 'limited_security_retention'},
    'account_link_operations': {'account_id': 'link_evidence','max_user_id': 'link_minimization',
                                'session_id': 'link_minimization','code_mac': 'link_minimization'},
    'account_subject_native': {'max_user_id': 'case_evidence','identity_sha256': 'case_evidence'},
    'max_subject_events': {'user_id': 'case_evidence','operation': 'case_evidence','evidence': 'case_evidence'},
    'users': {'user_id': 'native_identity_or_finance','free_trial_used': 'native_trial',
              'balance': 'financial_evidence','promo_image_balance': 'financial_evidence'},
    'image_trials': {'member': 'trial_identity'},
    'image_changes': {'id': 'classify_by_action','member': 'classify_by_action',
                      'subject': 'classify_by_action','facts': 'journal_evidence'},
    'image_lots': {'id': 'classify_by_bucket','member': 'classify_by_bucket','purchase': 'financial_evidence'},
    'image_trial_restrictions': {'member': 'limited_legal_retention'},
    'image_trial_erasure_pending': {'member': 'temporary_migration_guard'},
    'image_trial_erasure_events': {'operation': 'opaque_execution_evidence'},
}
FINANCIAL = frozenset({
    'image_purchases','image_refunds','image_historical_scopes','image_historical_transfers',
    'image_reservations','image_allocations','entitlement_events','entitlement_grants','entitlement_ledger',
    'entitlement_reservations','entitlement_allocations','receipts','authority','order_claims',
    'reconciliation_required','operator_decisions','manual_recoveries','payment_target_events',
    'witnessed_registry','checkpoint','operators','web_verified_refunds','web_payment_orders',
    'payment_orders','photo_orders','ded_moroz_payments','cartoon_orders','musical_orders',
    'audio_orders','animation_orders',
})
KEYS = frozenset({'user_id','account_id','owner','owner_id','subject','subject_id','member','web','max',
                  'email','provider_subject','max_user_id','actor','customer','id','recipient','recipient_id'})


def quoted(name):
    return '"' + name.replace('"','""') + '"'


def inventory(path, keys):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError('Use absolute canonical paths for authorised offline copies.')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        fields = []
        for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
            columns = db.execute('SELECT name,type FROM pragma_table_xinfo(?) ORDER BY cid', (table,))
            for column, declared in columns:
                classification = RULES.get(table, {}).get(column)
                if classification is None:
                    classification = 'financial_evidence' if table in FINANCIAL else 'review'
                count = None
                if keys and (column in KEYS or column in RULES.get(table, {})):
                    source = quoted(column)
                    binds = ','.join('?' for _ in keys)
                    count, = db.execute(f'SELECT count(*) FROM {quoted(table)} WHERE CAST({source} AS TEXT) IN ({binds})',
                                        keys).fetchone()
                fields.append({'table':table,'column':column,'type':declared,'classification':classification,
                               'exact_matches':count})
        return fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', action='append', required=True, help='ROLE=/absolute/path/to/offline-copy.sqlite3')
    parser.add_argument('--private-keys', type=Path, help='Private JSON array of exact scalar values. Never printed.')
    args = parser.parse_args()
    keys = ()
    if args.private_keys:
        descriptor = os.open(args.private_keys, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > 8192):
                parser.error('Supply a bounded private key list owned by the operator.')
            body = stream.read(8193)
        if len(body) > 8192:
            parser.error('The key list is too large.')
        source = json.loads(body)
        if not isinstance(source, list) or not 1 <= len(source) <= 16 or any(
                type(value) not in (str,int) or not 1 <= len(str(value)) <= 256 for value in source):
            parser.error('Supply a bounded list of exact scalar values.')
        keys = tuple(map(str,source))
    result = {}
    for value in args.db:
        role, delimiter, name = value.partition('=')
        if not delimiter or not role.isascii() or not role.replace('_','').isalnum() or role in result:
            parser.error('Supply distinct technical role names.')
        result[role] = inventory(Path(name), keys)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
