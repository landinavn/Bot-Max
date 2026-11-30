"""Authenticated, append-only reconciliation actions for the synthetic authority."""

import asyncio
from dataclasses import asdict, dataclass
import hmac
from uuid import UUID

from payment_identity import PaymentReference
from prodamus import validate_saved_payment

from .guard import digest, mac
from .registry import KEY_FILTER, key, technical


class ReviewConflict(RuntimeError):
    """The review is closed or cannot safely authorize this payment."""


@dataclass(frozen=True)
class VerifiedEvidence:
    """Synthetic provider inquiry. The tag is issued separately from operator credentials."""

    event_key: str
    receipt: str | None
    outcome: str
    order_num: str | None = None
    owner: str | None = None
    amount_kopecks: int | None = None
    currency: str | None = None
    paid_at: int | None = None


def evidence_tag(witness, evidence):
    """Test evidence issuer. Production inquiry and issuer isolation require a separate profile."""
    return mac(witness.secret(), 'synthetic-provider-inquiry', asdict(evidence))


def comparable_order(order, native, form_host):
    price = f'{order.amount_kopecks // 100}.{order.amount_kopecks % 100:02d}'
    validate_saved_payment({
        'sum': price, 'currency': order.currency,
        'products': [{'name': order.product_name, 'price': price, 'quantity': '1'}],
    }, native, form_host)


class OperatorService:
    def __init__(self, scope):
        if scope.witness is None:
            raise ValueError('Operator actions require the independent synthetic witness')
        self.scope = scope
        self.registry = scope.registry

    async def _authorize(self, actor, token):
        await asyncio.to_thread(self.scope.witness.authorize_operator, actor, token)
        await self.scope._verify_scope()

    async def pending(self, actor, token):
        await self._authorize(actor, token)

        def list_open(db, _):
            return [dict(row) for row in db.execute("""
                SELECT q.event_key,q.receipt,q.order_num,q.reason,
                       COALESCE(q.amount_kopecks,CASE WHEN m.owner IS NOT NULL THEN 59000 END) AS amount_kopecks,
                       COALESCE(q.currency,CASE WHEN m.owner IS NOT NULL THEN 'RUB' END) AS currency,
                       COALESCE(q.channel, CASE WHEN r.order_num=q.order_num THEN r.channel END,
                                CASE WHEN m.order_num=q.order_num THEN 'max' END) AS channel
                FROM reconciliation_required q
                LEFT JOIN receipts r USING(provider,merchant,receipt)
                LEFT JOIN manual_recoveries m USING(provider,merchant,receipt)
                LEFT JOIN operator_decisions d USING(event_key)
                WHERE d.id IS NULL ORDER BY q.received_at,q.event_key LIMIT 128
            """)]

        return await self.registry._run(list_open)

    async def decide(self, actor, token, *, decision_id, action, reason, evidence, tag):
        await self._authorize(actor, token)
        if (not isinstance(decision_id, str) or str(UUID(decision_id)) != decision_id
                or action not in ('settle', 'close') or not technical(reason)):
            raise ValueError('Decision, technical reason and canonical ID required')
        outcome = 'paid' if action == 'settle' else 'not_confirmed'
        if (type(evidence) is not VerifiedEvidence or evidence.outcome != outcome or not isinstance(tag, str)
                or len(tag) != 64 or not tag.isascii()
                or not hmac.compare_digest(evidence_tag(self.scope.witness, evidence), tag)):
            raise PermissionError('Independent verified provider evidence required')
        proof = digest(asdict(evidence))
        signature = (actor, action, reason, proof, evidence.event_key)

        def inspect(db, _):
            prior = db.execute(
                'SELECT actor,action,reason,evidence,event_key FROM operator_decisions WHERE id=?', (decision_id,),
            ).fetchone()
            if prior and tuple(prior) != signature:
                raise ReviewConflict('Decision ID is already bound')
            event = db.execute('SELECT * FROM reconciliation_required WHERE event_key=?', (evidence.event_key,)).fetchone()
            if not event or event['merchant'] != self.scope.form.merchant_id or event['receipt'] != evidence.receipt:
                raise ReviewConflict('Evidence does not match the held notification')
            return event, prior is not None

        event, replay = await self.registry._run(inspect)
        reference = PaymentReference(event['merchant'], event['receipt']) if event['receipt'] else None
        if replay:
            if action == 'settle':
                await self.scope.settle(reference)
            return
        target = await self._target(reference, evidence) if action == 'settle' else None

        def record(db, _):
            previous = db.execute('SELECT id,actor,action,reason,evidence FROM operator_decisions WHERE event_key=?',
                                  (evidence.event_key,)).fetchone()
            if previous:
                if tuple(previous) != (decision_id, *signature[:4]):
                    raise ReviewConflict('Another operator already resolved this event')
                return
            if target:
                order_num, channel, product, snapshot, entitlement = target
                row = db.execute(f'SELECT * FROM receipts WHERE {KEY_FILTER}', key(reference)).fetchone()
                if (not row or row['state'] != 'reconciliation_required'
                        or (row['snapshot'] and row['order_num'] != order_num)):
                    raise ReviewConflict('Receipt already settled, pending or bound to another order')
                old = db.execute('SELECT provider,merchant,receipt FROM order_claims WHERE order_num=?',
                                 (order_num,)).fetchone()
                if old and tuple(old) != key(reference):
                    raise ReviewConflict('Another receipt already holds this order')
                if not old:
                    db.execute('INSERT INTO order_claims VALUES (?,?,?,?)', (order_num, *key(reference)))
                db.execute(f"UPDATE receipts SET state='received',reason=NULL WHERE {KEY_FILTER}", key(reference))
            db.execute(
                'INSERT INTO operator_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (decision_id, evidence.event_key, actor, reason, proof, action,
                 *(key(reference) if reference else (None, None, None)),
                 *(target if target else (None,) * 5), int(self.scope.clock())),
            )

        await self.registry._run(record)
        if target:
            await self.scope.settle(reference)

    async def _target(self, reference, evidence):
        if (reference is None or not technical(evidence.order_num) or not technical(evidence.owner)
                or type(evidence.amount_kopecks) is not int or evidence.amount_kopecks <= 0):
            raise ReviewConflict('Verified order, owner and amount required')
        found = await self.scope.orders.lookup(evidence.order_num, reference)
        if found.native_bindings:
            raise ReviewConflict('The payment or order is already used in native history')

        manual = await self.registry._run(lambda db, _: db.execute(
            f'SELECT order_num,owner,binding FROM manual_recoveries WHERE {KEY_FILTER}', key(reference),
        ).fetchone())
        if manual:
            if (found.matches or (evidence.order_num, evidence.owner) != (manual['order_num'], str(manual['owner']))
                    or (evidence.amount_kopecks, evidence.currency) != (59000, 'RUB')):
                raise ReviewConflict('Verified payment does not match the recovery request')
            return evidence.order_num, 'max', 'photo_recovery', manual['binding'], None
        if len(found.matches) != 1:
            raise ReviewConflict('The order is missing or ambiguous')
        saved, = found.matches
        order = saved.identity
        if (order.owner, order.amount_kopecks, order.currency) != (
            evidence.owner, evidence.amount_kopecks, evidence.currency,
        ):
            raise ReviewConflict('Verified payment does not match the saved order')
        entitlement = None
        if order.channel == 'max':
            if saved.legacy_max['status'] != 'pending':
                raise ReviewConflict('Native order already used')
            comparable_order(order, saved.legacy_max, self.scope.form.hostname)
        else:
            if type(evidence.paid_at) is not int or evidence.paid_at > int(self.scope.clock()) + 60:
                raise ReviewConflict('Web evidence requires a verified payment time')
            intent = await self.scope.web.store.issued_intent(order.order_num, paid_at=evidence.paid_at)
            if not intent or intent.order != order:
                raise ReviewConflict('No matching issued Web attempt')
            entitlement = intent.binding
        return order.order_num, order.channel, order.product, order.snapshot, entitlement
