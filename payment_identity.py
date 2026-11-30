"""Read-only payment identification. This module neither settles nor acknowledges payments."""

from dataclasses import dataclass, field
from hashlib import sha256
from html import unescape
import json
import re
from typing import Literal, Protocol

from prodamus import SIGN_FIELDS, _kopecks, validate_saved_payment, verify_signature


Channel = Literal['max', 'web']
Outcome = Literal['identified', 'duplicate', 'reconciliation_required', 'ignored', 'rejected']
MAX_LEGACY_VERSION = 'max-legacy'
TERMINATIONS = frozenset({'order_canceled', 'order_denied'})


def valid_reference(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 200 and all(
        character.isprintable() for character in value
    )


@dataclass(frozen=True)
class OrderIdentity:
    order_num: str
    channel: Channel
    owner: str = field(repr=False)
    product: str
    sku: str
    offer_version: str
    amount_kopecks: int
    currency: str
    product_name: str = field(repr=False)

    @property
    def snapshot(self) -> str:
        contents = (
            self.order_num, self.channel, self.owner, self.product, self.sku,
            self.offer_version, self.amount_kopecks, self.currency, self.product_name,
        )
        encoded = json.dumps(contents, ensure_ascii=False, separators=(',', ':')).encode()
        return sha256(encoded).hexdigest()


@dataclass(frozen=True)
class ProdamusForm:
    """Trusted form settings supplied by the caller before looking at a notification."""

    merchant_id: str
    hostname: str
    secret: str = field(repr=False)

    def __post_init__(self):
        if (not valid_reference(self.merchant_id) or not isinstance(self.hostname, str)
                or not re.fullmatch(r'[a-z0-9][a-z0-9.-]*\.[a-z]{2,}', self.hostname)
                or not isinstance(self.secret, str) or not self.secret):
            raise ValueError('Trusted Prodamus form configuration required')


@dataclass(frozen=True)
class PaymentReference:
    merchant_id: str
    provider_payment_id: str
    provider: Literal['prodamus'] = field(default='prodamus', init=False)


@dataclass(frozen=True)
class ReceiptBinding:
    reference: PaymentReference
    order_num: str
    status: str
    order_snapshot: str | None = None


class ReceiptHistory(Protocol):
    async def bindings_for(
        self, reference: PaymentReference, order_num: str
    ) -> tuple[ReceiptBinding, ...]:
        """Read prior evidence matching either this receipt or this order in the trusted scope."""
        ...


@dataclass(frozen=True)
class OrderEvidence:
    identity: OrderIdentity
    legacy_max: dict | None = field(default=None, repr=False)


@dataclass(frozen=True)
class OrderLookup:
    matches: tuple[OrderEvidence, ...]
    native_bindings: tuple[ReceiptBinding, ...] = ()


class OrderSource(Protocol):
    async def lookup(self, order_num: str, reference: PaymentReference) -> OrderLookup:
        """Return every exact MAX/Web match and the historical MAX payment evidence."""
        ...


@dataclass(frozen=True)
class PaymentDecision:
    outcome: Outcome
    reason: str | None = None
    order: OrderIdentity | None = field(default=None, repr=False)
    evidence: ReceiptBinding | None = field(default=None, repr=False)


class PaymentIdentifier:
    def __init__(self, form: ProdamusForm, orders: OrderSource, history: ReceiptHistory | None = None):
        self.form = form
        self.orders = orders
        self.history = history

    async def identify(self, data: dict, signature: str) -> PaymentDecision:
        try:
            verified = (
                isinstance(data, dict) and isinstance(signature, str)
                and not SIGN_FIELDS.intersection(data)
                and verify_signature(data, signature, self.form.secret)
            )
        except (TypeError, ValueError, UnicodeError, RecursionError):
            verified = False
        if not verified:
            return PaymentDecision('rejected', 'invalid_signature')

        flags = data.get('is_test', '0')
        if type(flags) not in (str, int) or str(flags) not in {'0', '1'}:
            return PaymentDecision('reconciliation_required', 'invalid_test_flag')
        if str(flags) == '1':
            return PaymentDecision('ignored', 'test_payment')

        status = data.get('payment_status')
        if not isinstance(status, str) or (status != 'success' and status not in TERMINATIONS):
            return PaymentDecision('ignored', 'unsupported_status')
        order_num, payment_id = data.get('order_num'), data.get('order_id')
        if not valid_reference(order_num) or not valid_reference(payment_id):
            return PaymentDecision('reconciliation_required', 'invalid_identifiers')
        reference = PaymentReference(self.form.merchant_id, payment_id)
        evidence = ReceiptBinding(reference, order_num, status)
        if 'domain' in data and not self._matches_form(data['domain']):
            return PaymentDecision('reconciliation_required', 'form_mismatch', evidence=evidence)

        found = await self.orders.lookup(order_num, reference)
        if not found.matches:
            return PaymentDecision('reconciliation_required', 'unknown_order', evidence=evidence)
        if len(found.matches) != 1:
            return PaymentDecision('reconciliation_required', 'ambiguous_order', evidence=evidence)
        saved, = found.matches
        order = saved.identity
        evidence = ReceiptBinding(reference, order_num, status, order.snapshot)
        reason = self._check_order(saved, data)
        if reason:
            return PaymentDecision('reconciliation_required', reason, evidence=evidence)

        prior = found.native_bindings
        if self.history is not None:
            prior += await self.history.bindings_for(reference, order_num)
        reason = _conflict(evidence, prior)
        if reason:
            return PaymentDecision('reconciliation_required', reason, evidence=evidence)
        if any(previous.reference == reference and previous.order_num == order_num for previous in prior):
            return PaymentDecision('duplicate', order=order, evidence=evidence)
        if status != 'success':
            return PaymentDecision('ignored', 'unsuccessful_payment', order, evidence)
        return PaymentDecision('identified', order=order, evidence=evidence)

    def _matches_form(self, value):
        return (
            isinstance(value, str)
            and value.lower().removeprefix('https://').rstrip('/') == self.form.hostname
        )

    def _check_order(self, saved, data):
        order = saved.identity
        if any(key in data and data[key] != order.channel for key in ('channel', '_param_channel')):
            return 'channel_mismatch'
        owner_fields = ('owner', 'owner_id', '_param_owner', '_param_owner_id')
        if any(key in data and data[key] != order.owner for key in owner_fields):
            return 'owner_mismatch'
        if '_param_user_id' in data and (
            order.channel == 'web' or str(data['_param_user_id']) != order.owner
        ):
            return 'owner_mismatch'
        if order.channel == 'web' and 'domain' not in data:
            return 'form_unverified'
        try:
            amount = _kopecks(data.get('sum', data.get('amount')))
            if amount != order.amount_kopecks or ('amount' in data and _kopecks(data['amount']) != amount):
                return 'amount_mismatch'
        except ValueError:
            return 'amount_mismatch'

        currency = data.get('currency', 'RUB' if order.channel == 'max' else None)
        if not isinstance(currency, str) or currency.upper() != order.currency:
            return 'currency_mismatch'
        if order.channel == 'max':
            if saved.legacy_max is None:
                return 'legacy_order_unverified'
            try:
                validate_saved_payment(data, saved.legacy_max, self.form.hostname)
            except (ValueError, TypeError, KeyError, RecursionError):
                return 'legacy_order_mismatch'
            row = saved.legacy_max
            paid = row['status'] in {'paid', 'manual', 'completed'}
            payment_id = row['provider_payment_id']
            if (paid and not valid_reference(payment_id)) or (not paid and payment_id is not None):
                return 'legacy_receipt_unverified'
            return None
        return _check_web_product(order, data)


def _check_web_product(order, data):
    extra = data.get('customer_extra')
    if isinstance(extra, str):
        try:
            extra = json.loads(unescape(extra))
        except (ValueError, RecursionError):
            extra = None
    if isinstance(extra, dict):
        if 'channel' in extra and extra['channel'] != 'web':
            return 'channel_mismatch'
        if 'user_id' in extra or any(
            key in extra and extra[key] != order.owner for key in ('owner', 'owner_id')
        ):
            return 'owner_mismatch'
    products = data.get('products')
    if not isinstance(products, list) or len(products) != 1 or not isinstance(products[0], dict):
        return 'product_mismatch'
    product = products[0]
    if product.get('sku') != order.sku:
        return 'sku_mismatch'
    if '_param_offer_version' in data and data['_param_offer_version'] != order.offer_version:
        return 'offer_version_mismatch'
    try:
        if (
            not isinstance(product.get('name'), str) or unescape(product['name']) != order.product_name
            or str(product.get('quantity')) not in {'1', '1.0', '1.00'}
            or _kopecks(product.get('price')) != order.amount_kopecks
            or ('sum' in product and _kopecks(product['sum']) != order.amount_kopecks)
        ):
            return 'product_mismatch'
    except ValueError:
        return 'product_mismatch'
    return None


def _conflict(evidence, bindings):
    for previous in bindings:
        if previous.reference == evidence.reference:
            if previous.order_num != evidence.order_num:
                return 'receipt_reused'
            if previous.order_snapshot not in (None, evidence.order_snapshot):
                return 'order_snapshot_changed'
            if previous.status != evidence.status:
                return 'contradictory_status'
        elif previous.order_num == evidence.order_num:
            if previous.status == 'success' and evidence.status == 'success':
                return 'another_receipt'
            if 'success' in (previous.status, evidence.status):
                return 'contradictory_status'
    return None
