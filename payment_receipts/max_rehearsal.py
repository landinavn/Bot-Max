"""Replay the real MAX settlement functions against an explicitly provisioned TEST DB."""

from contextlib import closing
from pathlib import Path
import os
import sqlite3

from accounts.storage import connect
from entitlements.repository import one
import database
from ded_moroz_sales import mark_paid as mark_ded_paid
from prodamus import _validate_customer_metadata, validate_stored_order
from .protocol import Merchant, matches_product
from .registry import ReceiptRegistry, RegistryUnavailable, Purchase, private_file, technical

MAX_DB = 'max-payment-rehearsal-test.sqlite3'
TEST_APP_ID = 0x42504D31
TABLES = {
    'payment_orders': 'credits',
    'photo_orders': 'photo',
    'audio_orders': 'audio',
    'musical_orders': 'musical',
    'cartoon_orders': 'cartoon',
    'animation_orders': 'animation',
    'ded_moroz_payments': 'ded_moroz',
}


def order_shape(table, raw):
    row = dict(raw)
    kind = TABLES[table]
    row['order_type'] = kind
    if kind not in ('credits', 'animation','ded_moroz'):
        row['credits'] = 0
        if kind == 'audio':
            row['package_id'] = 'audio_gift_first' if row['amount_kopecks'] == 39200 else 'audio_' + row['audio_format']
        else:
            prefix = 'music' if kind == 'musical' else kind
            row['package_id'] = f"{prefix}_{row['tariff']}"
    return row


def purchase_for(row):
    units = row['quantity'] if row['order_type'] == 'animation' else row['credits']
    return Purchase('max', row['order_type'], row['order_id'], str(row['user_id']),
                    row['amount_kopecks'], 'RUB', row['product_name'],
                    row['package_id'] or f"package_{row['credits']}", 'saved-max-order', units)


def settled_native(row, receipt):
    status = row['status']
    return row['provider_payment_id'] == receipt and bool(row['paid_at']) and (
        status == 'paid' or row['order_type'] == 'cartoon' and status in ('manual','completed'))


class SyntheticMAX:
    def __init__(self, registry, merchant):
        if type(registry) is not ReceiptRegistry or type(merchant) is not Merchant:
            raise ValueError('Expected isolated MAX rehearsal authority')
        self.registry, self.merchant = registry, merchant
        self.path = registry.root / MAX_DB

    async def initialize(self):
        if not os.path.lexists(self.path):
            fd = os.open(self.path, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            await database.init_db(database_path=self.path)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(f'PRAGMA application_id={TEST_APP_ID}')
                db.execute('CREATE TABLE rehearsal_authority(id TEXT NOT NULL PRIMARY KEY)')
                db.execute('INSERT INTO rehearsal_authority VALUES (?)', (self.registry.authority(),))
        async with connect(self.path, 3, readonly=True) as db:
            await self.verify_db(db)

    async def verify_db(self, db):
        private_file(self.path)
        if (await one(db, 'PRAGMA application_id') != {'application_id': TEST_APP_ID} or
                await one(db, 'SELECT id FROM rehearsal_authority') != {'id': self.registry.authority()}):
            raise RegistryUnavailable('Wrong synthetic MAX snapshot')

    async def order(self, identifier):
        async with connect(self.path, 3, readonly=True) as db:
            await self.verify_db(db)
            await db.execute('BEGIN')
            matches = []
            for table in TABLES:
                if (row := await one(db, f'SELECT * FROM {table} WHERE order_id=?', (identifier,))) is not None:
                    matches.append((table, order_shape(table, row)))
        return matches[0] if len(matches) == 1 else (None, None)

    async def receive(self, data, signature):
        notice = self.merchant.verify(data, signature)
        if notice is None:
            return None
        if notice.status != 'success':
            return None
        _, row = await self.order(notice.order_id)
        if row is None:
            return await self.registry.accept(notice, 'max', reason='unknown_max_order')
        purchase = purchase_for(row)
        reason = self.review_reason(row, purchase, notice, data)
        claim = await self.registry.accept(notice, 'max', purchase, reason=reason)
        if claim.state in ('claimed','settlement_pending'):
            await self.finish(claim.key)
        return claim

    @staticmethod
    def review_reason(row, purchase, notice, data):
        try:
            validate_stored_order(row)
            if 'customer_extra' in data:
                _validate_customer_metadata(data, row, purchase.package)
        except (ValueError, TypeError, KeyError):
            return 'purchase_mismatch'
        if (purchase.amount != notice.amount or purchase.currency != notice.currency or
                not matches_product(purchase, data) or
                str(data.get('_param_user_id', purchase.owner)) != purchase.owner or
                str(data.get('_param_credits', row['credits'])) != str(row['credits']) or
                data.get('_param_package_id', purchase.package) != purchase.package):
            return 'purchase_mismatch'
        if row['status'] != 'pending' and not settled_native(row, notice.receipt):
            return 'max_order_already_used'
        if notice.paid_at is None:
            return 'payment_time_unverified'
        return None

    async def finish(self, key):
        saved = await self.registry.set_state(key, 'max', 'claimed', 'settlement_pending')
        if not saved or saved['state'] != 'settlement_pending':
            return
        table, row = await self.order(saved['order_id'])
        if row is None or saved['purchase'] != purchase_for(row).binding:
            await self.registry.set_state(key, 'max', 'settlement_pending', 'reconciliation_required', reason='max_order_changed')
            return

        def verify_order(raw):
            latest = order_shape(table, raw)
            validate_stored_order(latest)
            if (purchase_for(latest).binding != saved['purchase'] or
                    (latest['status'] != 'pending' and not settled_native(latest, saved['receipt']))):
                raise ValueError('MAX order changed')

        if not settled_native(row, saved['receipt']):
            try:
                await self.apply(row, saved['receipt'], verify_order)
            except ValueError:
                await self.registry.set_state(key, 'max', 'settlement_pending', 'reconciliation_required', reason='max_settlement_mismatch')
                return
        _, committed = await self.order(saved['order_id'])
        if not committed or not settled_native(committed, saved['receipt']):
            await self.registry.set_state(key, 'max', 'settlement_pending', 'reconciliation_required', reason='max_unconfirmed')
            return
        await self.registry.set_state(key, 'max', 'settlement_pending', 'settled')

    async def apply(self, row, receipt, verifier):
        options = {'database_path': self.path, 'check_order': verifier}
        functions = {
            'photo': database.mark_photo_paid, 'audio': database.mark_audio_paid, 'musical': database.mark_musical_paid,
            'cartoon': database.mark_cartoon_paid, 'animation': database.mark_animation_paid, 'ded_moroz': mark_ded_paid,
        }
        if row['order_type'] == 'credits':
            return await database.add_credits(row['user_id'],row['credits'],payment_order_id=row['order_id'],
                                              provider_payment_id=receipt, **options)
        return await functions[row['order_type']](row['order_id'], receipt, **options)

    async def resume(self):
        for row in await self.registry.pending('max'):
            await self.finish((row['provider'],row['merchant'],row['receipt']))
