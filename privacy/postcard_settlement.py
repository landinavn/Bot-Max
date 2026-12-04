"""Synthetic entitlement reservation and settlement. No application ledger integration."""

from enum import StrEnum
from uuid import uuid4

from .errors import PrivacyAccessDenied
from .postcard_drafts import PostcardDraftRepository


class Entitlement(StrEnum):
    PROMO = 'promo'
    TRIAL = 'trial'
    CREDIT = 'credit'
    PAID_ORDER = 'paid_order'
    ADMIN = 'admin'


class SettlementState(StrEnum):
    RESERVED = 'reserved'
    RESULT_CONFIRMED = 'result_confirmed'
    CHARGED = 'charged'
    RELEASED = 'released'
    REVIEW = 'review'


class SyntheticSettlement:
    def __init__(self, repository: PostcardDraftRepository):
        if not isinstance(repository, PostcardDraftRepository):
            raise ValueError('Synthetic settlement storage is required.')
        self.repository = repository

    def issue_fixture(self, actor, kind: Entitlement, *, reference=None):
        if not isinstance(kind, Entitlement):
            raise ValueError('Expected a synthetic entitlement kind.')
        with self.repository._transaction(write=True) as db:
            db.execute('INSERT INTO fixture_entitlements VALUES (?,?,?)',
                       (reference or str(uuid4()), actor.subject.identifier, kind))

    @staticmethod
    def _lookup(db, draft):
        row = db.execute('SELECT owner,state,evidence FROM fixture_settlements WHERE operation=?',
                         (draft.image_operation,)).fetchone()
        if row is None:
            return None
        if row[0] != draft.peer.actor.subject.identifier:
            raise PrivacyAccessDenied('Reservation owner does not match.')
        return SettlementState(row[1]), row[2]

    def status(self, draft):
        with self.repository._transaction() as db:
            current = self._lookup(db, draft)
        return current[0] if current else None

    def reserve(self, draft):
        with self.repository._transaction(write=True) as db:
            self.repository._assert_current(db, draft)
            current = self._lookup(db, draft)
            if current:
                return current[0] is SettlementState.RESERVED
            owner = draft.peer.actor.subject.identifier
            unit = db.execute(
                """SELECT id FROM fixture_entitlements e WHERE owner=? AND NOT EXISTS (
                     SELECT 1 FROM fixture_settlements s WHERE s.unit=e.id AND s.state<>'released'
                   ) ORDER BY CASE kind WHEN 'admin' THEN 0 WHEN 'paid_order' THEN 1 WHEN 'promo' THEN 2
                                       WHEN 'trial' THEN 3 ELSE 4 END, id LIMIT 1""", (owner,),
            ).fetchone()
            if not unit:
                return False
            db.execute('INSERT INTO fixture_settlements VALUES (?,?,?,?,NULL)',
                       (draft.image_operation, owner, unit[0], SettlementState.RESERVED))
            return True

    def confirm_result(self, draft, evidence):
        # Confirm the durable artifact in a separate read before advancing money state.
        artifact = self.repository.artifact(draft, 'result')
        if artifact is None or artifact[1] != evidence:
            raise PrivacyAccessDenied('Durable result evidence is required.')
        return self._transition(draft, SettlementState.RESULT_CONFIRMED,
                                {SettlementState.RESERVED, SettlementState.REVIEW}, evidence)

    def settle(self, draft, evidence):
        return self._transition(draft, SettlementState.CHARGED, {SettlementState.RESULT_CONFIRMED}, evidence)

    def release_unsent(self, draft):
        return self._transition(draft, SettlementState.RELEASED, {SettlementState.RESERVED})

    def hold(self, draft):
        return self._transition(draft, SettlementState.REVIEW,
                                {SettlementState.RESERVED, SettlementState.RESULT_CONFIRMED})

    def _transition(self, draft, target, sources, evidence=None):
        with self.repository._transaction(write=True) as db:
            self.repository._assert_current(db, draft)
            current = self._lookup(db, draft)
            if current is None:
                return False
            state, known = current
            if known is not None and evidence is not None and known != evidence:
                raise PrivacyAccessDenied('Settlement evidence does not match.')
            if state == target or (state is SettlementState.CHARGED and target is SettlementState.RESULT_CONFIRMED):
                return known == evidence
            if state not in sources:
                return False
            db.execute('UPDATE fixture_settlements SET state=?,evidence=? WHERE operation=?',
                       (target, known or evidence, draft.image_operation))
            return True
