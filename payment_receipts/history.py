"""Read-only dry run against the actual table shapes in the isolated MAX rehearsal."""

from collections import Counter
from dataclasses import dataclass

from accounts.storage import connect
from entitlements.repository import rows
from prodamus import PACKAGES, validate_stored_order
from .max_rehearsal import TABLES, SyntheticMAX, order_shape, settled_native
from .registry import TOKEN, fingerprint

MAX_SCAN = 100_000


@dataclass(frozen=True)
class Finding:
    source: str
    reference: str
    outcome: str


def status_for(table, row, duplicate, order_ambiguous, incomplete, disputed, evidence):
    receipt = row['provider_payment_id']
    if order_ambiguous:
        return 'ambiguous'
    if duplicate:
        return 'duplicate'
    if not receipt:
        return 'missing_receipt' if row['status'] != 'pending' and not row.get('is_admin') else 'unconfirmed'
    if not isinstance(receipt, str) or not TOKEN.fullmatch(receipt) or disputed:
        return 'ambiguous'
    try:
        validate_stored_order(row)
        if type(row['amount_kopecks']) is not int or not 0 < row['amount_kopecks'] < 10**12:
            return 'amount_mismatch'
        if table == 'payment_orders' and not row.get('sale_campaign'):
            package = row['package_id'] or f"package_{row['credits']}"
            if package == f"package_{row['credits']}" and row['amount_kopecks'] != PACKAGES[row['credits']][0]:
                return 'amount_mismatch'
            if package == 'promo_3' and (row['credits'], row['amount_kopecks']) != (3,14900):
                return 'amount_mismatch'
        if evidence is not None and receipt in evidence and evidence[receipt] != (row['amount_kopecks'], 'RUB'):
            return 'amount_mismatch'
    except (ValueError, KeyError, TypeError):
        return 'amount_mismatch'
    if incomplete or not settled_native(row, receipt):
        return 'settlement_incomplete'
    return 'historical_candidate'


async def dry_run(maximum, *, verified_amounts=None):
    if type(maximum) is not SyntheticMAX:
        raise ValueError('Only provisioned synthetic MAX copies are supported')
    findings = []
    records = []
    async with connect(maximum.path, 3, readonly=True) as db:
        await maximum.verify_db(db)
        await db.execute('BEGIN')
        for table in TABLES:
            remaining = MAX_SCAN - len(records)
            table_rows = await rows(db, f'SELECT * FROM {table} ORDER BY order_id LIMIT ?', (remaining + 1,))
            if len(table_rows) > remaining:
                raise ValueError('TEST history scan capacity exceeded')
            records.extend((table, order_shape(table, row)) for row in table_rows)
        receipt_counts = Counter(row['provider_payment_id'] for _, row in records if row['provider_payment_id'])
        order_counts = Counter(row['order_id'] for _, row in records)
        recovery_rows = await rows(db, '''SELECT provider_payment_id,user_id,photo_order_id FROM payment_recoveries
            ORDER BY provider_payment_id LIMIT ?''', (MAX_SCAN + 1,))
        if len(recovery_rows) > MAX_SCAN:
            raise ValueError('TEST history scan capacity exceeded')
        photos = {row['order_id']: row for table, row in records if table == 'photo_orders'}
        disputed = set()
        for row in recovery_rows:
            photo = photos.get(row['photo_order_id'])
            attached = (photo and photo['user_id'] == row['user_id']
                        and photo['provider_payment_id'] == row['provider_payment_id'])
            if not attached:
                disputed.add(row['provider_payment_id'])
            findings.append(Finding('payment_recoveries', fingerprint(row['provider_payment_id'])[:16],
                                    'linked_recovery' if attached else 'ambiguous'))
        children = await rows(db, 'SELECT id,user_id,payment_order_id FROM ded_moroz_orders LIMIT ?', (MAX_SCAN + 1,))
        if len(children) > MAX_SCAN:
            raise ValueError('TEST history scan capacity exceeded')
        confirmed_ded = {(r['id'],r['user_id'],r['payment_order_id']) for r in children}
        for table, row in records:
            incomplete = ((table == 'photo_orders' and row['generation_status'] == 'awaiting_payment')
                          or (table == 'ded_moroz_payments' and
                              (row['claimed_id'],row['user_id'],row['order_id']) not in confirmed_ded))
            status = status_for(table, row, receipt_counts[row['provider_payment_id']] > 1,
                                order_counts[row['order_id']] > 1, incomplete,
                                row['provider_payment_id'] in disputed, verified_amounts)
            findings.append(Finding(table, fingerprint(table,row['order_id'])[:16], status))
    return {'counts': dict(Counter(item.outcome for item in findings)), 'items': tuple(findings)}
