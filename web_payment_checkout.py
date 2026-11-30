"""Synthetic Web checkout on the Payment Core order model. No settlement or live Web transport."""

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest, digest
import json
import time
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import ZoneInfo

from aiohttp import ClientError
import aiosqlite

from payment_identity import OrderIdentity
from payment_identity_store import WEB_SCHEMA, WebOrderStore
from prodamus import checked_payform_link, request_payform_link, signed_link_fields


FORM_HOST = 'fixture.payform.invalid'
FORM = f'https://{FORM_HOST}/'
BROWSER_RETURN = 'https://checkout.botmax.invalid/account'
NOTIFICATION = 'https://payments.botmax.invalid/prodamus/webhook'
CHECKOUT_TTL = 900
PRODUCTS = ('postcard', 'vision_board')
CheckoutState = Literal['awaiting_link', 'link_ready', 'link_unknown', 'expired']

CHECKOUT_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_checkout_terms (
    order_num TEXT PRIMARY KEY NOT NULL REFERENCES web_payment_orders(order_num),
    command_key TEXT UNIQUE NOT NULL,
    credits INTEGER NOT NULL CHECK(credits > 0),
    products TEXT NOT NULL,
    deadline INTEGER NOT NULL
) STRICT
"""
ATTEMPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_payment_link_attempts (
    order_num TEXT PRIMARY KEY NOT NULL REFERENCES web_checkout_terms(order_num),
    binding TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('link_unknown', 'link_ready')),
    link TEXT,
    CHECK((state = 'link_ready') = (link IS NOT NULL))
) STRICT
"""
CHECKOUT_QUERY = """
SELECT o.*, t.credits, t.products, t.deadline, a.binding, a.state, a.link, a.started_at
FROM web_payment_orders AS o
JOIN web_checkout_terms AS t USING (order_num)
LEFT JOIN web_payment_link_attempts AS a USING (order_num)
"""


@dataclass(frozen=True)
class Offer:
    code: str
    credits: int
    amount_kopecks: int
    version: str = 'TEST-postcards-1'
    currency: str = 'RUB'

    @property
    def sku(self):
        return f'{self.version}-{self.code}'

    @property
    def name(self):
        return f'Пакет открыток · {self.credits}'


OFFERS = MappingProxyType({offer.code: offer for offer in (
    Offer('one', 1, 9900), Offer('three', 3, 19900),
    Offer('five', 5, 29900), Offer('fifteen', 15, 79900),
)})


class CheckoutConflict(ValueError):
    """A checkout command cannot be reused for another purchase."""


@dataclass(frozen=True)
class EntitlementIntent:
    """Expected right for a future verified receipt. This is not an issued right."""

    order: OrderIdentity
    credits: int
    products: tuple[str, ...]
    deadline: int

    @property
    def binding(self):
        value = json.dumps((self.order.snapshot, self.credits, self.products, self.deadline),
                           separators=(',', ':'))
        return sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class CheckoutView:
    intent: EntitlementIntent
    state: CheckoutState
    payment_link: str | None = field(default=None, repr=False)


class WebCheckoutStore(WebOrderStore):
    """Checkout terms and attempts are children of the single authoritative Web order."""

    async def install(self):
        async with aiosqlite.connect(self.path) as db:
            await db.execute('PRAGMA foreign_keys=ON')
            await db.execute('BEGIN IMMEDIATE')
            legacy = await _one(db, "SELECT 1 FROM sqlite_schema WHERE name='web_checkouts'")
            if legacy is not None:
                raise CheckoutConflict('Reconcile the RC1 checkout tables before using this store')
            for statement in (WEB_SCHEMA, CHECKOUT_SCHEMA, ATTEMPT_SCHEMA):
                await db.execute(statement)
            await db.commit()

    async def create_checkout(self, owner, command, offer, now) -> str:
        if not _canonical_uuid(owner):
            raise ValueError('Canonical Web account ID required')
        if not _canonical_uuid(command):
            raise ValueError('Canonical checkout command ID required')
        command_key = sha256(f'{owner}:{command}'.encode()).hexdigest()
        async with aiosqlite.connect(self.path.as_uri() + '?mode=rw', uri=True) as db:
            await db.execute('PRAGMA foreign_keys=ON')
            await db.execute('BEGIN IMMEDIATE')
            db.row_factory = aiosqlite.Row
            previous = await _one(db, CHECKOUT_QUERY + ' WHERE o.owner=? AND t.command_key=?', (owner, command_key))
            if previous is not None:
                if previous['sku'] != offer.sku:
                    raise CheckoutConflict('Checkout command already bound to a different offer')
                return previous['order_num']
            order = self._new_order(
                owner, product='postcards', sku=offer.sku, offer_version=offer.version,
                amount_kopecks=offer.amount_kopecks, currency=offer.currency, product_name=offer.name,
            )
            await self._insert_order(db, order)
            # The provider contract represents expiry with minute precision.
            deadline = (now + CHECKOUT_TTL) // 60 * 60
            await db.execute(
                'INSERT INTO web_checkout_terms (order_num,command_key,credits,products,deadline) VALUES (?,?,?,?,?)',
                (order.order_num, command_key, offer.credits, json.dumps(PRODUCTS), deadline),
            )
            await db.commit()
            return order.order_num

    async def checkout_view(self, owner, order_num, now) -> CheckoutView | None:
        async with aiosqlite.connect(self.path.as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = aiosqlite.Row
            row = await _owned_checkout(db, owner, order_num)
        return _view(row, now) if row is not None else None

    async def claim(self, owner, order_num, now) -> EntitlementIntent | None:
        async with aiosqlite.connect(self.path.as_uri() + '?mode=rw', uri=True) as db:
            await db.execute('PRAGMA foreign_keys=ON')
            await db.execute('BEGIN IMMEDIATE')
            db.row_factory = aiosqlite.Row
            row = await _owned_checkout(db, owner, order_num)
            if row is None or row['state'] is not None or now >= row['deadline']:
                return None
            intent = _intent(row)
            # Until this process records a valid reply, the provider outcome is unknown.
            await db.execute(
                """INSERT INTO web_payment_link_attempts (order_num,binding,started_at,state)
                   VALUES (?,?,?,'link_unknown')""",
                (order_num, intent.binding, now),
            )
            await db.commit()
            return intent

    async def issued_intent(self, order_num, *, paid_at=None) -> EntitlementIntent | None:
        async with aiosqlite.connect(self.path.as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = aiosqlite.Row
            row = await _one(db, CHECKOUT_QUERY + ' WHERE o.order_num=? AND a.binding IS NOT NULL', (order_num,))
        if row is None:
            return None
        intent = _intent(row)
        if row['binding'] != intent.binding or (
            paid_at is not None and not row['started_at'] <= paid_at <= intent.deadline
        ):
            return None
        return intent

    async def complete(self, intent, link) -> None:
        link = checked_payform_link(link, FORM_HOST)
        async with aiosqlite.connect(self.path.as_uri() + '?mode=rw', uri=True) as db:
            await db.execute('BEGIN IMMEDIATE')
            db.row_factory = aiosqlite.Row
            row = await _owned_checkout(db, intent.order.owner, intent.order.order_num)
            if row is None or _intent(row) != intent:
                return
            await db.execute(
                """UPDATE web_payment_link_attempts SET state='link_ready',link=?
                   WHERE order_num=? AND binding=? AND state='link_unknown'""",
                (link, intent.order.order_num, intent.binding),
            )
            await db.commit()


def _canonical_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


async def _one(db, sql, parameters=()):
    async with db.execute(sql, parameters) as cursor:
        return await cursor.fetchone()


async def _owned_checkout(db, owner, order_num):
    return await _one(db, CHECKOUT_QUERY + ' WHERE o.owner=? AND o.order_num=?', (owner, order_num))


def _intent(row):
    order = OrderIdentity(
        row['order_num'], row['channel'], row['owner'], row['product'], row['sku'],
        row['offer_version'], row['amount_kopecks'], row['currency'], row['product_name'],
    )
    return EntitlementIntent(order, row['credits'], tuple(json.loads(row['products'])), row['deadline'])


def _view(row, now):
    intent = _intent(row)
    if row['state'] is not None and (row['state'] == 'link_unknown' or row['binding'] != intent.binding):
        return CheckoutView(intent, 'link_unknown')
    if now >= intent.deadline:
        return CheckoutView(intent, 'expired')
    if row['state'] == 'link_ready':
        try:
            return CheckoutView(intent, 'link_ready', checked_payform_link(row['link'], FORM_HOST))
        except (TypeError, ValueError):
            return CheckoutView(intent, 'link_unknown')
    return CheckoutView(intent, 'awaiting_link')


class SyntheticPayform:
    """Local response injection. A Web request cannot select the legacy MAX HTTP transport."""

    def __init__(self, respond=None):
        self.respond = respond

    async def send(self, url):
        if url.scheme != 'https' or url.raw_host != FORM_HOST or url.path != '/':
            raise ValueError('Synthetic Payform endpoint required')
        if self.respond is not None:
            return await self.respond(url)
        return 200, f'{FORM}payment/synthetic'


class WebCheckoutService:
    def __init__(self, store: WebCheckoutStore, transport: SyntheticPayform, key: str, *, clock=time.time, issue_enabled=True):
        if type(transport) is not SyntheticPayform or not isinstance(key, str) or not key:
            raise ValueError('Explicit synthetic Payform transport and key required')
        self.store = store
        self.transport = transport
        self.key = key
        self.clock = clock
        self.issue_enabled = issue_enabled

    async def create(self, owner: str, *, package: str, command: str) -> CheckoutView:
        if not self.issue_enabled:
            raise CheckoutConflict('New Web links are paused')
        if not isinstance(package, str) or package not in OFFERS:
            raise ValueError('Unknown Web package')
        order_num = await self.store.create_checkout(owner, command, OFFERS[package], int(self.clock()))
        return await self.issue_link(owner, order_num)

    async def issue_link(self, owner: str, order_num: str) -> CheckoutView | None:
        if not self.issue_enabled:
            return await self.return_status(owner, order_num)
        intent = await self.store.claim(owner, order_num, int(self.clock()))
        if intent is not None:
            # The claim and the purchase survived a commit before we can call the transport.
            fields = self._fields(intent)
            try:
                link = await request_payform_link(FORM, fields, self.transport.send, allowed_host=FORM_HOST)
            except (ClientError, OSError, RuntimeError, ValueError, TypeError):
                return await self.return_status(owner, order_num)
            await self.store.complete(intent, link)
        return await self.return_status(owner, order_num)

    async def return_status(self, owner: str, order_num: str) -> CheckoutView | None:
        """Only read the authenticated owner's checkout after a browser redirect."""
        return await self.store.checkout_view(owner, order_num, int(self.clock()))

    async def match_checkout_binding(self, order_num: str, echo: str, *, paid_at=None) -> EntitlementIntent | None:
        """Resolve the intended product for a future authenticated notification."""
        if not isinstance(echo, str) or len(echo) != 64 or not echo.isascii():
            return None
        intent = await self.store.issued_intent(order_num, paid_at=paid_at)
        return intent if intent is not None and compare_digest(self._signed_binding(intent), echo) else None

    def _signed_binding(self, intent):
        return digest(self.key.encode(), f'web-checkout:{intent.binding}'.encode(), 'sha256').hex()

    def _fields(self, intent):
        order = intent.order
        rubles, kopecks = divmod(order.amount_kopecks, 100)
        fields = {
            'do': 'link',
            'order_id': order.order_num,
            'products': [{'name': order.product_name, 'sku': order.sku,
                          'price': f'{rubles}.{kopecks:02d}', 'quantity': '1'}],
            'currency': order.currency.lower(),
            'sys': 'botmax-test',
            'demo_mode': '1',
            'payments_limit': '1',
            'callbackType': 'json',
            'link_expired': datetime.fromtimestamp(intent.deadline, ZoneInfo('Europe/Moscow')).strftime('%Y-%m-%d %H:%M'),
            'urlNotification': NOTIFICATION,
            '_param_offer_version': order.offer_version,
            '_param_binding': self._signed_binding(intent),
        }
        return_url = BROWSER_RETURN + '?' + urlencode({'checkout': order.order_num})
        fields['urlReturn'] = fields['urlSuccess'] = return_url
        return signed_link_fields(fields, self.key)
