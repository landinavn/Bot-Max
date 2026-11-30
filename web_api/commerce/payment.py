"""Server-only signed synthetic notifications and idempotent settlement."""
from dataclasses import asdict, dataclass
from hmac import compare_digest, digest
import re
from uuid import uuid4

from accounts.storage import connect
from entitlements.models import GrantSpec, VerifiedGrantEvent
from entitlements.repository import one, rows
from prodamus import sign_payload, verify_signature
from web_api.security import APIError
from .catalog import PACKAGES, PRODUCTS
from .store import index_order, owned

CHECKOUT_TTL = 900


@dataclass(frozen=True)
class PaymentNotice:
    order: str
    owner: str
    package: str
    version: str
    currency: str
    amount_kopecks: int
    credits: int
    receipt: str
    outcome: str


class SyntheticPayment:
    def __init__(self, store, ledger, key):
        self.store, self.ledger = store, ledger
        self._key = key
        self._signature_key = digest(key, b'payment-notification', 'sha256').hex()

    def link_token(self, row):
        value = f"checkout:{row['id']}:{row['owner']}:{row['expires']}"
        return digest(self._key, value.encode(), 'sha256').hex()

    async def create(self, owner, package, command):
        async with self.store.write() as db:
            return await self.create_checkout(db, owner, package, command)

    async def create_checkout(self, db, owner, package, command):
        offer = PACKAGES[package]
        previous = await one(db, 'SELECT * FROM web_checkouts WHERE owner=? AND command=?', (owner, command))
        if previous:
            if previous['package'] != package:
                raise APIError(409, 'idempotency_conflict')
            return previous
        identifier, now = str(uuid4()), self.store.now()
        await db.execute("""INSERT INTO web_checkouts VALUES (?,?,?,?,?,?,?,?,?,?,'pending',NULL,NULL)""",
                         (identifier, owner, command, offer.code, offer.version, offer.credits,
                          offer.amount_kopecks, offer.currency, now, now + CHECKOUT_TTL))
        await index_order(db, owner, identifier, 'web_checkouts', f'Пакет открыток · {offer.credits}', now)
        return await owned(db, 'checkout', owner, identifier)

    def notice(self, row, outcome):
        return PaymentNotice(row['id'], row['owner'], row['package'], row['version'], row['currency'],
                             row['amount_kopecks'], row['credits'], 'TEST-web-' + row['id'], outcome)

    def sign(self, notice):
        return sign_payload(asdict(notice), self._signature_key)

    async def simulate(self, owner, identifier, token, scenario):
        row = await self.store.read('checkout', owner, identifier)
        if not compare_digest(token, self.link_token(row)):
            raise APIError(403, 'access_denied')
        outcome = {'approve': 'paid', 'replay': 'paid', 'lost_response': 'paid', 'cancel': 'cancelled',
                   'decline': 'declined', 'expire': 'expired'}[scenario]
        if scenario == 'replay' and row['state'] not in ('confirmed', 'paid'):
            raise APIError(409, 'payment_conflict')
        notice = self.notice(row, outcome)
        await self.receive(self.sign(notice), notice)
        if scenario == 'lost_response':
            raise APIError(503, 'payment_response_unknown')
        return await self.store.read('checkout', owner, identifier)

    async def receive(self, signature, notice):
        if (type(notice) is not PaymentNotice or not verify_signature(asdict(notice), signature, self._signature_key)
                or not re.fullmatch(r'TEST-web-[0-9a-f-]{36}', notice.receipt)
                or notice.outcome not in ('paid', 'expired', 'declined', 'cancelled')):
            raise APIError(403, 'invalid_payment_notice')
        async with self.store.write() as db:
            row = await owned(db, 'checkout', notice.owner, notice.order)
            if notice != self.notice(row, notice.outcome):
                raise APIError(409, 'payment_conflict')
            if row['state'] in ('confirmed', 'paid') and notice.outcome == 'paid':
                if row['receipt'] != notice.receipt:
                    raise APIError(409, 'payment_conflict')
            elif row['state'] == 'pending':
                now = self.store.now()
                if notice.outcome != 'expired' and now >= row['expires']:
                    raise APIError(409, 'checkout_expired')
                if notice.outcome == 'paid':
                    await db.execute("UPDATE web_checkouts SET state='confirmed',receipt=?,verified=? WHERE id=?",
                                     (notice.receipt, now, row['id']))
                else:
                    await db.execute('UPDATE web_checkouts SET state=? WHERE id=?', (notice.outcome, row['id']))
            elif row['state'] != notice.outcome:
                raise APIError(409, 'payment_conflict')
        if notice.outcome == 'paid':
            await self.settle(notice.owner, notice.order)

    async def settle(self, owner, identifier):
        row = await self.store.read('checkout', owner, identifier)
        if row['state'] != 'confirmed':
            return row
        await self.ledger.grant(VerifiedGrantEvent(owner, 'synthetic', row['receipt'], row['verified'], (
            GrantSpec('image_credit', row['credits'], PRODUCTS, package_ref='web-' + identifier),
        ), (('policy_version', row['version']),)), idempotency_key='web-payment:' + identifier)
        async with self.store.write() as db:
            await db.execute("UPDATE web_checkouts SET state='paid' WHERE owner=? AND id=? AND state='confirmed'",
                             (owner, identifier))
        return await self.store.read('checkout', owner, identifier)

    async def resume(self):
        async with connect(self.store.path, 3, readonly=True) as db:
            pending = await rows(db, "SELECT id,owner FROM web_checkouts WHERE state='confirmed' ORDER BY created LIMIT 128")
        for row in pending:
            await self.settle(row['owner'], row['id'])
