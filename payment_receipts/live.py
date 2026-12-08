"""Opt-in Prodamus controller for a separately provisioned split payment scope."""

from pathlib import Path
import time

from entitlements import EntitlementService
from payment_identity import PaymentIdentifier, ProdamusForm
from payment_identity_store import SqliteOrderSource
from web_payment_checkout import ProdamusPayform, WebCheckoutService, WebCheckoutStore

from .settlement import ReceiptSettlement
from .split import SplitPayment
from .witness import IndependentWitness, MandatoryRegistry


class LiveSettlement(ReceiptSettlement):
    marker_query = 'SELECT identity FROM live_payment_scope'
    grant_source = 'payment.prodamus'

    def __init__(self, path: Path, payments, witness, split, *, issue_enabled=False, clock=time.time,
                 transport=None):
        if type(witness) is not IndependentWitness or type(split) is not SplitPayment:
            raise ValueError('Live receipts require an independent witness and split writers')
        split.check_roles()
        transport = ProdamusPayform(payments) if transport is None else transport
        if type(transport) is not ProdamusPayform or (
            transport.endpoint, transport.notification, transport.secret
        ) != (payments.domain, payments.webhook_url, payments.secret):
            raise ValueError('Web and MAX must use the same configured Prodamus form')
        self.root = path.absolute()
        self.form = ProdamusForm(transport.hostname, transport.hostname, transport.secret)
        self.clock = clock
        self.image_authority = None
        self.witness, self.split = witness, split
        self.web_accounts = True
        self.max_path = split.max.database
        self.rights_path = self.checkout_path = split.web.database
        self.registry = MandatoryRegistry(self.root, witness, clock=clock, checkout_path=self.checkout_path,
                                          split=split, grant_source=self.grant_source)
        self.web = WebCheckoutService(WebCheckoutStore(self.checkout_path, hostname=transport.hostname),
                                      transport, self.form.secret, clock=clock, issue_enabled=issue_enabled)
        self.ledger = EntitlementService(self.rights_path, clock=lambda: int(self.clock()))
        self.orders = SqliteOrderSource(self.max_path, self.web.store)
        self.identifier = PaymentIdentifier(self.form, self.orders)

    async def publish_rights(self, order, native, reference):
        if self.image_authority is None:
            return
        from entitlements.image_authority import VerifiedImagePurchase
        from .settlement import _entitlement_event

        if order.channel == 'max' and order.product == 'credits':
            from promo1111 import validate_order

            restricted = (native['package_id'] or '').startswith('promo1111_') and validate_order(native)[1][3]
            units = native['credits']
        elif order.channel == 'web' and order.product == 'postcards':
            intent = await self.web.store.issued_intent(order.order_num)
            if intent is None or intent.order != order:
                from .registry import RegistryUnavailable
                raise RegistryUnavailable('Paid image rights require original Web purchase terms')
            units, restricted = intent.credits, False
        else:
            return
        await self.image_authority.record_purchase(VerifiedImagePurchase(
            order.channel, int(order.owner) if order.channel == 'max' else order.owner,
            _entitlement_event(reference), order.order_num,
            units, order.amount_kopecks, restricted,
        ))

    async def publish_recovery_rights(self, reference, owner, order_num):
        if self.image_authority is None:
            return
        from accounts.storage import connect
        from entitlements.repository import one
        from .registry import RegistryUnavailable
        from .settlement import _entitlement_event

        async with connect(self.max_path, 10, readonly=True) as db:
            record = await one(db, """SELECT bonus_credits FROM payment_recoveries
                WHERE provider_payment_id=? AND user_id=? AND photo_order_id=?""",
                (reference.provider_payment_id, owner, order_num))
        if record is None:
            raise RegistryUnavailable('The MAX photo recovery bonus lacks a witnessed write')
        await self.image_authority.record_max_recovery(owner, _entitlement_event(reference), record['bonus_credits'])

    def verify_form(self, payments):
        configured = ProdamusPayform(payments)
        if (configured.hostname, configured.notification, configured.secret) != (
            self.form.hostname, self.web.notification, self.form.secret
        ):
            raise ValueError('Webhook and payment links refer to different forms')
