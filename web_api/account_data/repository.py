"""Bounded TEST snapshot reads with opaque owner- and collection-scoped cursors."""
import base64
import binascii
from contextlib import asynccontextmanager
import hashlib
import hmac
import struct
from uuid import UUID

from accounts.storage import connect
from web_api.security import APIError
from .orders import SOURCES, SOURCE_PRODUCTS, project_status

SNAPSHOT_VERSION = 'account-data-test-v1'


async def rows(db, query, values=()):
    cursor = await db.execute(query, values)
    return [dict(row) for row in await cursor.fetchall()]


async def one(db, query, values=()):
    cursor = await db.execute(query, values)
    row = await cursor.fetchone()
    return dict(row) if row is not None else None


class Cursor:
    def __init__(self, secret):
        self.secret = secret

    def _sign(self, owner, scope, position):
        return hmac.digest(self.secret, f'account-data:{owner}:{scope}:'.encode() + position, hashlib.sha256)

    def encode(self, owner, scope, ordinal, ref):
        position = struct.pack('!Q', ordinal) + UUID(ref).bytes
        return base64.urlsafe_b64encode(position + self._sign(owner, scope, position)).decode().rstrip('=')

    def decode(self, owner, scope, token):
        try:
            decoded = base64.b64decode(token + '=' * (-len(token) % 4), altchars=b'-_', validate=True)
            if (len(decoded) != 56 or
                    base64.urlsafe_b64encode(decoded).decode().rstrip('=') != token or
                    not hmac.compare_digest(decoded[24:], self._sign(owner, scope, decoded[:24]))):
                raise ValueError()
            ordinal = struct.unpack('!Q', decoded[:8])[0]
            if ordinal >= 2**63:
                raise ValueError()
            return ordinal, str(UUID(bytes=decoded[8:24]))
        except (ValueError, binascii.Error, UnicodeError):
            raise APIError(422, 'invalid_cursor') from None


# Checkout history is a SQL projection of the canonical rows. It cannot
# outlive or get out of sync with a second Web order table.
def core_orders():
    from web_payment_checkout import CHECKOUT_TTL

    return f"""(SELECT * FROM account_data_orders
        UNION ALL SELECT substr(o.order_num,5), o.owner, coalesce(a.started_at,t.deadline-{CHECKOUT_TTL}),
         'web_payment_orders', o.order_num, o.product, o.product_name,
         strftime('%Y-%m-%dT%H:%M:%SZ', coalesce(a.started_at,t.deadline-{CHECKOUT_TTL}), 'unixepoch')
    FROM web_payment_orders o JOIN web_checkout_terms t USING(order_num)
    LEFT JOIN web_payment_link_attempts a USING(order_num))"""


class Snapshot:
    def __init__(self, path, secret, *, working=False):
        self.path = path
        self.working = working
        self.cursor = Cursor(secret)
        self.core_orders = False

    @asynccontextmanager
    async def read(self, owner):
        async with connect(self.path, 1, readonly=True) as db:
            await db.execute('PRAGMA query_only=ON')
            await db.execute('BEGIN')
            if self.working:
                from .workspace import WORKING_FORMAT

                marker = await one(db, 'SELECT version FROM account_data_working_format')
                identity = await one(db, 'SELECT NULL AS native_owner FROM accounts WHERE id=?', (owner,))
                expected = WORKING_FORMAT
            else:
                marker = await one(db, 'SELECT version FROM account_data_test_format')
                identity = await one(db, '''SELECT s.native_owner FROM accounts a
                    LEFT JOIN account_data_owners s ON s.account_id=a.id WHERE a.id=?''', (owner,))
                expected = SNAPSHOT_VERSION
            if identity is None or marker != {'version': expected}:
                raise APIError(503, 'account_data_unavailable')
            yield db, identity['native_owner']

    async def page(self, db, owner, collection, limit, token, *, product=None):
        table = self._table(collection)
        scope = collection + ':' + (product or '')
        terms = ['account_id=?']
        values = [owner]
        if product is not None:
            terms.append('product=?')
            values.append(product)
        if token is not None:
            ordinal, ref = self.cursor.decode(owner, scope, token)
            terms.append('(ordinal,public_id)<(?,?)')
            values.extend((ordinal, ref))
        items = await rows(db, f"SELECT * FROM {table} WHERE {' AND '.join(terms)} "
                           "ORDER BY ordinal DESC,public_id DESC LIMIT ?", (*values, limit + 1))
        next_cursor = None
        if len(items) > limit:
            del items[limit:]
            last = items[-1]
            next_cursor = self.cursor.encode(owner, scope, last['ordinal'], last['public_id'])
        return items, next_cursor

    def _table(self, collection):
        orders = core_orders() if self.core_orders else 'account_data_orders'
        return {'orders': orders, 'works': 'account_data_works'}[collection]

    async def item(self, db, owner, collection, ref):
        table = self._table(collection)
        data = await one(db, f'SELECT * FROM {table} WHERE account_id=? AND public_id=?', (owner, ref))
        if data is None:
            raise APIError(404, 'not_found')
        return data


async def order_status(db, entry, native_owner):
    table = entry['source']
    if table == 'web_fulfillment_orders':
        from commercial_catalog import FULFILLMENT_CATEGORIES, FULFILLMENT_PRODUCTS

        record = await one(db, '''SELECT f.stage,f.product,EXISTS(SELECT 1 FROM web_fulfillment_slots s
            WHERE s.order_id=f.id AND s.state IN ('held','failed')) AS needs_review
            FROM web_fulfillment_orders f WHERE f.id=? AND f.owner=?''', (entry['source_ref'], entry['account_id']))
        if (not record or entry['source_ref'] != entry['public_id'] or entry['product'] !=
                FULFILLMENT_CATEGORIES.get(FULFILLMENT_PRODUCTS.get(record['product']))):
            return 'needs_review', False
        if record['needs_review']:
            return 'needs_review', True
        return {'draft':'awaiting_payment','processing':'running','manual':'running','ready':'ready','expired':'cancelled'}[record['stage']], True
    if table == 'web_service_drafts':
        if entry['source_ref'] != entry['public_id']:
            return 'needs_review', False
        record = await one(db, 'SELECT stage,product FROM web_service_drafts WHERE id=? AND owner=?',
                           (entry['source_ref'], entry['account_id']))
        scope = {'song_short': 'songs', 'song_full': 'songs', 'musical_direct': 'musical-postcards',
                 'musical_upsell': 'musical-postcards'}
        if not record or entry['product'] != scope.get(record['product']):
            return 'needs_review', False
        return {'review': 'awaiting_payment', 'checkout': 'awaiting_payment', 'queued': 'queued',
                'submitting': 'running', 'polling': 'running', 'ready': 'ready',
                'held': 'needs_review', 'failed': 'needs_review'}[record['stage']], True
    if table == 'web_postcards':
        if entry['source_ref'] != entry['public_id']:
            return 'needs_review', False
        record = await one(db, 'SELECT * FROM web_postcards WHERE owner=? AND id=?',
                           (entry['account_id'], entry['source_ref']))
        if record is None or entry['product'] != ('vision-board' if record.get('product') == 'vision_board' else 'postcards'):
            return 'needs_review', False
        state = record['state']
        if record.get('editor'):
            if record['cancelled'] or (state == 'draft' and record['expires'] <=
                                       (await one(db, 'SELECT unixepoch() AS now'))['now']):
                return 'cancelled', True
            job = await one(db, 'SELECT state,error FROM web_postcard_jobs WHERE draft_id=? AND owner=?',
                            (record['id'], record['owner']))
            if job and job['error']:
                return ('failed' if job['error'] == 'dispatch_not_started' else 'needs_review'), True
            if job and job['state'] in ('queued', 'running'):
                return job['state'], True
        return {'draft': 'queued', 'running': 'running', 'blocked': 'needs_review',
                'unknown': 'needs_review', 'ready': 'ready'}[state], True
    if entry['product'] not in SOURCE_PRODUCTS.get(table, ()):
        return 'needs_review', False
    key = entry['source_ref']
    row = await one(db, f"SELECT {','.join(SOURCES[table])} FROM {table} WHERE user_id=? AND order_id=?",
                    (native_owner, key))
    related = ()
    if row is None:
        return 'needs_review', False
    if table == 'photo_orders':
        related = await rows(db, 'SELECT slot,delivered FROM photo_results WHERE order_id=? LIMIT 8', (key,))
    elif table == 'animation_orders':
        related = await rows(db, '''SELECT status,slot,NULLIF(task_id,'') IS NOT NULL AS has_task,user_id=? AS matches_owner
                                FROM animation_jobs WHERE order_id=? LIMIT 6''', (native_owner, key))
    elif table == 'ded_moroz_payments' and row['claimed_id']:
        related = await rows(db, 'SELECT status,notified,(output_path IS NOT NULL OR output_url IS NOT NULL) '
                             'AS has_result FROM ded_moroz_orders WHERE id=? AND user_id=? AND payment_order_id=?',
                             (row['claimed_id'], native_owner, key))
    return project_status(table, row, related), True
