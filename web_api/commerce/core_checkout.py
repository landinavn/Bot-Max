"""Authorized cabinet projection of canonical checkout and settlement facts."""

from asyncio import Lock
from hashlib import sha256
from hmac import digest
from weakref import WeakValueDictionary

from accounts.storage import connect
from entitlements.repository import one
from payment_receipts.settlement import SyntheticSettlement
from web_payment_checkout import CheckoutConflict
from web_api.security import APIError


class CoreCheckout:
    def __init__(self, scope, cabinet_path):
        if (type(scope) is not SyntheticSettlement or not scope.web_accounts
                or scope.witness is None or cabinet_path != scope.rights_path):
            raise ValueError('The cabinet requires a guarded Payment Core TEST scope')
        self.scope = scope
        self.path = cabinet_path
        self._issue_locks = WeakValueDictionary()

    async def create(self, owner, package, command):
        await self.scope._verify_scope()
        try:
            # Same-process retries should see the completed attempt. The durable
            # checkout claim remains the authority across processes and crashes.
            lock = self._issue_locks.setdefault((owner, command), Lock())
            async with lock:
                return await self.scope.web.create(owner, package=package, command=command)
        except CheckoutConflict as error:
            code = 'idempotency_conflict' if self.scope.web.issue_enabled else 'web_sales_paused'
            raise APIError(409, code) from error

    async def latest(self, owner):
        async with connect(self.path, 3, readonly=True) as db:
            row = await one(db, '''SELECT o.order_num FROM web_payment_orders o
                JOIN web_checkout_terms t USING(order_num)
                WHERE o.owner=? ORDER BY t.deadline DESC, o.rowid DESC LIMIT 1''', (owner,))
        return await self.read(owner, row['order_num'][4:]) if row else None

    async def read(self, owner, identifier):
        view = await self.scope.web.return_status(owner, 'web-' + str(identifier))
        if view is None:
            raise APIError(404, 'not_found')
        return view

    async def display(self, view):
        await self.scope._verify_scope()
        order = view.intent.order
        state = await self.scope.registry.order_state(order.order_num)
        if state is None:
            return 'pending' if view.state in ('awaiting_link', 'link_ready') else view.state
        return {'settled': 'paid', 'received': 'confirmed', 'settlement_pending': 'confirmed',
                'reconciliation_required': 'reconciliation_required'}[state]

    def link_token(self, view):
        intent = view.intent
        return digest(self.scope.form.secret.encode(), f'fixture-checkout:{intent.binding}'.encode(), 'sha256').hex()

    def fixture_notice(self, view, status='success'):
        order = view.intent.order
        rubles, kopecks = divmod(order.amount_kopecks, 100)
        amount = f'{rubles}.{kopecks:02d}'
        receipt = 'TEST-' + sha256(order.order_num.encode()).hexdigest()
        return {'order_num': order.order_num, 'order_id': receipt, 'payment_status': status, 'sum': amount,
                'products': [{'name': order.product_name, 'price': amount, 'quantity': '1'}]}
