"""Settlement through the existing webhook, exclusively in a provisioned test scope."""

from datetime import datetime
from pathlib import Path
import sqlite3
import time

import aiosqlite
from aiohttp import web

from accounts.errors import AccountStorageError, AccountStoreBusy
from entitlements import EntitlementService, GrantSpec, VerifiedGrantEvent
from entitlements.errors import EntitlementError
from entitlements.schema import DDL as RIGHTS_DDL
from payment_identity import PaymentDecision, PaymentIdentifier, PaymentReference, ProdamusForm
from payment_identity_http import decode_request
from payment_identity_store import MAX_TABLES, SqliteOrderSource, _legacy_identity
from prodamus import _kopecks, validate_saved_payment
from web_payment_checkout import FORM_HOST, SyntheticPayform, WebCheckoutService, WebCheckoutStore

import database
from ded_moroz_sales import mark_paid as mark_ded_moroz_paid
from .registry import Observation, ReceiptRegistry, RegistryUnavailable, fingerprint, new_private_file, verify_private_file


MERCHANT = 'payment-core-test'
MAX_WRITERS = {
    'photo': database.mark_photo_paid,
    'audio': database.mark_audio_paid,
    'musical': database.mark_musical_paid,
    'cartoon': database.mark_cartoon_paid,
    'animation': database.mark_animation_paid,
    'ded_moroz': mark_ded_moroz_paid,
}
MAX_PAID_STATES = frozenset({'paid', 'manual', 'completed'})


class SettlementConflict(ValueError):
    """The target state no longer agrees with the recorded purchase."""


def payment_time(value):
    if not isinstance(value, str) or not 19 <= len(value) <= 40:
        return None
    try:
        date = datetime.fromisoformat(value)
        return int(date.timestamp()) if date.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def payment_amount(data):
    try:
        return _kopecks(data.get('sum', data.get('amount')))
    except ValueError:
        return None


async def _one(db, query, values=()):
    async with db.execute(query, values) as cursor:
        return await cursor.fetchone()


class SyntheticSettlement:
    def __init__(self, directory: Path, secret: str, *, clock=time.time, web_links=True):
        self.root = directory.absolute()
        self.form = ProdamusForm(MERCHANT, FORM_HOST, secret)
        self.clock = clock
        self.registry = ReceiptRegistry(self.root, clock=clock)
        self.max_path = self.root / 'max-synthetic.sqlite3'
        self.checkout_path = self.root / 'web-orders-synthetic.sqlite3'
        self.rights_path = self.root / 'web-rights-synthetic.sqlite3'
        self.web = WebCheckoutService(
            WebCheckoutStore(self.checkout_path), SyntheticPayform(), secret,
            clock=clock, issue_enabled=web_links,
        )
        self.ledger = EntitlementService(self.rights_path, clock=clock)
        self.orders = SqliteOrderSource(self.max_path, self.web.store)
        # Native evidence distinguishes a migrated historical success from an
        # unfinished registry submission. Registry conflicts are resolved atomically in accept.
        self.identifier = PaymentIdentifier(self.form, self.orders)

    @classmethod
    async def provision(cls, directory: Path, secret: str, *, clock=time.time):
        """One-time setup. Opening a scope and accepting webhooks never create it."""
        scope = cls(directory, secret, clock=clock)
        scope.root.mkdir(mode=0o700, exist_ok=False)
        identity = scope.registry.provision()
        for path in (scope.max_path, scope.checkout_path, scope.rights_path):
            new_private_file(path)
        await database.init_db(database_path=scope.max_path)
        await scope.web.store.install()
        for path in (scope.max_path, scope.checkout_path, scope.rights_path):
            async with aiosqlite.connect(path.as_uri() + '?mode=rw', uri=True) as db:
                await db.execute('BEGIN IMMEDIATE')
                await db.execute('CREATE TABLE synthetic_payment_scope(identity TEXT PRIMARY KEY NOT NULL) STRICT')
                await db.execute('INSERT INTO synthetic_payment_scope VALUES (?)', (identity,))
                if path == scope.rights_path:
                    # Only the authenticated account identity table needed by the RC1 ledger.
                    await db.execute('CREATE TABLE accounts(id TEXT PRIMARY KEY NOT NULL)')
                    for statement in RIGHTS_DDL.values():
                        await db.execute(statement)
                await db.commit()
        return scope

    async def _verify_scope(self):
        identity = await self.registry.identity()
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
            raise RegistryUnavailable('Invalid synthetic payment scope')
        for path in (self.max_path, self.checkout_path, self.rights_path):
            verify_private_file(path)
            async with aiosqlite.connect(path.as_uri() + '?mode=ro', uri=True) as db:
                marker = await _one(db, 'SELECT identity FROM synthetic_payment_scope')
            if not marker or marker[0] != identity:
                raise RegistryUnavailable('Target database is outside the synthetic payment scope')
        return identity

    async def hold_photo_recovery(self, payment_id, order_num):
        await self._verify_scope()
        reference = PaymentReference(self.form.merchant_id, payment_id)
        await self.registry.hold_manual(reference, order_num)

    async def webhook(self, request):
        try:
            decoded = await decode_request(request)
            if isinstance(decoded, PaymentDecision):
                return self._rejected(decoded)
            outcome = await self.receive(*decoded)
            if outcome.outcome == 'rejected':
                return self._rejected(outcome)
        except (RegistryUnavailable, AccountStorageError, AccountStoreBusy, sqlite3.Error, OSError):
            return web.Response(status=503, text='Please retry')
        return web.Response(text='OK')

    @staticmethod
    def _rejected(decision):
        status = {'invalid_signature': 403, 'body_too_large': 413,
                  'unsupported_content_type': 415}.get(decision.reason, 400)
        return web.Response(status=status, text='Invalid notification')

    async def receive(self, data, signature):
        decision = await self.identifier.identify(data, signature)
        evidence = decision.evidence
        if decision.outcome == 'rejected' or (decision.outcome == 'ignored' and evidence is None):
            return decision
        await self._verify_scope()
        if evidence is None:
            receipt = data.get('order_id')
            reference = PaymentReference(self.form.merchant_id, receipt if isinstance(receipt, str) else '')
            await self.registry.hold(reference, data.get('order_num'), decision.reason, 'unresolved')
            return decision

        order = decision.order
        reason = decision.reason if decision.outcome == 'reconciliation_required' else None
        intent = None
        paid_at = None
        if evidence.status != 'success':
            reason = reason or 'provider_termination'
        elif not reason and order.channel == 'web':
            paid_at = payment_time(data.get('date'))
            if paid_at is None or paid_at > int(self.clock()) + 60:
                reason = 'web_payment_time_unverified'
            else:
                intent = await self.web.match_checkout_binding(
                    order.order_num, data.get('_param_binding'), paid_at=paid_at,
                )
                if intent is None or intent.order != order:
                    reason = 'web_entitlement_unverified'

        currency = data.get('currency', 'RUB' if order is not None and order.channel == 'max' else None)
        currency = currency.upper() if isinstance(currency, str) and currency.upper() in ('RUB', 'EUR', 'USD') else None
        amount = payment_amount(data)
        event = fingerprint(
            evidence.order_num, evidence.status, evidence.order_snapshot, amount, currency,
            paid_at, reason, intent.binding if intent is not None else None,
        )
        state = await self.registry.accept(Observation(
            evidence.reference, evidence.order_num, event, order, intent.binding if intent is not None else None,
            reason, historical=decision.outcome == 'duplicate' and order is not None and order.channel == 'max',
            amount_kopecks=amount, currency=currency,
        ))
        if state in ('received', 'settlement_pending'):
            await self.settle(evidence.reference)
        return decision

    async def recover_pending(self):
        await self._verify_scope()
        while pending := await self.registry.pending():
            for reference in pending:
                await self.settle(reference)

    async def settle(self, reference):
        async with self.registry.serialize_settlement():
            await self._settle(reference)

    async def _settle(self, reference):
        marker = await self._verify_scope()
        job = await self.registry.begin_settlement(reference)
        if job is None:
            return

        try:
            found = await self.orders.lookup(job['order_num'], reference)
            if len(found.matches) != 1:
                raise SettlementConflict('Order is missing or ambiguous')
            saved = found.matches[0]
            order = saved.identity
            if (order.channel, order.product, order.snapshot) != (job['channel'], job['product'], job['snapshot']):
                raise SettlementConflict('Order terms changed')
            for previous in found.native_bindings:
                same_receipt = previous.reference == reference
                same_order = order.channel == 'max' and previous.order_num == order.order_num
                if same_receipt != same_order:
                    raise SettlementConflict('Native receipt conflicts with this settlement')
            if job['reason']:
                recorded = await self._recorded_disputed_grant(order, saved.legacy_max, reference)
                await self.registry.finish(reference, reason=None if recorded else 'pending_dispute')
                return
            if order.channel == 'max':
                await self.apply_max(order, saved.legacy_max, reference, marker)
            else:
                await self.apply_web(order, job, reference)
        except (SettlementConflict, ValueError, EntitlementError):
            await self.registry.finish(reference, reason='target_binding_conflict')
        else:
            await self.registry.finish(reference)

    async def _recorded_disputed_grant(self, order, native, reference):
        if order.channel == 'max':
            return native['status'] in MAX_PAID_STATES and native['provider_payment_id'] == reference.provider_payment_id
        async with aiosqlite.connect(self.rights_path.as_uri() + '?mode=ro', uri=True) as db:
            return await _one(db, """SELECT 1 FROM entitlement_events AS e
                JOIN entitlement_grants AS g ON e.id=g.event_id
                WHERE e.source='synthetic' AND e.external_id=? AND e.account_id=? AND g.package_ref=?""",
                (_entitlement_event(reference), order.owner, order.order_num)) is not None

    async def apply_max(self, order, native, reference, marker):
        receipt = reference.provider_payment_id
        verify_private_file(self.max_path)

        async def verify(db, row):
            actual = await _one(db, 'SELECT identity FROM synthetic_payment_scope')
            if not actual or actual[0] != marker:
                raise RegistryUnavailable('Wrong synthetic MAX database')
            latest = _legacy_identity(order.product, row)
            if latest.identity != order:
                raise SettlementConflict('MAX order changed')
            amount = f'{order.amount_kopecks // 100}.{order.amount_kopecks % 100:02d}'
            validate_saved_payment({
                'sum': amount, 'currency': order.currency,
                'products': [{'name': order.product_name, 'price': amount, 'quantity': '1'}],
            }, latest.legacy_max, self.form.hostname)
            for table, product in MAX_TABLES.items():
                used = await _one(db, f'SELECT order_id FROM {table} WHERE provider_payment_id=?', (receipt,))
                if used and (product, used[0]) != (order.product, order.order_num):
                    raise SettlementConflict('Native receipt already used')
            recovery = await _one(
                db, 'SELECT photo_order_id FROM payment_recoveries WHERE provider_payment_id=?', (receipt,),
            )
            if recovery and (order.product, order.order_num) != ('photo', recovery[0]):
                raise SettlementConflict('Native recovery receipt already used')

        if native['status'] != 'pending' and not (
            native['status'] in MAX_PAID_STATES and native['provider_payment_id'] == receipt
        ):
            raise SettlementConflict('MAX order is not available')
        kwargs = {'database_path': self.max_path, 'check_order': verify}
        if order.product == 'credits':
            await database.add_credits(
                int(order.owner), native['credits'], payment_order_id=order.order_num,
                provider_payment_id=receipt, **kwargs,
            )
        else:
            await MAX_WRITERS[order.product](order.order_num, receipt, **kwargs)

    async def apply_web(self, order, job, reference):
        intent = await self.web.store.issued_intent(order.order_num)
        if not intent or (intent.order, intent.binding) != (order, job['entitlement']):
            raise SettlementConflict('Web entitlement does not match the recorded attempt')
        verify_private_file(self.rights_path)
        external_id = _entitlement_event(reference)
        await self.ledger.grant(
            VerifiedGrantEvent(
                order.owner, 'synthetic', external_id, job['received_at'],
                (GrantSpec('image_credit', intent.credits, intent.products, package_ref=order.order_num),),
                (('policy_version', order.offer_version),),
            ),
            idempotency_key=f'payment-core:{external_id}',
        )


def _entitlement_event(reference):
    return fingerprint(reference.provider, reference.merchant_id, reference.provider_payment_id)
