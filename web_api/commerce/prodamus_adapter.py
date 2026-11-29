"""Mock-only Web Payform checkout backed by the common receipt authority."""

from datetime import datetime, timezone
from hmac import compare_digest

from accounts.storage import connect
from entitlements.models import GrantSpec, VerifiedGrantEvent
from entitlements.repository import one
from payment_receipts.protocol import MockTransport, Merchant, matches_product, link_response, rubles
from payment_receipts.registry import Purchase, ReceiptRegistry, fingerprint
from web_api.security import APIError

from .catalog import PRODUCTS
from .payment import SyntheticPayment

ATTEMPTS = """
CREATE TABLE IF NOT EXISTS web_prodamus_attempts(
    id TEXT PRIMARY KEY REFERENCES web_checkouts(id), merchant TEXT NOT NULL, binding TEXT NOT NULL,
    deadline INTEGER NOT NULL, attempt_state TEXT NOT NULL CHECK(attempt_state IN ('sending','ready','unknown','cancelled')),
    link TEXT
) STRICT
"""


def purchase_for(row):
    return Purchase('web', 'postcards', 'web-' + row['id'], row['owner'], row['amount_kopecks'],
                    row['currency'], f"Пакет открыток · {row['credits']}", row['package'], row['version'], row['credits'])


def key_for(entry):
    return entry['provider'], entry['merchant'], entry['receipt']


class TestProdamusPayment(SyntheticPayment):
    """A synthetic adapter with the Payform wire contract and no live transport."""

    __test__ = False

    def __init__(self, store, ledger, seed, registry, transport):
        if type(registry) is not ReceiptRegistry or type(transport) is not MockTransport or (
                registry.root != store.path.parent):
            raise ValueError('Explicit mock authorities in the same TEST directory are required')
        super().__init__(store, ledger, seed)
        self.registry = registry
        self.transport = transport
        self.merchant = Merchant.synthetic(seed)

    @staticmethod
    async def check_checkout_store(store):
        async with store.write() as db:
            await db.execute(ATTEMPTS)
            legacy = await one(db, """SELECT 1 FROM web_checkouts c LEFT JOIN web_prodamus_attempts a ON a.id=c.id
                WHERE c.state IN ('pending','confirmed') AND a.id IS NULL LIMIT 1""")
            if legacy:
                raise ValueError('Reconcile existing TEST checkout attempts before changing the payment adapter')

    async def create(self, owner, package, command):
        # The checkout and the one authorized outbound attempt are durable before HTTP.
        await self.registry.check_available()
        async with self.store.write() as db:
            row = await self.create_checkout(db, owner, package, command)
            if await one(db, 'SELECT 1 FROM web_prodamus_attempts WHERE id=?', (row['id'],)):
                return row
            if row['state'] != 'pending':
                raise APIError(409, 'payment_conflict')
            purchase = purchase_for(row)
            deadline = row['expires'] // 60 * 60
            await db.execute("INSERT INTO web_prodamus_attempts VALUES (?,?,?,?,'sending',NULL)",
                             (row['id'], self.merchant.merchant, purchase.binding, deadline))
        request = self.merchant.link(purchase, 'web-link:' + row['id'], deadline)
        try:
            status, body = await self.transport.send(request)
            link = link_response(status, body)
            state = 'ready'
        except (ValueError, TypeError, TimeoutError, OSError, RecursionError):
            link, state = None, 'unknown'
        async with self.store.write() as db:
            await db.execute("""UPDATE web_prodamus_attempts SET attempt_state=?,link=?
                WHERE id=? AND attempt_state='sending'""", (state, link, row['id']))
        return await self.store.read('checkout', owner, row['id'])

    async def invoice(self, order):
        async with connect(self.store.path, 3, readonly=True) as db:
            item = await one(db, """SELECT c.*,a.merchant,a.binding,a.deadline,a.attempt_state
                FROM web_checkouts c JOIN web_prodamus_attempts a ON c.id=a.id WHERE c.id=?""", (order,))
        return item

    async def receive_prodamus(self, data, signature):
        notice = self.merchant.verify(data, signature)
        if notice is None:
            return
        order = notice.order_id.removeprefix('web-')
        invoice = await self.invoice(order) if notice.order_id.startswith('web-') else None
        purchase = purchase_for(invoice) if invoice else None
        matches = bool(purchase and invoice['merchant'] == notice.merchant and purchase.binding == invoice['binding']
                       and self.merchant.matches_echo(purchase, data.get('_param_binding'))
                       and '_param_user_id' not in data and matches_product(
                           purchase, data, sku=f'{purchase.version}-{purchase.package}')
                       and purchase.amount == notice.amount and purchase.currency == notice.currency)
        if notice.status != 'success':
            if matches:
                event = await self.registry.observe_termination(notice, 'web')
                if event.reason == 'provider_cancelled':
                    async with self.store.write() as db:
                        await db.execute("""UPDATE web_prodamus_attempts SET attempt_state='cancelled'
                            WHERE id=? AND attempt_state IN ('ready','unknown','sending')""", (order,))
            return
        if invoice is None:
            await self.registry.accept(notice, 'web', reason='unknown_checkout')
            return
        reason = self.review_reason(invoice, matches, notice.paid_at)
        claim = await self.registry.accept(notice, 'web', purchase, reason=reason)
        if claim.state in ('claimed', 'settlement_pending'):
            await self.finish(claim.key)

    def review_reason(self, invoice, matches, paid_at):
        if not matches:
            return 'purchase_mismatch'
        if paid_at is None or not invoice['created'] <= paid_at <= self.store.now() + 60:
            return 'payment_time_unverified'
        if paid_at > invoice['expires'] or paid_at > invoice['deadline']:
            return 'paid_after_expiry'
        if invoice['attempt_state'] == 'cancelled':
            return 'success_after_cancellation'
        return None

    async def finish(self, key):
        row = await self.registry.set_state(key, 'web', 'claimed', 'settlement_pending')
        if row is None or row['state'] != 'settlement_pending':
            return
        order = row['order_id'].removeprefix('web-')
        invoice = await self.invoice(order)
        if (invoice is None or row['purchase'] != purchase_for(invoice).binding
                or row['merchant'] != invoice['merchant']):
            await self.registry.set_state(key, 'web', 'settlement_pending', 'reconciliation_required', reason='checkout_changed')
            return
        evidence = 'prodamus-test-' + fingerprint(*key)
        async with self.store.write() as db:
            current = await one(db, 'SELECT state,receipt FROM web_checkouts WHERE id=? AND owner=?',
                                (order, row['owner']))
            eligible = current and (current['state'] == 'pending' or current['receipt'] == evidence)
            if eligible and current['state'] == 'pending':
                await db.execute("""UPDATE web_checkouts SET state='confirmed',receipt=?,verified=?
                    WHERE id=? AND state='pending'""", (evidence, row['paid_at'], order))
        if not eligible:
            await self.registry.set_state(key, 'web', 'settlement_pending', 'reconciliation_required', reason='checkout_already_used')
            return
        # Stable first verified facts and event ID make replays safe across crashes and processes.
        await self.ledger.grant(VerifiedGrantEvent(row['owner'], 'synthetic', evidence, row['paid_at'], (
            GrantSpec('image_credit', invoice['credits'], PRODUCTS, package_ref='web-' + order),
        ), (('policy_version', invoice['version']),)), idempotency_key='web-paid:' + evidence)
        async with self.store.write() as db:
            await db.execute("UPDATE web_checkouts SET state='paid' WHERE id=? AND receipt=?", (order, evidence))
        await self.registry.set_state(key, 'web', 'settlement_pending', 'settled')

    async def settle(self, owner, identifier):
        await self.store.read('checkout', owner, identifier)
        for item in await self.registry.read_order('web', 'web-' + identifier):
            if item['owner'] == owner and item['state'] in ('claimed', 'settlement_pending'):
                await self.finish(key_for(item))
        return await self.store.read('checkout', owner, identifier)

    async def resume(self):
        for item in await self.registry.pending('web'):
            await self.finish(key_for(item))

    async def display(self, row):
        invoice = await self.invoice(row['id'])
        if invoice is None:
            return row['state'], False
        items = await self.registry.read_order('web', 'web-' + row['id'])
        if any(item['state'] == 'reconciliation_required' for item in items) or await self.registry.has_conflict(
                'web', 'web-' + row['id']):
            return 'reconciliation_required', False
        if row['state'] == 'paid':
            if not items:
                return 'reconciliation_required', False
            delivery_late = any(item['received_at'] > invoice['expires'] for item in items)
            return ('late_confirmed' if delivery_late else 'paid'), True
        if items:
            return 'confirmed', True
        if invoice['attempt_state'] == 'cancelled':
            return 'cancelled', False
        if self.store.now() >= invoice['expires']:
            return 'expired', False
        if invoice['attempt_state'] in ('unknown','sending'):
            return 'link_unknown', True
        return 'pending', True

    def fixture_notice(self, invoice, *, receipt=None, paid_at=None, outcome='success'):
        purchase = purchase_for(invoice)
        currency = purchase.currency.lower()
        return {
            'domain': self.merchant.form_host, 'is_test': '1', 'order_num': purchase.order_id,
            'order_id': receipt or 'FIXTURE-WEB-' + invoice['id'], 'currency': currency,
            'date': datetime.fromtimestamp(self.store.now() if paid_at is None else paid_at, timezone.utc).isoformat(),
            'sum': rubles(purchase.amount), 'products': [{'name': purchase.name, 'price': rubles(purchase.amount),
                                                         'quantity': '1', 'sku': f'{purchase.version}-{purchase.package}'}],
            'payment_status': outcome, '_param_binding': self.merchant.echo(purchase),
        }

    async def simulate(self, owner, identifier, token, scenario):
        row = await self.store.read('checkout', owner, identifier)
        if not compare_digest(token, self.link_token(row)):
            raise APIError(403, 'access_denied')
        invoice = await self.invoice(identifier)
        if invoice is None:
            raise APIError(409, 'payment_conflict')
        if scenario == 'expire':
            # The simulator advances the provider outcome, not the live checkout clock.
            data = self.fixture_notice(invoice, paid_at=invoice['deadline'] + 1)
        elif scenario == 'replay':
            items = await self.registry.read_order('web', 'web-' + identifier)
            existing = next((item for item in items if item['paid_at'] is not None), None)
            if existing is None:
                raise APIError(409, 'payment_conflict')
            data = self.fixture_notice(invoice, receipt=existing['receipt'], paid_at=existing['paid_at'])
        else:
            outcome = {'approve': 'success', 'lost_response': 'success', 'cancel': 'order_canceled',
                       'decline': 'order_denied'}[scenario]
            data = self.fixture_notice(invoice, outcome=outcome)
        await self.receive_prodamus(data, self.merchant.sign_fixture(data))
        if scenario == 'lost_response':
            raise APIError(503, 'payment_response_unknown')
        return await self.store.read('checkout', owner, identifier)
