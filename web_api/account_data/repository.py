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


class Snapshot:
    def __init__(self, path, secret):
        self.path = path
        self.cursor = Cursor(secret)

    @asynccontextmanager
    async def read(self, owner):
        async with connect(self.path, 1, readonly=True) as db:
            await db.execute('PRAGMA query_only=ON')
            await db.execute('BEGIN')
            marker = await one(db, 'SELECT version FROM account_data_test_format')
            if marker != {'version': SNAPSHOT_VERSION}:
                raise APIError(503, 'account_data_unavailable')
            identity = await one(db, 'SELECT native_owner FROM account_data_owners WHERE account_id=?', (owner,))
            if identity is None:
                raise APIError(503, 'account_data_unavailable')
            yield db, identity['native_owner']

    async def page(self, db, owner, collection, limit, token, *, product=None):
        table = {'orders': 'account_data_orders', 'works': 'account_data_works'}[collection]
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

    async def item(self, db, owner, collection, ref):
        table = {'orders': 'account_data_orders', 'works': 'account_data_works'}[collection]
        data = await one(db, f'SELECT * FROM {table} WHERE account_id=? AND public_id=?', (owner, ref))
        if data is None:
            raise APIError(404, 'not_found')
        return data


async def order_status(db, entry, native_owner):
    table = entry['source']
    if table in ('web_checkouts', 'web_postcards'):
        if entry['product'] != 'postcards' or entry['source_ref'] != entry['public_id']:
            return 'needs_review', False
        record = await one(db, f'SELECT * FROM {table} WHERE owner=? AND id=?',
                           (entry['account_id'], entry['source_ref']))
        if record is None:
            return 'needs_review', False
        state = record['state']
        if table == 'web_checkouts':
            if state == 'pending' and (await one(db, 'SELECT unixepoch() AS now'))['now'] >= record['expires']:
                return 'cancelled', True
            return {'pending': 'awaiting_payment', 'confirmed': 'needs_review', 'paid': 'paid',
                    'declined': 'cancelled', 'cancelled': 'cancelled', 'expired': 'cancelled'}[state], True
        if record.get('editor'):
            if record['cancelled'] or (state == 'draft' and record['expires'] <=
                                       (await one(db, 'SELECT unixepoch() AS now'))['now']):
                return 'cancelled', True
            job = await one(db, 'SELECT state,error FROM web_postcard_jobs WHERE draft_id=? AND owner=?',
                            (record['id'], record['owner']))
            if job and job['error']:
                return 'needs_review', True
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
