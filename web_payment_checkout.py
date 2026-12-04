"""Canonical Web checkout shared by the synthetic and production transports."""

from dataclasses import dataclass, field, replace
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest, digest
import json
import time
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import ClientError
import aiosqlite

import black_friday as friday
from commercial_catalog import FULFILLMENT_PRODUCTS, QUOTED_PRODUCTS, SERVICE_RIGHTS, ServiceOffer, service_offers
from database import MUSICAL_TARIFFS
from generation_packages import PACKAGES as STANDARD_PACKAGES
from payment_identity import OrderIdentity
from payment_identity_store import WEB_SCHEMA, WebOrderStore
from prodamus import ProdamusPayments, checked_payform_link, request_payform_link, signed_link_fields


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
MUSIC_DRAFT_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_payment_music_drafts (
    draft_id TEXT PRIMARY KEY NOT NULL,
    owner TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('direct','upsell')),
    source_work TEXT,
    lyrics_approved_at INTEGER,
    CHECK((mode='upsell')=(source_work IS NOT NULL)),
    UNIQUE(owner, source_work)
) STRICT
"""
DRAFT_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_checkout_drafts (
    order_num TEXT PRIMARY KEY NOT NULL REFERENCES web_checkout_terms(order_num),
    owner TEXT NOT NULL,
    draft_id TEXT NOT NULL,
    UNIQUE(owner, draft_id)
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

    product = 'postcards'
    products = PRODUCTS

    @property
    def sku(self):
        return f'{self.version}-{self.code}'

    @property
    def name(self):
        return f'Пакет открыток · {self.credits}'


OFFERS = MappingProxyType({offer.code: offer for offer in (
    Offer(code, credits, STANDARD_PACKAGES[credits][0])
    for code, credits in (('one', 1), ('three', 3), ('five', 5), ('fifteen', 15))
)})


@dataclass(frozen=True)
class MusicOffer:
    code: Literal['direct', 'upsell']
    seasonal: bool = False
    version: str = 'TEST-musical-1'
    currency = 'RUB'
    credits = 1

    @property
    def product(self):
        return f'musical_{self.code}'

    @property
    def products(self):
        return (self.product,)

    @property
    def sku(self):
        return f'{self.version}-{self.code}'

    @property
    def amount_kopecks(self):
        base = MUSICAL_TARIFFS[self.code][0]
        return friday.discount(base) if self.seasonal else base

    @property
    def name(self):
        return MUSICAL_TARIFFS[self.code][1]


MUSIC_OFFERS = MappingProxyType({code: MusicOffer(code) for code in ('direct', 'upsell')})


def image_offers(now):
    if not friday.active(now):
        return OFFERS
    return {code: replace(offer, amount_kopecks=friday.discount(offer.amount_kopecks))
            for code, offer in OFFERS.items()}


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

    def __init__(self, path, *, hostname=FORM_HOST):
        super().__init__(path)
        self.hostname = hostname

    async def install(self):
        async with aiosqlite.connect(self.path) as db:
            await db.execute('PRAGMA foreign_keys=ON')
            await db.execute('BEGIN IMMEDIATE')
            legacy = await _one(db, "SELECT 1 FROM sqlite_schema WHERE name='web_checkouts'")
            if legacy is not None:
                raise CheckoutConflict('Reconcile the RC1 checkout tables before using this store')
            for statement in (WEB_SCHEMA, CHECKOUT_SCHEMA, ATTEMPT_SCHEMA, DRAFT_SCHEMA, MUSIC_DRAFT_SCHEMA):
                await db.execute(statement)
            await db.commit()

    async def save_music_draft(self, owner, draft, mode, *, source_work=None):
        """Persist a trusted workflow's draft. Approval is recorded independently."""
        if (not _canonical_uuid(owner) or not _canonical_uuid(draft) or mode not in MUSIC_OFFERS
                or (source_work is not None and not _canonical_uuid(source_work))
                or (mode == 'upsell') != (source_work is not None)):
            raise ValueError('Invalid music draft')
        async with aiosqlite.connect(self.path.as_uri() + '?mode=rw', uri=True) as db:
            await db.execute('BEGIN IMMEDIATE')
            if not await _one(db, 'SELECT 1 FROM accounts WHERE id=?', (owner,)):
                raise CheckoutConflict('Unknown owner')
            if source_work is not None:
                ready = await _one(db, """SELECT 1 FROM web_postcards
                    WHERE work_id=? AND owner=? AND product='postcard' AND state='ready'""", (source_work, owner))
                if not ready:
                    raise CheckoutConflict('A completed owned postcard is required')
                existing = await _one(db, 'SELECT draft_id FROM web_payment_music_drafts WHERE owner=? AND source_work=?',
                                      (owner, source_work))
                if existing:
                    return existing[0]
            previous = await _one(db, 'SELECT owner,mode,source_work FROM web_payment_music_drafts WHERE draft_id=?', (draft,))
            if previous is not None and previous != (owner, mode, source_work):
                raise CheckoutConflict('Draft already assigned')
            if previous is None:
                await db.execute("""INSERT INTO web_payment_music_drafts(draft_id,owner,mode,source_work)
                                    VALUES (?,?,?,?)""", (draft, owner, mode, source_work))
                await db.commit()
            return draft

    async def accept_music_review(self, owner, draft, now):
        """Called only after the Web workflow records the reviewed song content."""
        async with aiosqlite.connect(self.path.as_uri() + '?mode=rw', uri=True) as db:
            await db.execute('BEGIN IMMEDIATE')
            result = await db.execute("""UPDATE web_payment_music_drafts
                SET lyrics_approved_at=COALESCE(lyrics_approved_at,?) WHERE draft_id=? AND owner=?""",
                                      (int(now), draft, owner))
            if result.rowcount != 1:
                raise CheckoutConflict('Unknown music draft')
            await db.commit()

    async def create_checkout(self, owner, command, offer, now, *, draft=None) -> str:
        if not _canonical_uuid(owner):
            raise ValueError('Canonical Web account ID required')
        if not _canonical_uuid(command) or (draft is not None and not _canonical_uuid(draft)):
            raise ValueError('Canonical checkout command and draft IDs required')
        command_key = sha256(f'{owner}:{command}'.encode()).hexdigest()
        async with aiosqlite.connect(self.path.as_uri() + '?mode=rw', uri=True) as db:
            await db.execute('PRAGMA foreign_keys=ON')
            await db.execute('BEGIN IMMEDIATE')
            db.row_factory = aiosqlite.Row
            previous = await _one(db, CHECKOUT_QUERY + ' WHERE o.owner=? AND t.command_key=?', (owner, command_key))
            if previous is not None:
                saved = await _one(db, 'SELECT draft_id FROM web_checkout_drafts WHERE order_num=?', (previous['order_num'],))
                if previous['sku'] != offer.sku or (saved['draft_id'] if saved else None) != draft:
                    raise CheckoutConflict('Checkout command already bound to a different purchase')
                return previous['order_num']
            if draft is not None:
                existing = await _one(db, CHECKOUT_QUERY + """
                    WHERE o.order_num=(SELECT order_num FROM web_checkout_drafts WHERE owner=? AND draft_id=?)
                """, (owner, draft))
                if existing:
                    if existing['product'] != offer.product:
                        raise CheckoutConflict('Draft already linked to a different product')
                    return existing['order_num']
                if offer.product == 'postcards':
                    valid = await _one(db, """SELECT 1 FROM web_postcards WHERE id=? AND owner=? AND editor=1
                        AND state='draft' AND cancelled=0 AND expires>? AND photo_sha256 IS NOT NULL AND wish!=''""",
                                       (draft, owner, now))
                elif offer.product in ('musical_direct', 'musical_upsell'):
                    valid = await _one(db, """SELECT 1 FROM web_payment_music_drafts
                        WHERE draft_id=? AND owner=? AND mode=?
                        AND (mode='direct' OR (source_work IS NOT NULL AND lyrics_approved_at<=?))""",
                                       (draft, owner, offer.code, now))
                    if not valid and await _one(db, "SELECT 1 FROM sqlite_schema WHERE name='web_service_drafts'"):
                        valid = await _one(db, """SELECT 1 FROM web_service_drafts
                            WHERE id=? AND owner=? AND product=? AND (
                                (?='musical_direct' AND stage IN ('review','checkout'))
                                OR (stage='checkout' AND source_work IS NOT NULL))""",
                                           (draft, owner, offer.product, offer.product))
                elif offer.product in FULFILLMENT_PRODUCTS:
                    if not await _one(db, "SELECT 1 FROM sqlite_schema WHERE name='web_fulfillment_orders'"):
                        raise CheckoutConflict('Fulfillment orders have not been initialized')
                    quoted = offer.product in QUOTED_PRODUCTS
                    valid = await _one(db, '''SELECT 1 FROM web_fulfillment_orders WHERE id=? AND owner=? AND product=?
                        AND offer=? AND stage='draft' AND submitted=1 AND expires>?
                        AND CASE WHEN ? THEN quote_amount=? AND quote_revision=? ELSE quote_amount IS NULL END''',
                                       (draft, owner, offer.product, offer.code, now, quoted, offer.amount_kopecks, offer.version))
                else:
                    valid = await _one(db, """SELECT 1 FROM web_service_drafts
                        WHERE id=? AND owner=? AND product=? AND offer=? AND stage='checkout'""",
                                       (draft, owner, offer.product, offer.code))
                if not valid:
                    raise CheckoutConflict('The draft is no longer available for checkout')
            elif offer.product != 'postcards':
                raise CheckoutConflict('This purchase must belong to a saved draft')
            order = self._new_order(
                owner, product=offer.product, sku=offer.sku, offer_version=offer.version,
                amount_kopecks=offer.amount_kopecks, currency=offer.currency, product_name=offer.name,
            )
            await self._insert_order(db, order)
            # The provider contract represents expiry with minute precision.
            deadline = (now + CHECKOUT_TTL) // 60 * 60
            await db.execute(
                'INSERT INTO web_checkout_terms (order_num,command_key,credits,products,deadline) VALUES (?,?,?,?,?)',
                (order.order_num, command_key, offer.credits, json.dumps(offer.products), deadline),
            )
            if draft is not None:
                await db.execute('INSERT INTO web_checkout_drafts VALUES (?,?,?)', (order.order_num, owner, draft))
            await db.commit()
            return order.order_num

    async def checkout_view(self, owner, order_num, now) -> CheckoutView | None:
        async with aiosqlite.connect(self.path.as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = aiosqlite.Row
            row = await _owned_checkout(db, owner, order_num)
        return _view(row, now, self.hostname) if row is not None else None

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

    async def issued_intent(self, order_num, *, paid_at=None, require_ready=False) -> EntitlementIntent | None:
        async with aiosqlite.connect(self.path.as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = aiosqlite.Row
            row = await _one(db, CHECKOUT_QUERY + ' WHERE o.order_num=? AND a.binding IS NOT NULL', (order_num,))
        if row is None or (require_ready and row['state'] != 'link_ready'):
            return None
        intent = _intent(row)
        if row['binding'] != intent.binding or (
            paid_at is not None and not row['started_at'] <= paid_at <= intent.deadline
        ):
            return None
        return intent

    async def complete(self, intent, link) -> None:
        link = checked_payform_link(link, self.hostname)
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


def _view(row, now, hostname=FORM_HOST):
    intent = _intent(row)
    if row['state'] is not None and (row['state'] == 'link_unknown' or row['binding'] != intent.binding):
        return CheckoutView(intent, 'link_unknown')
    if now >= intent.deadline:
        return CheckoutView(intent, 'expired')
    if row['state'] == 'link_ready':
        try:
            return CheckoutView(intent, 'link_ready', checked_payform_link(row['link'], hostname))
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


class ProdamusPayform:
    """Same configured Payform as MAX. Web requests never follow a redirect."""

    def __init__(self, payments, *, session=aiohttp.ClientSession):
        if type(payments) is not ProdamusPayments:
            raise ValueError('Use the configured MAX payment form')
        self.endpoint = payments.domain
        self.hostname = urlsplit(self.endpoint).hostname
        self.notification = payments.webhook_url
        self.secret = payments.secret
        self.session = session
        self.browser_return = 'https://app.wish-bot.ru/account'

    async def send(self, url):
        if url.scheme != 'https' or url.raw_host != self.hostname or url.path != '/':
            raise ValueError('Unexpected payment endpoint')
        async with self.session(timeout=aiohttp.ClientTimeout(total=30), trust_env=False) as session:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    return response.status, None
                body = bytearray()
                async for chunk in response.content.iter_chunked(4096):
                    body.extend(chunk)
                    if len(body) > 4096:
                        raise ValueError('Oversized payment link response')
                return 200, body.decode('utf-8')


class WebCheckoutService:
    def __init__(self, store: WebCheckoutStore, transport: SyntheticPayform, key: str, *, clock=time.time, issue_enabled=True):
        if type(transport) not in (SyntheticPayform, ProdamusPayform) or not isinstance(key, str) or not key:
            raise ValueError('Explicit Payform transport and key required')
        live = type(transport) is ProdamusPayform
        self.endpoint = transport.endpoint if live else FORM
        self.hostname = transport.hostname if live else FORM_HOST
        self.browser_return = transport.browser_return if live else BROWSER_RETURN
        self.notification = transport.notification if live else NOTIFICATION
        if store.hostname != self.hostname or (live and not compare_digest(key.encode(), transport.secret.encode())):
            raise ValueError('Payform transport and checkout authority differ')
        self.offer_prefix = 'WEB' if live else 'TEST'
        self.store = store
        self.transport = transport
        self.key = key
        self.clock = clock
        self.issue_enabled = issue_enabled

    async def create(self, owner: str, *, package: str, command: str, draft=None) -> CheckoutView:
        if not self.issue_enabled:
            raise CheckoutConflict('New Web links are paused')
        if not isinstance(package, str) or package not in OFFERS:
            raise ValueError('Unknown Web package')
        now = int(self.clock())
        offer = image_offers(now)[package]
        if self.offer_prefix == 'WEB':
            offer = replace(offer, version='WEB-postcards-1')
        order_num = await self.store.create_checkout(owner, command, offer, now, draft=draft)
        return await self.issue_link(owner, order_num)

    async def create_music(self, owner: str, *, mode: str, command: str, draft: str) -> CheckoutView:
        if not self.issue_enabled:
            raise CheckoutConflict('New Web links are paused')
        now = int(self.clock())
        offer = replace(MUSIC_OFFERS[mode], seasonal=friday.active(now), version=self.offer_prefix + '-musical-1')
        order_num = await self.store.create_checkout(owner, command, offer, now, draft=draft)
        return await self.issue_link(owner, order_num)

    async def create_service(self, owner: str, *, product: str, code: str, command: str, draft: str) -> CheckoutView:
        if not self.issue_enabled:
            raise CheckoutConflict('New Web links are paused')
        now = int(self.clock())
        offer = service_offers(now, prefix=self.offer_prefix).get((product, code))
        if offer is None:
            raise CheckoutConflict('This offer is unavailable')
        order_num = await self.store.create_checkout(owner, command, offer, now, draft=draft)
        return await self.issue_link(owner, order_num)

    async def create_assisted(self, owner, *, product, code, amount, version, command, draft):
        if not self.issue_enabled or product not in QUOTED_PRODUCTS:
            raise CheckoutConflict('New Web links are paused or this service is unavailable')
        offer = ServiceOffer(product, code, SERVICE_RIGHTS[product], 1, amount, QUOTED_PRODUCTS[product], version)
        order_num = await self.store.create_checkout(owner, command, offer, int(self.clock()), draft=draft)
        return await self.issue_link(owner, order_num)

    async def issue_link(self, owner: str, order_num: str) -> CheckoutView | None:
        if not self.issue_enabled:
            return await self.return_status(owner, order_num)
        intent = await self.store.claim(owner, order_num, int(self.clock()))
        if intent is not None:
            # The claim and the purchase survived a commit before we can call the transport.
            try:
                link = await self.send_claimed_link(intent)
            except (ClientError, OSError, RuntimeError, ValueError, TypeError, TimeoutError):
                return await self.return_status(owner, order_num)
            await self.store.complete(intent, link)
        return await self.return_status(owner, order_num)

    async def send_claimed_link(self, intent):
        return await request_payform_link(self.endpoint, self._fields(intent), self.transport.send,
                                          allowed_host=self.hostname)

    async def return_status(self, owner: str, order_num: str) -> CheckoutView | None:
        """Only read the authenticated owner's checkout after a browser redirect."""
        return await self.store.checkout_view(owner, order_num, int(self.clock()))

    async def match_checkout_binding(self, order_num: str, echo: str, *, paid_at=None) -> EntitlementIntent | None:
        """Verify a checkout binding echoed by a previously issued link."""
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
            'products': [{'name': order.product_name,
                          'price': f'{rubles}.{kopecks:02d}', 'quantity': '1'}],
            'payments_limit': '1',
            'link_expired': datetime.fromtimestamp(intent.deadline, ZoneInfo('Europe/Moscow')).strftime('%Y-%m-%d %H:%M'),
            'urlNotification': self.notification,
        }
        return_url = self.browser_return + '?' + urlencode({'checkout': order.order_num})
        fields['urlReturn'] = fields['urlSuccess'] = return_url
        return signed_link_fields(fields, self.key)
