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

    def verify_form(self, payments):
        configured = ProdamusPayform(payments)
        if (configured.hostname, configured.notification, configured.secret) != (
            self.form.hostname, self.web.notification, self.form.secret
        ):
            raise ValueError('Webhook and payment links refer to different forms')
