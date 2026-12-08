"""Authorized cabinet projection of canonical checkout and settlement facts."""

from asyncio import Lock
from hashlib import sha256
from hmac import digest
from weakref import WeakValueDictionary

from accounts.storage import connect
from entitlements.repository import one
from payment_receipts.live import LiveSettlement
from payment_receipts.live_links import SplitWebCheckout
from payment_receipts.registry import RegistryUnavailable
from payment_receipts.settlement import SyntheticSettlement
from web_payment_checkout import CheckoutConflict
from web_api.security import APIError


class CoreCheckout:
    def __init__(self, scope, cabinet_path):
        if type(scope) is SplitWebCheckout and cabinet_path == scope.store.path:
            self.web, self.scope = scope, None
        elif (type(scope) in (SyntheticSettlement, LiveSettlement) and scope.web_accounts
              and scope.witness is not None and cabinet_path == scope.rights_path):
            self.web, self.scope = scope.web, scope
        else:
            raise ValueError('The cabinet requires a guarded Payment Core scope')
        self.path = cabinet_path
        self._issue_locks = WeakValueDictionary()

    @property
    def synthetic(self):
        return type(self.scope) is SyntheticSettlement

    async def verify(self):
        if self.scope is not None:
            await self.scope._verify_scope()

    async def order_state(self, owner, order_num):
        if self.scope is not None:
            await self.verify()
            return await self.scope.registry.order_state(order_num)
        try:
            return await self.web.order_state(owner, order_num)
        except RegistryUnavailable:
            raise APIError(503, 'payment_status_unavailable') from None

    async def create(self, owner, package, command, *, draft=None):
        await self.verify()
        try:
            # Same-process retries should see the completed attempt. The durable
            # checkout claim remains the authority across processes and crashes.
            lock = self._issue_locks.setdefault((owner, draft or command), Lock())
            async with lock:
                return await self.web.create(owner, package=package, command=command, draft=draft)
        except CheckoutConflict as error:
            code = 'idempotency_conflict' if self.web.issue_enabled else 'web_sales_paused'
            raise APIError(409, code) from error

    async def latest(self, owner):
        async with connect(self.path, 3, readonly=True) as db:
            row = await one(db, '''SELECT o.order_num FROM web_payment_orders o
                JOIN web_checkout_terms t USING(order_num)
                WHERE o.owner=? AND o.product='postcards' ORDER BY t.deadline DESC, o.rowid DESC LIMIT 1''', (owner,))
        return await self.read(owner, row['order_num'][4:]) if row else None

    async def read(self, owner, identifier, *, product=None):
        view = await self.web.return_status(owner, 'web-' + str(identifier))
        if view is None or (product is not None and view.intent.order.product != product):
            raise APIError(404, 'not_found')
        return view

    async def image_draft(self, order):
        if order.product != 'postcards':
            return None
        async with connect(self.path, 3, readonly=True) as db:
            return await one(db, """SELECT d.id,d.product FROM web_checkout_drafts c
                JOIN web_postcards d ON d.id=c.draft_id AND d.owner=c.owner
                WHERE c.order_num=? AND c.owner=?""", (order.order_num, order.owner))

    async def display(self, view):
        order = view.intent.order
        state = await self.order_state(order.owner, order.order_num)
        if state is None:
            return 'pending' if view.state in ('awaiting_link', 'link_ready') else view.state
        return {'settled': 'paid', 'received': 'confirmed', 'settlement_pending': 'confirmed',
                'reconciliation_required': 'reconciliation_required'}[state]

    def link_token(self, view):
        if not self.synthetic:
            return None
        intent = view.intent
        return digest(self.scope.form.secret.encode(), f'fixture-checkout:{intent.binding}'.encode(), 'sha256').hex()

    def fixture_notice(self, view, status='success'):
        if not self.synthetic:
            raise ValueError('Fixture notifications require the synthetic scope')
        order = view.intent.order
        rubles, kopecks = divmod(order.amount_kopecks, 100)
        amount = f'{rubles}.{kopecks:02d}'
        receipt = 'TEST-' + sha256(order.order_num.encode()).hexdigest()
        return {'order_num': order.order_num, 'order_id': receipt, 'payment_status': status, 'sum': amount,
                'products': [{'name': order.product_name, 'price': amount, 'quantity': '1'}]}
