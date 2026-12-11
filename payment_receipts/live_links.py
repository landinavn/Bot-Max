"""Issue links with the form key in the controller and orders in the Web writer."""

import time
from uuid import UUID

from aiohttp import ClientError

from prodamus import checked_payform_link
from web_payment_checkout import WebCheckoutService

from .live import LiveSettlement
from .registry import RegistryUnavailable
from .split import request as request_role


LINK_TIMEOUT = 40
LINK_REPORT_LIMIT = 32 * 1024


def _uuid(value):
    return isinstance(value, str) and str(UUID(value)) == value


def link_action(scope, *, issue_enabled, report_accounts=(), image_packages_only=False):
    if (type(scope) is not LiveSettlement or type(issue_enabled) is not bool
            or len(report_accounts) > 20 or any(not _uuid(owner) for owner in report_accounts)):
        raise ValueError('Expected the witnessed live payment authority')

    async def create(data):
        if data.get('action') == 'report':
            from .commerce_report import CommerceReportError, period, snapshot

            if (set(data) != {'action', 'owner', 'start', 'end'} or not _uuid(data['owner'])
                    or data['owner'] not in report_accounts
                    or any(value is not None and (type(value) is not int or not 0 <= value <= 4102444800)
                           for value in (data['start'], data['end']))):
                raise ValueError('Commercial report access denied')
            try:
                return await snapshot(scope, *period(scope, data['start'], data['end']))
            except CommerceReportError as error:
                raise ValueError('Commercial report is unavailable') from error
        read_status = data.get('action') == 'status'
        fields = {'owner', 'order_num', 'action'} if read_status else {'owner', 'order_num'}
        if (set(data) != fields or not _uuid(data['owner'])
                or not isinstance(data['order_num'], str) or not data['order_num'].startswith('web-')
                or not _uuid(data['order_num'][4:])):
            raise ValueError('Invalid Web link request')
        await scope._verify_scope()
        owner, order_num = data['owner'], data['order_num']
        now = int(scope.clock())
        view = await scope.web.store.checkout_view(owner, order_num, now)
        if read_status:
            if view is None:
                raise ValueError('No saved order for this Web owner')
            return await scope.registry.order_state(order_num)
        intent = await scope.web.store.issued_intent(order_num, paid_at=now)
        if image_packages_only:
            from entitlements.image_ipc import eligible_web_owner

            if (not intent or intent.order.product != 'postcards'
                    or not await eligible_web_owner(scope.checkout_path, owner)):
                raise ValueError('Only unrestricted Web image purchases can submit new invoices')
        if not intent or not view or view.intent != intent:
            raise ValueError('No valid stored attempt for this Web owner')

        def claim(db, _):
            current = db.execute('SELECT binding,link FROM live_link_requests WHERE order_num=?',
                                 (order_num,)).fetchone()
            if current is not None:
                if current['binding'] != intent.binding:
                    raise ValueError('Web link binding changed')
                return False, current['link']
            if not issue_enabled or now >= intent.deadline or view.state != 'link_unknown':
                return False, None
            db.execute('INSERT INTO live_link_requests(order_num,binding) VALUES (?,?)', (order_num, intent.binding))
            return True, None

        # Use the same independent witness as receipt settlement. A restored older
        # registry cannot resend a link that the previous authority may have issued.
        claimed, link = await scope.registry._run(claim)
        if not claimed:
            return link
        fresh = await scope.web.store.issued_intent(order_num, paid_at=int(scope.clock()))
        if fresh != intent or int(scope.clock()) >= intent.deadline:
            return None
        if image_packages_only and not await eligible_web_owner(scope.checkout_path, owner):
            return None
        try:
            link = await scope.web.send_claimed_link(intent)
        except (ClientError, OSError, RuntimeError, ValueError, TypeError, TimeoutError):
            return None

        def remember(db, _):
            db.execute('UPDATE live_link_requests SET link=? WHERE order_num=? AND binding=? AND link IS NULL',
                       (link, order_num, intent.binding))

        await scope.registry._run(remember)
        return link

    return create


async def issue_link(store, role, owner, order_num, *, now):
    """Run on the Web writer. No Payform secret or write to the receipt DB."""
    if await store.claim(owner, order_num, int(now())) is None:
        view = await store.checkout_view(owner, order_num, int(now()))
        if view is None or view.state != 'link_unknown' or int(now()) >= view.intent.deadline:
            return view
        intent = await store.issued_intent(order_num, paid_at=int(now()))
        if intent != view.intent:
            return view
    else:
        intent = await store.issued_intent(order_num, paid_at=int(now()))
        if not intent or intent.order.owner != owner:
            return await store.checkout_view(owner, order_num, int(now()))
    # Repeating this IPC lookup is safe. The broker owns the durable provider claim.
    try:
        link = await request_role(role, {'owner': owner, 'order_num': order_num}, timeout=LINK_TIMEOUT)
        if link is not None:
            await store.complete(intent, checked_payform_link(link, store.hostname))
    except (ValueError, RegistryUnavailable):
        pass
    return await store.checkout_view(owner, order_num, int(now()))


class SplitWebCheckout(WebCheckoutService):
    """Keep order creation in the Web writer and delegate signed link requests."""

    def __init__(self, store, endpoint, *, clock=time.time, issue_enabled=False):
        self.store, self.endpoint = store, endpoint
        self.clock, self.issue_enabled = clock, issue_enabled
        self.offer_prefix = 'WEB'

    async def issue_link(self, owner, order_num):
        if not self.issue_enabled:
            return await self.return_status(owner, order_num)
        return await issue_link(self.store, self.endpoint, owner, order_num, now=self.clock)

    async def order_state(self, owner, order_num):
        state = await request_role(self.endpoint, {'action': 'status', 'owner': owner, 'order_num': order_num},
                                   timeout=LINK_TIMEOUT)
        if state not in (None, 'settled', 'received', 'settlement_pending', 'reconciliation_required'):
            raise RegistryUnavailable('Unexpected checkout state')
        return state

    async def commercial_report(self, owner, start, end):
        data = await request_role(self.endpoint, {'action': 'report', 'owner': owner, 'start': start, 'end': end},
                                  timeout=LINK_TIMEOUT, reply_limit=LINK_REPORT_LIMIT)
        if not isinstance(data, dict) or not isinstance(data.get('sales'), list):
            raise RegistryUnavailable('Unexpected commercial report')
        return data
