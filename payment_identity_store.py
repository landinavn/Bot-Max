"""SQLite order identity sources. Existing MAX tables are opened read-only."""

from pathlib import Path
import re
from uuid import UUID, uuid4

import aiosqlite

from payment_identity import (
    MAX_LEGACY_VERSION, OrderEvidence, OrderIdentity, OrderLookup, PaymentReference, ReceiptBinding, valid_reference,
)

WEB_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_payment_orders (
    order_num TEXT PRIMARY KEY NOT NULL,
    channel TEXT NOT NULL CHECK(channel = 'web'),
    owner TEXT NOT NULL,
    product TEXT NOT NULL,
    sku TEXT NOT NULL,
    offer_version TEXT NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks > 0),
    currency TEXT NOT NULL CHECK(currency = 'RUB'),
    product_name TEXT NOT NULL
) STRICT
"""

MAX_TABLES = {
    'payment_orders': 'credits',
    'photo_orders': 'photo',
    'audio_orders': 'audio',
    'musical_orders': 'musical',
    'cartoon_orders': 'cartoon',
    'animation_orders': 'animation',
    'ded_moroz_payments': 'ded_moroz',
}
MAX_COLUMNS = (
    'order_id,user_id,amount_kopecks,product_name,status,provider_payment_id,'
    'sale_campaign,sale_base_amount,sale_created_at'
)
REPEAT_COLUMNS = 'tariff,promo_token,promo_base_amount_kopecks,promo_base_product_name'
MAX_PRODUCT_COLUMNS = {
    'credits': 'credits,package_id,promo1111_expires_at,promo_campaign_id',
    'photo': REPEAT_COLUMNS,
    'audio': 'audio_format',
    'musical': REPEAT_COLUMNS,
    'cartoon': REPEAT_COLUMNS,
    'animation': 'tariff,credits,package_id,quantity,is_admin',
    'ded_moroz': 'credits,package_id,variant,children_count',
}
OFFER_TOKEN = re.compile(r'[A-Za-z0-9_.:-]{1,120}')


class WebOrderStore:
    """Persists the immutable checkout snapshot chosen by trusted server code."""

    def __init__(self, path: Path):
        self.path = path.resolve()

    async def install(self) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(WEB_SCHEMA)
            await db.commit()

    async def create(
        self, owner: str, *, product: str, sku: str, offer_version: str,
        amount_kopecks: int, currency: str, product_name: str,
    ) -> OrderIdentity:
        order = self._new_order(owner, product=product, sku=sku, offer_version=offer_version,
                                amount_kopecks=amount_kopecks, currency=currency, product_name=product_name)
        async with aiosqlite.connect(self.path.as_uri() + '?mode=rw', uri=True) as db:
            await self._insert_order(db, order)
            await db.commit()
        return order

    @staticmethod
    def _new_order(
        owner: str, *, product: str, sku: str, offer_version: str,
        amount_kopecks: int, currency: str, product_name: str,
    ) -> OrderIdentity:
        if not isinstance(owner, str) or str(UUID(owner)) != owner:
            raise ValueError('Canonical Web account ID required')
        if any(not isinstance(value, str) or not OFFER_TOKEN.fullmatch(value)
               for value in (product, sku, offer_version)):
            raise ValueError('Invalid Web product, SKU or offer version')
        if type(amount_kopecks) is not int or not 0 < amount_kopecks < 10**11 or currency != 'RUB':
            raise ValueError('Invalid Web price or currency')
        if not isinstance(product_name, str) or not 0 < len(product_name) <= 256 or not product_name.isprintable():
            raise ValueError('Invalid Web product name')

        return OrderIdentity(f'web-{uuid4()}', 'web', owner, product, sku, offer_version,
                             amount_kopecks, currency, product_name)

    @staticmethod
    async def _insert_order(db, order) -> None:
        await db.execute(
            '''INSERT INTO web_payment_orders
               (order_num,channel,owner,product,sku,offer_version,amount_kopecks,currency,product_name)
               VALUES (?,?,?,?,?,?,?,?,?)''',
            (order.order_num, order.channel, order.owner, order.product, order.sku, order.offer_version,
             order.amount_kopecks, order.currency, order.product_name),
        )

    async def get(self, order_num: str) -> OrderIdentity | None:
        async with aiosqlite.connect(self.path.as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT order_num,channel,owner,product,sku,offer_version,amount_kopecks,currency,product_name
                   FROM web_payment_orders WHERE order_num=?""",
                (order_num,),
            ) as cursor:
                row = await cursor.fetchone()
        return OrderIdentity(**dict(row)) if row else None


class SqliteOrderSource:
    def __init__(self, max_path: Path, web: WebOrderStore):
        self.max_path = max_path.resolve()
        self.web = web

    async def lookup(self, order_num, reference) -> OrderLookup:
        matches = []
        bindings = set()
        async with aiosqlite.connect(self.max_path.as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = aiosqlite.Row
            await db.execute('BEGIN')
            for table, product in MAX_TABLES.items():
                columns = MAX_COLUMNS + ',' + MAX_PRODUCT_COLUMNS[product]
                async with db.execute(
                    f'SELECT {columns} FROM {table} WHERE order_id=?', (order_num,),
                ) as cursor:
                    row = await cursor.fetchone()
                if row is not None:
                    matches.append(_legacy_identity(product, row))
                    _add_binding(bindings, row['provider_payment_id'], order_num)

                async with db.execute(
                    f'SELECT order_id FROM {table} WHERE provider_payment_id=?', (reference.provider_payment_id,),
                ) as cursor:
                    for used in await cursor.fetchall():
                        bindings.add((reference.provider_payment_id, used['order_id']))

            async with db.execute(
                """SELECT provider_payment_id,photo_order_id FROM payment_recoveries
                   WHERE provider_payment_id=? OR photo_order_id=?""", (reference.provider_payment_id, order_num),
            ) as cursor:
                for recovery in await cursor.fetchall():
                    _add_binding(bindings, recovery['provider_payment_id'],
                                 recovery['photo_order_id'])

        web = await self.web.get(order_num)
        if web is not None:
            matches.append(OrderEvidence(web))
        return OrderLookup(tuple(matches), tuple(
            ReceiptBinding(PaymentReference(reference.merchant_id, payment_id), linked_order, 'success')
            for payment_id, linked_order in sorted(bindings)
        ))


def _add_binding(bindings, payment_id, order_num):
    if valid_reference(payment_id):
        bindings.add((payment_id, order_num))


def _legacy_identity(product, row):
    saved = dict(row, order_type=product)
    if product not in {'credits', 'animation', 'ded_moroz'}:
        saved['credits'] = 0
        if product == 'audio':
            saved['package_id'] = ('audio_gift_first' if saved['amount_kopecks'] == 39200
                                   else 'audio_' + saved['audio_format'])
        else:
            prefix = 'music' if product == 'musical' else product
            saved['package_id'] = f"{prefix}_{saved['tariff']}"
    identity = OrderIdentity(
        saved['order_id'], 'max', str(saved['user_id']), product,
        saved['package_id'] or f"package_{saved['credits']}", MAX_LEGACY_VERSION,
        saved['amount_kopecks'], 'RUB', saved['product_name'],
    )
    return OrderEvidence(identity, saved)
