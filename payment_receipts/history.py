"""Read-only inventory and attested historical import for synthetic MAX histories."""

import argparse
import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass
import hmac
import json
from pathlib import Path

import aiosqlite

from database import AUDIO_TARIFFS, CARTOON_TARIFFS, PHOTO_TARIFFS, MUSICAL_TARIFFS
from payment_identity import PaymentReference
from prodamus import PACKAGES
from payment_identity_store import MAX_TABLES, _legacy_identity

from .operator import VerifiedEvidence, comparable_order, evidence_tag
from .registry import Observation, fingerprint, technical


PAID = frozenset({'paid', 'manual', 'completed'})
UNSAFE = frozenset({'duplicate_record', 'receipt_in_multiple_products', 'multiple_receipts_for_order',
                    'missing_receipt', 'unverified_owner', 'status_conflict', 'right_mismatch',
                    'invalid_tariff', 'unlinked_recovery'})
MAX_ROWS = 100_000


@dataclass(frozen=True)
class Finding:
    order_num: str | None
    receipt: str | None
    product: str
    categories: tuple[str, ...]


async def _fetch(db, statement):
    async with db.execute(statement) as cursor:
        rows = await cursor.fetchmany(MAX_ROWS + 1)
    if len(rows) > MAX_ROWS:
        raise ValueError('Synthetic audit capacity exceeded')
    return rows


async def audit_history(path: Path):
    # Refuse ordinary MAX files and open the snapshot read-only before examining values.
    from .registry import verify_private_file

    verify_private_file(path)
    async with aiosqlite.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = aiosqlite.Row
        if len(await _fetch(db, 'SELECT identity FROM synthetic_payment_scope')) != 1:
            raise ValueError('Marked synthetic history required')
        await db.execute('BEGIN')
        users = dict(await _fetch(db, 'SELECT user_id,total_purchases FROM users'))
        recoveries = await _fetch(db, 'SELECT provider_payment_id,photo_order_id,user_id,bonus_credits FROM payment_recoveries')
        children = {(row[0], row[1], row[2]) for row in await _fetch(
            db, 'SELECT id,user_id,payment_order_id FROM ded_moroz_orders',
        )}
        records = [(table, product, dict(row)) for table, product in MAX_TABLES.items()
                   for row in await _fetch(db, f'SELECT * FROM {table}')]

    by_order = defaultdict(list)
    by_receipt = defaultdict(list)
    photos = {}
    for table, product, row in records:
        by_order[row['order_id']].append(row)
        if row['provider_payment_id']:
            by_receipt[row['provider_payment_id']].append(product)
        if product == 'photo':
            photos[row['order_id']] = row
    linked, orphan = {}, []
    recovery_receipts = defaultdict(set)
    for row in recoveries:
        receipt, order_num, owner, bonus = tuple(row)
        photo = photos.get(order_num)
        recovery_receipts[order_num].add(receipt)
        if (photo and photo['user_id'] == owner and photo['provider_payment_id'] == receipt
                and photo['status'] == 'paid' and photo['paid_at'] and bonus == 1):
            linked[order_num] = receipt
        else:
            orphan.append(Finding(_technical(order_num), _technical(receipt), 'photo_recovery', ('unlinked_recovery',)))
    linked_receipts = {receipt for receipt in linked.values()}
    orphan_receipts = {row.receipt for row in orphan if row.receipt is not None}
    findings = []
    for _, product, row in records:
        order_num, receipt = row['order_id'], row['provider_payment_id']
        state, owner = row['status'], row['user_id']
        tags = set()
        paid = state in PAID
        if (row.get('is_admin') or row.get('promo_bonus')) and not receipt:
            tags.add('free_entitlement')
        else:
            if len(by_order[order_num]) > 1:
                tags.add('duplicate_record')
            refs = {item['provider_payment_id'] for item in by_order[order_num] if item['provider_payment_id']}
            if len(refs | recovery_receipts[order_num]) > 1:
                tags.add('multiple_receipts_for_order')
            if receipt and len(by_receipt[receipt]) > 1:
                tags.add('receipt_in_multiple_products' if len(set(by_receipt[receipt])) > 1 else 'duplicate_record')
            if receipt in orphan_receipts or (receipt in linked_receipts and order_num not in linked):
                tags.add('unlinked_recovery')
            if paid and not technical(receipt):
                tags.add('missing_receipt')
            if type(owner) is not int or owner <= 0 or paid and owner not in users:
                tags.add('unverified_owner')
            if (paid and not row['paid_at']) or (not paid and (receipt or row['paid_at'])):
                tags.add('status_conflict')
            if paid and (
                users.get(owner) == 0
                or product == 'photo' and row['generation_status'] == 'awaiting_payment'
                or product == 'ded_moroz' and (row['claimed_id'], owner, order_num) not in children
            ):
                tags.add('right_mismatch')
            if order_num in linked:
                tags.add('manual_recovery')
            try:
                saved = _legacy_identity(product, row)
                comparable_order(saved.identity, saved.legacy_max, 'fixture.payform.invalid')
            except (ValueError, KeyError, TypeError):
                tags.add('invalid_tariff')
            else:
                if _legacy_tariff(product, row, saved.identity):
                    tags.add('historical_or_promotional_tariff')
            if not tags.intersection(UNSAFE):
                tags.add('unique_paid' if paid else 'unpaid')
        findings.append(Finding(_technical(order_num), _technical(receipt), product, tuple(sorted(tags))))
    return tuple(findings + orphan)


def _legacy_tariff(product, row, order):
    if (row.get('promo_token') or row.get('sale_campaign')
            or order.sku.startswith(('promo1111_', 'promo_'))):
        return True
    rates = {
        'photo': (PHOTO_TARIFFS, 'tariff'), 'cartoon': (CARTOON_TARIFFS, 'tariff'),
        'musical': (MUSICAL_TARIFFS, 'tariff'), 'audio': (AUDIO_TARIFFS, 'audio_format'),
        'credits': (PACKAGES, 'credits'),
    }
    if product in rates:
        catalog, field = rates[product]
        return catalog.get(row[field]) != (order.amount_kopecks, order.product_name)
    return False


def _technical(value):
    return value if technical(value) else None


async def import_history(scope, actor, token, attestations):
    """Import one attested native receipt per transaction. Never invoke a target writer."""
    if scope.witness is None:
        raise PermissionError('Historical import requires the independent authority')
    await asyncio.to_thread(scope.witness.authorize_operator, actor, token)
    await scope._verify_scope()
    findings = await audit_history(scope.max_path)
    by_receipt = defaultdict(list)
    for finding in findings:
        by_receipt[finding.receipt].append(finding)

    count = 0
    for evidence, tag in attestations:
        if (type(evidence) is not VerifiedEvidence or evidence.outcome != 'historical_paid'
                or not isinstance(tag, str) or not tag.isascii()
                or not hmac.compare_digest(evidence_tag(scope.witness, evidence), tag)):
            raise PermissionError('Verified historical evidence required')
        reference = PaymentReference(scope.form.merchant_id, evidence.receipt or '')
        records = by_receipt[evidence.receipt]
        hold = f'historical_{records[0].categories[0]}' if records else 'historical_unresolved'
        safe = len(records) == 1 and 'unique_paid' in records[0].categories and not UNSAFE.intersection(records[0].categories)
        if not safe or records[0].order_num != evidence.order_num:
            await scope.registry.hold(reference, evidence.order_num, hold, evidence.event_key)
            continue
        found = await scope.orders.lookup(evidence.order_num, reference)
        order = found.matches[0].identity if len(found.matches) == 1 else None
        if (order is None or order.channel != 'max' or
                (order.owner, order.amount_kopecks, order.currency) != (
                    evidence.owner, evidence.amount_kopecks, evidence.currency,
                ) or len(found.native_bindings) != 1 or found.native_bindings[0].reference != reference):
            await scope.registry.hold(reference, evidence.order_num, 'historical_evidence_mismatch', evidence.event_key)
            continue

        def already(db, _):
            existing = scope.registry._execution(db, reference)
            return bool(existing and existing['state'] == 'settled'
                        and (existing['order_num'], existing['snapshot']) == (order.order_num, order.snapshot))

        if await scope.registry._run(already):
            continue
        # Matches the immutable facts used for native success by the webhook.
        event = fingerprint(order.order_num, 'success', order.snapshot, order.amount_kopecks,
                            order.currency, None, None, None)
        if await scope.registry.accept(Observation(reference, order.order_num, event, order, historical=True)) == 'settled':
            count += 1
    return count


def main():
    parser = argparse.ArgumentParser(description='Read-only audit of a marked synthetic MAX database')
    parser.add_argument('database', type=Path)
    args = parser.parse_args()
    print(json.dumps([asdict(row) for row in asyncio.run(audit_history(args.database.absolute()))], ensure_ascii=False))


if __name__ == '__main__':
    main()
