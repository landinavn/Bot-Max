"""Shared Prodamus receipt settlement and isolated TEST provisioning."""

from dataclasses import asdict
from datetime import datetime
from pathlib import Path
import sqlite3
import time

import aiosqlite
from aiohttp import web

from accounts.errors import AccountStorageError, AccountStoreBusy
from commercial_catalog import SERVICE_RIGHTS
from entitlements import EntitlementService, GrantSpec, VerifiedGrantEvent
from entitlements.errors import EntitlementError
from entitlements.schema import DDL as RIGHTS_DDL
from payment_identity import PaymentDecision, PaymentIdentifier, PaymentReference, ProdamusForm
from payment_identity_http import decode_request
from payment_identity_store import MAX_TABLES, SqliteOrderSource, _legacy_identity
from prodamus import _kopecks, validate_saved_payment
from web_payment_checkout import FORM_HOST, SyntheticPayform, WebCheckoutService, WebCheckoutStore

import database
import payment_recovery
from ded_moroz_sales import mark_paid as mark_ded_moroz_paid
from .guard import PaymentAuthorizationError, grant_binding, install_target_guard, target_guard
from .registry import (KEY_FILTER, Observation, ReceiptRegistry, RegistryUnavailable, fingerprint, key,
                       new_private_file, technical, verify_private_file)
from .witness import IndependentWitness, MandatoryRegistry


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


class ReceiptSettlement:
    grant_source = 'synthetic'

    async def _verify_scope(self):
        identity = await self.registry.identity()
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
            raise RegistryUnavailable('Invalid payment scope')
        for path in self.database_paths:
            if self.split is not None and path in self.target_paths.values():
                self.split.verify_target('max' if path == self.max_path else 'web')
            else:
                verify_private_file(path)
            async with aiosqlite.connect(path.as_uri() + '?mode=ro', uri=True) as db:
                marker = await _one(db, self.marker_query)
                if self.witness is None and await target_guard(db) is not None:
                    raise RegistryUnavailable('Mandatory scope requires its independent witness')
            if not marker or marker[0] != identity:
                raise RegistryUnavailable('Target database is outside the payment scope')
        if self.witness is not None:
            await self.registry.verify_targets(self.target_paths)
        return identity

    @property
    def database_paths(self):
        return dict.fromkeys((self.max_path, self.checkout_path, self.rights_path))

    @property
    def target_paths(self):
        return {'max': self.max_path, 'web': self.rights_path}

    async def hold_photo_recovery(self, payment_id, order_num, user_id=None, recovery_number=None):
        await self._verify_scope()
        reference = PaymentReference(self.form.merchant_id, payment_id)
        await self.registry.hold_manual(reference, order_num)
        if self.witness is not None and type(user_id) is int and user_id > 0 and technical(recovery_number):
            binding = payment_recovery.recovery_binding(user_id, payment_id, recovery_number, order_num)

            def remember(db, _):
                original = self.registry._execution(db, reference)
                if (original is None or original['order_num'] != order_num
                        or original['reason'] != 'manual_recovery_required'):
                    return
                db.execute('INSERT OR IGNORE INTO manual_recoveries VALUES (?,?,?,?,?,?,?)',
                           (*key(reference), order_num, recovery_number, user_id, binding))

            await self.registry._run(remember)

    async def webhook(self, request):
        try:
            decoded = await decode_request(request)
            if isinstance(decoded, PaymentDecision):
                return self._rejected(decoded)
            outcome = await self.receive(*decoded)
            if outcome.outcome == 'rejected':
                return self._rejected(outcome)
        except (RegistryUnavailable, PaymentAuthorizationError, AccountStorageError, AccountStoreBusy, sqlite3.Error, OSError):
            return web.Response(status=503, text='Please retry')
        return web.Response(text='OK')

    @staticmethod
    def _rejected(decision):
        status = {'invalid_signature': 403, 'body_too_large': 413,
                  'unsupported_content_type': 415}.get(decision.reason, 400)
        return web.Response(status=status, text='Invalid notification')

    async def receive(self, data, signature):
        received_at = int(self.clock())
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
        if reason and order is None:
            matches = (await self.orders.lookup(evidence.order_num, evidence.reference)).matches
            if len(matches) == 1:
                order = matches[0].identity
        intent = None
        paid_at = None
        has_binding = '_param_binding' in data
        historical = decision.outcome == 'duplicate' and order is not None and order.channel == 'max'
        if historical and self.witness is not None:
            async with aiosqlite.connect(self.max_path.as_uri() + '?mode=ro', uri=True) as db:
                table = next(table for table, product in MAX_TABLES.items() if product == order.product)
                stamp = await _one(db, f'SELECT paid_at FROM {table} WHERE order_id=? AND provider_payment_id=?',
                                   (order.order_num, evidence.reference.provider_payment_id))
            if not stamp or not stamp[0]:
                historical = False
                reason = 'native_history_unverified'
        if evidence.status != 'success':
            reason = reason or 'provider_termination'
        elif not reason and order.channel == 'web':
            paid_at = payment_time(data['date']) if 'date' in data else None
            if 'date' in data and (paid_at is None or paid_at > received_at + 60):
                reason = 'web_payment_time_unverified'
            elif has_binding:
                intent = await self.web.match_checkout_binding(order.order_num, data['_param_binding'], paid_at=paid_at)
            else:
                intent = await self.web.store.issued_intent(
                    order.order_num, paid_at=paid_at, require_ready=True,
                )
            if not reason and (intent is None or intent.order != order):
                reason = 'web_entitlement_unverified'

        currency = data.get('currency', 'RUB' if order is not None else None)
        currency = currency.upper() if isinstance(currency, str) and currency.upper() in ('RUB', 'EUR', 'USD') else None
        amount = payment_amount(data)
        event = fingerprint(
            evidence.order_num, evidence.status, evidence.order_snapshot, amount, currency,
            paid_at, reason, intent.binding if intent is not None else None,
        )
        if intent is not None and reason is None and paid_at is None:
            # Only the first observation needs to be timely. Keep retries stable across expiry.
            observed = await self.web.store.issued_intent(
                order.order_num, paid_at=received_at, require_ready=not has_binding,
            )
            if observed != intent:
                reason = 'web_payment_time_unverified'
        state = await self.registry.accept(Observation(
            evidence.reference, evidence.order_num, event, order, intent.binding if intent is not None else None,
            reason, historical=historical,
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
            if job['product'] == 'photo_recovery':
                await self._apply_manual(job, reference)
                return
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
                if recorded and self.witness is not None:
                    await self.registry.verify_targets(self.target_paths, publish=order.channel)
                    await self.publish_rights(order, saved.legacy_max, reference)
                await self.registry.finish(reference, reason=None if recorded else 'pending_dispute')
                return
            if order.channel == 'max':
                await self.apply_max(order, saved.legacy_max, reference, marker)
            else:
                await self.apply_web(order, job, reference)
        except (SettlementConflict, ValueError, EntitlementError):
            await self.registry.finish(reference, reason='target_binding_conflict')
        else:
            if self.witness is not None:
                await self.registry.verify_targets(self.target_paths, publish=job['channel'])
            await self.publish_rights(order, saved.legacy_max, reference)
            await self.registry.finish(reference)

    async def publish_rights(self, order, native, reference):
        # The live controller can add a separate rights projection after the
        # payment target is committed and witnessed.
        return None

    async def _apply_manual(self, job, reference):
        if self.witness is None:
            raise SettlementConflict('Manual payment requires a mandatory scope')
        request = await self.registry._run(lambda db, _: db.execute(
            f'SELECT order_num,order_number,owner,binding FROM manual_recoveries WHERE {KEY_FILTER}',
            key(reference),
        ).fetchone())
        if not request or (request['order_num'], request['binding']) != (job['order_num'], job['snapshot']):
            raise SettlementConflict('Manual payment binding changed')
        if job['reason']:
            async with aiosqlite.connect(self.max_path.as_uri() + '?mode=ro', uri=True) as db:
                applied = await _one(db, 'SELECT 1 FROM payment_recoveries WHERE provider_payment_id=? AND photo_order_id=? AND user_id=?',
                                     (reference.provider_payment_id, job['order_num'], request['owner']))
            if not applied:
                await self.registry.finish(reference, reason='pending_dispute')
                return
        else:
            permit = await self.registry.authorize_target(
                reference, 'max', 'photo_recovery', reference.provider_payment_id, job['order_num'], job['snapshot'],
            )
            if self.split is None:
                await payment_recovery.fulfill_authorized_recovery(
                    self.max_path, user_id=request['owner'], receipt=reference.provider_payment_id,
                    order_number=request['order_number'], photo_order=request['order_num'], permit=permit,
                )
            else:
                await self.split.apply('max', {'type': 'photo_recovery', 'owner': request['owner'],
                    'order_num': request['order_num'], 'order_number': request['order_number'],
                    'receipt': reference.provider_payment_id, 'permit': permit})

        await self.registry.verify_targets(self.target_paths, publish='max')
        await self.publish_recovery_rights(reference, request['owner'], job['order_num'])
        await self.registry.finish(reference)

    async def publish_recovery_rights(self, reference, owner, order_num):
        return None

    async def _recorded_disputed_grant(self, order, native, reference):
        if order.channel == 'max':
            return native['status'] in MAX_PAID_STATES and native['provider_payment_id'] == reference.provider_payment_id
        async with aiosqlite.connect(self.rights_path.as_uri() + '?mode=ro', uri=True) as db:
            return await _one(db, """SELECT 1 FROM entitlement_events AS e
                JOIN entitlement_grants AS g ON e.id=g.event_id
                WHERE e.source=? AND e.external_id=? AND e.account_id=? AND g.package_ref=?""",
                (self.grant_source, _entitlement_event(reference), order.owner, order.order_num)) is not None

    async def apply_max(self, order, native, reference, marker):
        receipt = reference.provider_payment_id
        permit = None
        if self.witness is not None:
            permit = await self.registry.authorize_target(
                reference, 'max', order.product, receipt, order.order_num, order.snapshot,
            )
        if self.split is not None:
            await self.split.apply('max', {'type': 'order', 'product': order.product, 'order_num': order.order_num,
                                          'receipt': receipt, 'snapshot': order.snapshot, 'permit': permit})
            return
        verify_private_file(self.max_path)
        await apply_native_payment(self.max_path, order, native, receipt, marker, permit, self.form.hostname)

    async def apply_web(self, order, job, reference):
        intent = await self.web.store.issued_intent(order.order_num)
        if not intent or (intent.order, intent.binding) != (order, job['entitlement']):
            raise SettlementConflict('Web entitlement does not match the recorded attempt')
        event, command = web_grant_event(order, intent, job, reference, source=self.grant_source)
        permit = None
        if self.witness is not None:
            permit = await self.registry.authorize_target(reference, 'web', 'entitlement', event.external_id,
                                                          order.order_num, grant_binding(event, command))
        if self.split is not None:
            await self.split.apply('web', {'type': 'grant', 'event': asdict(event), 'command': command, 'permit': permit})
        else:
            verify_private_file(self.rights_path)
            await self.ledger.grant(event, idempotency_key=command, payment_permit=permit)


class SyntheticSettlement(ReceiptSettlement):
    marker_query = 'SELECT identity FROM synthetic_payment_scope'

    def __init__(self, directory: Path, secret: str, *, clock=time.time, web_links=True, witness=None, web_accounts=False, split=None):
        self.root = directory.absolute()
        self.form = ProdamusForm(MERCHANT, FORM_HOST, secret)
        self.clock = clock
        if witness is not None and type(witness) is not IndependentWitness:
            raise ValueError('Explicit independent synthetic witness required')
        self.witness = witness
        self.max_path = self.root / 'max-synthetic.sqlite3'
        if web_accounts and witness is None:
            raise ValueError('Integrated Web requires its independent payment witness')
        if split is not None and (witness is None or web_accounts):
            raise ValueError('Split rehearsal needs its own witnessed MAX and Web targets')
        self.split = split
        self.web_accounts = web_accounts
        self.rights_path = (self.root.parent / 'accounts.sqlite3' if web_accounts
                            else self.root / 'web-rights-synthetic.sqlite3')
        if split is not None:
            self.max_path = split.max.database
            self.rights_path = split.web.database
        self.checkout_path = self.rights_path if web_accounts else self.root / 'web-orders-synthetic.sqlite3'
        self.registry = (ReceiptRegistry(self.root, clock=clock) if witness is None
                         else MandatoryRegistry(self.root, witness, clock=clock, checkout_path=self.checkout_path, split=split))
        self.web = WebCheckoutService(
            WebCheckoutStore(self.checkout_path), SyntheticPayform(), secret,
            clock=clock, issue_enabled=web_links,
        )
        self.ledger = EntitlementService(self.rights_path, clock=lambda: int(self.clock()))
        self.orders = SqliteOrderSource(self.max_path, self.web.store)
        # Native evidence distinguishes a migrated historical success from an
        # unfinished registry submission. Registry conflicts are resolved atomically in accept.
        self.identifier = PaymentIdentifier(self.form, self.orders)

    @classmethod
    async def provision(cls, directory: Path, secret: str, *, clock=time.time, witness=None, web_accounts=False, web_links=True, split=None):
        """One-time setup. Opening a scope and accepting webhooks never create it."""
        scope = cls(directory, secret, clock=clock, witness=witness, web_accounts=web_accounts, web_links=web_links, split=split)
        if web_accounts:
            verify_private_file(scope.rights_path)
            async with aiosqlite.connect(scope.rights_path.as_uri() + '?mode=ro', uri=True) as db:
                if await _one(db, 'SELECT version FROM account_data_test_format') != ('account-data-test-v1',):
                    raise RegistryUnavailable('Integrated accounts must be an isolated TEST snapshot')
        scope.root.mkdir(mode=0o700, exist_ok=False)
        identity = scope.registry.provision()
        for path in scope.database_paths:
            if not (web_accounts and path == scope.rights_path):
                new_private_file(path)
        await database.init_db(database_path=scope.max_path)
        await scope.web.store.install()
        for path in scope.database_paths:
            async with aiosqlite.connect(path.as_uri() + '?mode=rw', uri=True) as db:
                await db.execute('BEGIN IMMEDIATE')
                await db.execute('CREATE TABLE synthetic_payment_scope(identity TEXT PRIMARY KEY NOT NULL) STRICT')
                await db.execute('INSERT INTO synthetic_payment_scope VALUES (?)', (identity,))
                if path == scope.rights_path and not web_accounts:
                    # Only the authenticated account identity table needed by the RC1 ledger.
                    await db.execute('CREATE TABLE accounts(id TEXT PRIMARY KEY NOT NULL)')
                    for statement in RIGHTS_DDL.values():
                        await db.execute(statement)
                if witness is not None and path in scope.target_paths.values():
                    audience = 'max' if path == scope.max_path else 'web'
                    public = (witness.key_path, witness.key_pin) if split is None else (split.public_key, split.public_pin)
                    await install_target_guard(db, identity, audience, *public)
                    new_private_file(Path(str(path) + '.mandatory'))
                await db.commit()
        return scope


async def apply_native_payment(path, order, native, receipt, marker, permit, form_host, *, live=False):
    async def verify(db, row):
        actual = await _one(db, 'SELECT identity FROM live_payment_scope' if live else 'SELECT identity FROM synthetic_payment_scope')
        if not actual or actual[0] != marker:
            raise RegistryUnavailable('Wrong synthetic MAX database')
        latest = _legacy_identity(order.product, row)
        if latest.identity != order:
            raise SettlementConflict('MAX order changed')
        amount = f'{order.amount_kopecks // 100}.{order.amount_kopecks % 100:02d}'
        validate_saved_payment({
            'sum': amount, 'currency': order.currency,
            'products': [{'name': order.product_name, 'price': amount, 'quantity': '1'}],
        }, latest.legacy_max, form_host)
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
    kwargs = {'database_path': path, 'check_order': verify, 'payment_permit': permit}
    if order.product == 'credits':
        await database.add_credits(
            int(order.owner), native['credits'], payment_order_id=order.order_num,
            provider_payment_id=receipt, **kwargs,
        )
    else:
        await MAX_WRITERS[order.product](order.order_num, receipt, **kwargs)


def _entitlement_event(reference):
    return fingerprint(reference.provider, reference.merchant_id, reference.provider_payment_id)


def web_grant_event(order, intent, job, reference, *, source='synthetic'):
    external_id = _entitlement_event(reference)
    if order.product == 'postcards':
        grant = GrantSpec('image_credit', intent.credits, intent.products, package_ref=order.order_num)
    elif order.product in ('musical_direct', 'musical_upsell') and (intent.credits, intent.products) == (1, (order.product,)):
        grant = GrantSpec('musical_order', 1, (order.product,), package_ref=order.order_num, order_ref=order.order_num)
    elif order.product in SERVICE_RIGHTS and intent.products == (order.product,):
        kind = SERVICE_RIGHTS[order.product]
        order_ref = None if kind == 'animation' else order.order_num
        grant = GrantSpec(kind, intent.credits, (order.product,), package_ref=order.order_num, order_ref=order_ref)
    else:
        raise PaymentAuthorizationError('Unknown Web settlement product')
    return VerifiedGrantEvent(
        order.owner, source, external_id, job['received_at'],
        (grant,),
        (('policy_version', order.offer_version),),
    ), f'payment-core:{external_id}'
