"""Append-only local dispatch protocol. The caller owns all transport and settlement."""

from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
import json
import time
from uuid import uuid4

from .errors import InvalidPrivacyInput, PrivacyAccessDenied
from .repository import DispatchRepository


class State(StrEnum):
    PENDING = 'pending'
    WAITING = 'waiting'
    AUTHORIZED = 'authorized'
    CLAIMED = 'claimed'
    BLOCKED = 'blocked'
    STARTED = 'dispatch_started'
    SENT = 'sent'
    SUBMITTED = 'submitted'
    UNCERTAIN = 'uncertain'
    COMPLETED = 'completed'
    CANCELLED = 'cancelled'


def digest(*parts):
    return sha256(json.dumps(parts, ensure_ascii=True, separators=(',', ':')).encode('ascii')).hexdigest()


@dataclass(frozen=True)
class Operation:
    key: str
    binding: str
    initial: State

    @classmethod
    def create(cls, kind: str, key: str, *binding):
        if kind not in ('marketing', 'provider') or not isinstance(key, str) or not 1 <= len(key) <= 512:
            raise InvalidPrivacyInput('Invalid trusted operation identifier.')
        return cls(digest(kind, key), digest(kind, key, *binding),
                   State.PENDING if kind == 'marketing' else State.WAITING)


@dataclass(frozen=True)
class Claim:
    operation: Operation
    token: str


class DispatchJournal:
    def __init__(self, repository: DispatchRepository, *, clock=time.time):
        if not isinstance(repository, DispatchRepository):
            raise InvalidPrivacyInput('Dispatch requires a guarded registry.')
        self._repository = repository
        self._clock = clock

    def state(self, operation: Operation, *, campaign_template: Operation | None = None) -> State | None:
        with self._repository._transaction() as db:
            if campaign_template is not None:
                _latest(db, campaign_template)
            row = _latest(db, operation)
            return row[0] if row else None

    def claim(self, operation: Operation, permits, *, lease_seconds: int = 30,
              campaign_template: Operation | None = None) -> Claim | None:
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 300:
            raise InvalidPrivacyInput('Invalid dispatch lease.')
        with self._repository._transaction(write=True) as db:
            return self._claim(db, operation, permits, lease_seconds, campaign_template)

    def _claim(self, db, operation, permits, lease_seconds, campaign_template):
        now = int(self._clock())
        row = _latest(db, operation)
        if campaign_template is not None and _latest(db, campaign_template) is None:
            _append(db, campaign_template, State.PENDING, now)
        if row is None:
            _append(db, operation, operation.initial, now)
        elif (row[0] not in (State.PENDING, State.WAITING, State.AUTHORIZED, State.CLAIMED, State.BLOCKED)
              or (row[0] is State.CLAIMED and row[2] > now)):
            return None
        if not permits(db):
            if not row or row[0] is not State.BLOCKED:
                _append(db, operation, State.BLOCKED, now)
            return None
        token = str(uuid4())
        if operation.initial is State.WAITING:
            _append(db, operation, State.AUTHORIZED, now)
        _append(db, operation, State.CLAIMED, now, token, now + lease_seconds)
        return Claim(operation, token)

    def begin(self, claim: Claim, permits) -> bool:
        with self._repository._transaction(write=True) as db:
            return self._begin(db, claim, permits)

    def _begin(self, db, claim, permits):
        now = int(self._clock())
        row = _latest(db, claim.operation)
        if not row or row[0] is not State.CLAIMED or row[1] != claim.token or row[2] <= now:
            return False
        if not permits(db):
            _append(db, claim.operation, State.BLOCKED, now)
            return False
        _append(db, claim.operation, State.STARTED, now, claim.token)
        return True

    def prepare_marketing(self, operation, campaign_template, permits):
        """Claim and mark one part in the same verified transaction, before any network I/O."""
        if operation.initial is not State.PENDING:
            raise InvalidPrivacyInput('Expected a marketing operation.')
        with self._repository._transaction(write=True) as db:
            claim = self._claim(db, operation, permits, 30, campaign_template)
            if claim and self._begin(db, claim, permits):
                return claim, State.STARTED
            row = _latest(db, operation)
            return None, row[0] if row else None

    def finish(self, claim: Claim, state: State) -> bool:
        """Record a trusted outcome. UNCERTAIN never authorizes another POST."""
        if claim.operation.initial is State.PENDING:
            permitted = {
                State.SENT: {State.STARTED, State.UNCERTAIN},
                State.UNCERTAIN: {State.STARTED},
            }
        else:
            permitted = {
                State.SUBMITTED: {State.STARTED, State.UNCERTAIN},
                State.COMPLETED: {State.SUBMITTED, State.UNCERTAIN},
                State.UNCERTAIN: {State.STARTED, State.SUBMITTED},
            }
        if state not in permitted:
            raise InvalidPrivacyInput('Invalid dispatch outcome.')
        with self._repository._transaction(write=True) as db:
            row = _latest(db, claim.operation)
            if not row or row[1] != claim.token or row[0] not in permitted[state]:
                return False
            _append(db, claim.operation, state, int(self._clock()), claim.token)
            return True

    def record_rejection(self, claim: Claim, *, evidence: str) -> bool:
        """Fence a provider command that returned an independently classified terminal rejection."""
        if claim.operation.initial is not State.WAITING or not isinstance(evidence, str) or not evidence:
            raise InvalidPrivacyInput('A verified provider rejection is required.')
        with self._repository._transaction(write=True) as db:
            row = _latest(db, claim.operation)
            if not row or row[1] != claim.token or row[0] is not State.STARTED:
                return False
            _append(db, claim.operation, State.CANCELLED, int(self._clock()), claim.token,
                    evidence=digest('verified-provider-rejection', evidence))
            return True

    def reconcile(self, operation: Operation, *, verified_receipt: str, outcome: State) -> bool:
        """Record independent, authoritative success. Never dispatch from recovery."""
        expected = State.SENT if operation.initial is State.PENDING else State.COMPLETED
        if (outcome is not expected or not isinstance(verified_receipt, str)
                or not 1 <= len(verified_receipt) <= 256):
            raise InvalidPrivacyInput('Invalid independently verified outcome.')
        with self._repository._transaction(write=True) as db:
            row = _latest(db, operation)
            if not row or row[0] not in (State.STARTED, State.SUBMITTED, State.UNCERTAIN):
                return False
            _append(db, operation, outcome, int(self._clock()), row[1],
                    evidence=digest('verified-receipt', verified_receipt))
            return True

    def record_saved(self, operation: Operation, proof: str, *, completed=False) -> bool:
        """Accept a digest from the caller's verified durable result store, never issue a claim."""
        if (operation.initial is not State.WAITING or len(proof) != 64
                or any(char not in '0123456789abcdef' for char in proof)):
            raise InvalidPrivacyInput('Invalid saved result proof.')
        target = State.COMPLETED if completed else State.SUBMITTED
        with self._repository._transaction(write=True) as db:
            row = _latest(db, operation)
            if not row or row[0] not in (State.STARTED, State.SUBMITTED, State.UNCERTAIN, State.COMPLETED):
                return False
            if row[3] is not None and row[3] != proof:
                raise PrivacyAccessDenied('Saved result does not match the dispatch receipt.')
            if row[0] is State.COMPLETED:
                return row[3] == proof
            if row[0] != target or row[3] is None:
                _append(db, operation, target, int(self._clock()), row[1], evidence=proof)
            return True

    def cancel(self, operation: Operation) -> bool:
        with self._repository._transaction(write=True) as db:
            row = _latest(db, operation)
            if row and row[0] is State.CANCELLED:
                return True
            if row and row[0] not in (State.PENDING, State.WAITING, State.BLOCKED, State.CLAIMED, State.AUTHORIZED):
                return False
            _append(db, operation, State.CANCELLED, int(self._clock()))
            return True


def _latest(db, operation):
    row = db.execute(
        'SELECT binding, state, fence, lease_until, evidence FROM dispatch_events WHERE operation=? ORDER BY id DESC LIMIT 1',
        (operation.key,),
    ).fetchone()
    if row is None:
        return None
    if row[0] != operation.binding:
        raise PrivacyAccessDenied('Dispatch key belongs to another operation binding.')
    return State(row[1]), row[2], row[3], row[4]


def _append(db, operation, state, now, token=None, lease=None, *, evidence=None):
    db.execute(
        'INSERT INTO dispatch_events (operation,binding,state,fence,lease_until,recorded_at,evidence) VALUES (?,?,?,?,?,?,?)',
        (operation.key, operation.binding, state, token, lease, now, evidence),
    )
