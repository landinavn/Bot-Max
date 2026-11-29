"""Authenticated lifecycle commands on synthetic registries only."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from uuid import uuid4

from privacy.errors import InvalidPrivacyInput, PrivacyAccessDenied, RegistryUnavailable
from privacy.models import utc_timestamp, validate_uuid
from privacy.registry_executor import run_synthetic
from privacy.service import PrivacyService

from .inventory import TestInventory
from .models import (
    Category, Disposition, InvalidTransition, Kind, Operator, OrderState, Outcome,
    Provider, Reason, Receipt, Role, Scope, Selection, State, Store, authenticated,
)
from .planner import Plan, Task, build_plan
from .policies import PROPOSED, Policy
from .repository import (
    Checkpoint, SyntheticLifecycleRepository, SyntheticWitnessRepository, append_event,
    encode, event_replay, fingerprint, read_request,
)


_PROOF_OUTCOMES = frozenset({Outcome.VERIFIED_TEST_REMOVAL, Outcome.VERIFIED_EXTERNAL_TEST,
                             Outcome.RESTRICTED, Outcome.RETAINED})
_UNCERTAIN = frozenset({Outcome.EXTERNAL_PENDING, Outcome.RESPONSE_UNKNOWN, Outcome.FAILED})
_RESULTS = {
    Disposition.ELIGIBLE: {Outcome.VERIFIED_TEST_REMOVAL, Outcome.RESTRICTED},
    Disposition.RESTRICT: {Outcome.RESTRICTED},
    Disposition.RETAIN: {Outcome.RETAINED},
    Disposition.REVIEW: {Outcome.RESTRICTED},
    Disposition.EXTERNAL: {Outcome.EXTERNAL_PENDING, Outcome.VERIFIED_EXTERNAL_TEST},
    Disposition.UNKNOWN_OWNER: set(),
}


class LifecycleService:
    def __init__(self, repository, witness, expected_checkpoint, inventory, *,
                 operators=(), policy=PROPOSED, clock=None, inventory_provider=None):
        if (type(repository) is not SyntheticLifecycleRepository
                or type(witness) is not SyntheticWitnessRepository
                or repository.path.parent == witness.path.parent
                or not isinstance(expected_checkpoint, Checkpoint)
                or type(inventory) is not TestInventory
                or (inventory_provider is not None and not callable(inventory_provider))
                or (policy is not None and not isinstance(policy, Policy))
                or not isinstance(operators, tuple)
                or any(not isinstance(operator, Operator) for operator in operators)
                or len({operator.ref for operator in operators}) != len(operators)):
            raise InvalidPrivacyInput('Independent TEST lifecycle authorities are required.')
        self._repository = repository
        self._witness = witness
        self._checkpoint = expected_checkpoint
        self._base_inventory = inventory
        self._inventory_provider = inventory_provider
        self._operators = frozenset(operators)
        self._policy = policy
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def _inventory(self):
        if self._inventory_provider is None:
            return self._base_inventory
        inventory = self._inventory_provider()
        if type(inventory) is not TestInventory:
            raise RegistryUnavailable('TEST inventory is unavailable.')
        return inventory

    async def submit(self, actor, selection, command_key):
        subject = authenticated(actor)
        validate_uuid(command_key)
        if not isinstance(selection, Selection):
            raise InvalidPrivacyInput('Invalid lifecycle selection.')
        principal = f'{actor.channel}:{subject.identifier}'
        binding = fingerprint('submit', asdict(selection))

        def job():
            # The witness lookup is read-only; no external processing under SQLite locks.
            recovered = self._recover(self._inventory)
            with self._repository._transaction(write=True) as db:
                replay = event_replay(db, principal, command_key, binding)
                if replay:
                    return replay
                if selection.material_ref is not None:
                    recovered.available.select(subject, selection)
                now = utc_timestamp(self._clock())
                request_id = str(uuid4())
                version = self._policy.version if self._policy else None
                db.execute(
                    '''INSERT INTO lifecycle_requests
                       (id,namespace,subject_ref,kind,scope,material_ref,policy_version,state,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)''',
                    (request_id, subject.namespace, subject.identifier, selection.kind, selection.scope,
                     selection.material_ref, version, State.RECEIVED, now),
                )
                append_event(db, request_id, principal, command_key, binding, 'submit', State.RECEIVED, now)
                return Receipt(request_id, State.RECEIVED)

        return await run_synthetic(job)

    async def status(self, actor, request_id):
        subject = authenticated(actor)
        validate_uuid(request_id)

        def job():
            with self._repository._transaction() as db:
                return _require_request(db, request_id, subject)

        return await run_synthetic(job)

    async def information(self, actor):
        subject = authenticated(actor)

        def job():
            view = self._recover(self._inventory)
            rows = tuple(row for row in view.available.materials if row.owner == subject)
            return tuple(replace(row, dependencies=view.available.references(subject, row)[0]) for row in rows)

        return await run_synthetic(job)

    async def withdraw(self, actor, permission, scope, document, command_key):
        authenticated(actor)
        # Consent evidence and withdrawal use the existing core and priority lane.
        return await run_synthetic(PrivacyService(self._repository).revoke, actor, permission, scope,
                                   document, command_key, priority=True)

    async def verify(self, actor, request_id, key):
        return await self._self_command(actor, request_id, key, 'verify', (State.RECEIVED,),
                                        State.IDENTITY_VERIFIED)

    async def cancel(self, actor, request_id, key):
        # A cancellation is not consent and cannot lift a restriction already recorded.
        return await self._self_command(actor, request_id, key, 'cancel',
                                        (State.RECEIVED, State.IDENTITY_VERIFIED, State.REVIEWING,
                                         State.RESTRICTED, State.PLANNED), State.CANCELLED)

    async def restrict(self, actor, request_id, key):
        subject = authenticated(actor)

        def action(db, request, when, command):
            _require_state(request, State.IDENTITY_VERIFIED, State.REVIEWING)
            if request.selection.kind not in (Kind.RESTRICT, Kind.DELETE):
                raise InvalidTransition('This request cannot restrict processing.')
            self._mark(db, request, command, request.selection, Outcome.RESTRICTED, when)
            return State.RESTRICTED

        return await self._command(f'{actor.channel}:{subject.identifier}', subject, request_id, key,
                                   'restrict', action, priority=True)

    async def review(self, operator, request_id, key):
        return await self._staff_command(operator, Role.REVIEWER, request_id, key, 'review',
                                         (State.IDENTITY_VERIFIED,), State.REVIEWING)

    async def deliver_information(self, operator, request_id, key):
        """Record availability of the synthetic local view; report external work separately."""
        principal = self._staff(operator, Role.REVIEWER)

        def action(db, request, when, command):
            _require_state(request, State.REVIEWING)
            if request.selection.kind is not Kind.INFORMATION:
                raise InvalidTransition('This is not an information request.')
            rows = self._recover(self._inventory, db).available.select(request.subject, request.selection)
            if any(row.external or row.store is Store.EXTERNAL for row in rows):
                return State.EXTERNAL_PENDING
            return State.COMPLETED

        return await self._command(principal, None, request_id, key, 'deliver_information', action)

    async def dry_run(self, actor, selection, *, expiry_only=False):
        subject = authenticated(actor)
        if not isinstance(selection, Selection) or selection.kind is Kind.INFORMATION or type(expiry_only) is not bool:
            raise InvalidPrivacyInput('Invalid dry-run selection.')

        def job():
            return build_plan(self._recover(self._inventory).available, subject, selection,
                              self._policy, self._clock(), expiry_only=expiry_only)

        return await run_synthetic(job)

    async def plan(self, operator, request_id, key, *, expiry_only=False):
        principal = self._staff(operator, Role.REVIEWER)
        if type(expiry_only) is not bool:
            raise InvalidPrivacyInput('Invalid expiry selection.')

        def action(db, request, when, command):
            _require_state(request, State.REVIEWING, State.RESTRICTED)
            if request.selection.kind is Kind.INFORMATION:
                raise InvalidTransition('Use the information view for this request.')
            version = self._policy.version if self._policy else None
            if request.policy_version != version:
                raise InvalidTransition('The policy version requires a new review.')
            result = build_plan(self._recover(self._inventory, db).available, request.subject,
                                request.selection, self._policy, datetime.fromisoformat(when),
                                expiry_only=expiry_only)
            db.executemany('INSERT INTO lifecycle_tasks VALUES (?,?,?,?)',
                           ((request.id, i, _encode_task(task), Outcome.PENDING)
                            for i, task in enumerate(result.tasks, start=1)))
            db.execute('UPDATE lifecycle_requests SET expiry_only=? WHERE id=?', (expiry_only, request.id))
            return State.PLANNED

        return await self._command(principal, None, request_id, key, 'plan', action, binding_parts=(expiry_only,))

    async def read_plan(self, actor, request_id):
        subject = authenticated(actor)
        validate_uuid(request_id)

        def job():
            with self._repository._transaction() as db:
                request = _require_request(db, request_id, subject)
                return Plan(subject, request.policy_version, tuple(_tasks(db, request_id)))

        return await run_synthetic(job)

    async def history(self, actor, request_id, *, after=0, limit=50):
        subject = authenticated(actor)
        validate_uuid(request_id)
        if type(after) is not int or not 0 <= after < 2**63 or type(limit) is not int or not 1 <= limit <= 50:
            raise InvalidPrivacyInput('Invalid lifecycle history page.')

        def job():
            with self._repository._transaction() as db:
                _require_request(db, request_id, subject)
                return tuple(db.execute(
                    '''SELECT id,operation,state,occurred_at,task_id,outcome FROM lifecycle_events
                       WHERE request_id=? AND id>? ORDER BY id LIMIT ?''', (request_id, after, limit),
                ))

        return await run_synthetic(job)

    async def approve(self, operator, request_id, key):
        principal = self._staff(operator, Role.APPROVER)

        def action(db, request, when, command):
            _require_state(request, State.PLANNED)
            if request.selection.kind is Kind.DELETE and not (
                    self._policy and self._policy.allows_planning and self._policy.version == request.policy_version):
                raise InvalidTransition('An active TEST retention policy is required.')
            if not next(_tasks(db, request.id), None):
                raise InvalidTransition('There is no verified scope to approve.')
            return State.APPROVED

        return await self._command(principal, None, request_id, key, 'approve', action)

    async def start_simulation(self, operator, request_id, key):
        return await self._staff_command(operator, Role.EXECUTOR, request_id, key, 'start_simulation',
                                         (State.APPROVED,), State.EXECUTING)

    async def record_simulation(self, operator, request_id, key, task_id, outcome, *, proof_ref=None):
        principal = self._staff(operator, Role.EXECUTOR)
        if (type(task_id) is not int or not 1 <= task_id < 2**63 or not isinstance(outcome, Outcome)
                or outcome is Outcome.PENDING):
            raise InvalidPrivacyInput('Invalid simulation result.')
        if outcome in _PROOF_OUTCOMES:
            validate_uuid(proof_ref)
        elif proof_ref is not None:
            raise InvalidPrivacyInput('Unexpected evidence reference.')

        def action(db, request, when, command):
            _require_state(request, State.EXECUTING, State.PARTIAL, State.EXTERNAL_PENDING,
                           State.FAILED, State.RESTRICTED)
            task = next((item for item in _tasks(db, request.id) if item.task_id == task_id), None)
            if task is None or task.outcome not in _UNCERTAIN | {Outcome.PENDING}:
                raise InvalidTransition('The simulation task cannot accept this result.')
            if outcome not in _RESULTS[task.disposition] | {Outcome.FAILED, Outcome.RESPONSE_UNKNOWN}:
                raise InvalidTransition('The result does not match the planned operation.')
            if outcome is Outcome.VERIFIED_EXTERNAL_TEST and task.provider is Provider.UNKNOWN:
                raise InvalidTransition('The external system must be established before verification.')
            if outcome is Outcome.VERIFIED_TEST_REMOVAL:
                self._require_current_eligibility(request, task, datetime.fromisoformat(when))
            if outcome in (Outcome.VERIFIED_TEST_REMOVAL, Outcome.RESTRICTED):
                if task.material_ref is None:
                    raise InvalidTransition('An established material reference is required.')
                self._mark(db, request, command, Selection(Kind.DELETE, Scope.MATERIAL, task.material_ref),
                           outcome, when, proof_ref)
            db.execute('UPDATE lifecycle_tasks SET outcome=? WHERE request_id=? AND task_id=?',
                       (outcome, request.id, task_id))
            return _aggregate(request.selection.kind, tuple(_tasks(db, request.id)))

        return await self._command(principal, None, request_id, key, 'record_simulation', action,
                                   binding_parts=(task_id, outcome, proof_ref), task_id=task_id,
                                   outcome=outcome, proof_ref=proof_ref)

    async def recover_test_inventory(self, operator, snapshot):
        self._staff(operator, Role.REVIEWER)
        if type(snapshot) is not TestInventory:
            raise InvalidPrivacyInput('Expected a bounded TEST snapshot.')
        return await run_synthetic(self._recover, snapshot)

    async def checkpoint_for_restore(self, operator):
        self._staff(operator, Role.REVIEWER)
        return await run_synthetic(lambda: self._witness.checkpoint(self._checkpoint))

    async def processing_allowed(self, actor, material_ref):
        return await run_synthetic(self.processing_allowed_in_executor, actor, material_ref)

    def processing_allowed_in_executor(self, actor, material_ref):
        """Run an already-serialized check without entering the Privacy queue again."""
        subject = authenticated(actor)
        selection = Selection(Kind.INFORMATION, Scope.MATERIAL, material_ref)
        # The witness evaluates holds and tombstones independently for each ref.
        view = self._recover(TestInventory(self._inventory.select(subject, selection)))
        view.available.select(subject, selection)
        return material_ref not in view.held

    def _recover(self, snapshot, db=None):
        source = self._repository.identity() if db is None else _source_registry(db)
        return self._witness.recover(self._checkpoint, source, snapshot)

    def _require_current_eligibility(self, request, task, now):
        if (request.selection.kind is not Kind.DELETE or self._policy is None
                or self._policy.version != request.policy_version):
            raise InvalidTransition('The simulated deletion requires a new review.')
        # Keep authoritative fixture dependencies even if this plan already
        # simulated removal of one of them. The witness still fences access.
        fresh = build_plan(self._inventory, request.subject, request.selection,
                           self._policy, now, expiry_only=request.expiry_only)
        expected = replace(task, outcome=Outcome.PENDING, task_id=None)
        if expected not in fresh.tasks:
            raise InvalidTransition('Material metadata changed after planning.')

    def _mark(self, db, request, command, selection, outcome, when, proof_ref=None):
        # Write the evidence first. A failed primary commit leaves a conservative hold,
        # which is safer than exposing an object after restoring the primary registry.
        self._checkpoint = self._witness.record(
            self._checkpoint, _source_registry(db), command, request, selection, outcome, when, proof_ref,
        )

    def _staff(self, operator, role):
        if (not isinstance(operator, Operator) or operator not in self._operators or operator.role is not role):
            raise PrivacyAccessDenied('The lifecycle operator is not authorized.')
        return f'staff:{operator.role}:{operator.ref}'

    async def _self_command(self, actor, request_id, key, name, states, target):
        subject = authenticated(actor)
        return await self._command(f'{actor.channel}:{subject.identifier}', subject, request_id, key,
                                   name, _simple_transition(states, target))

    async def _staff_command(self, operator, role, request_id, key, name, states, target):
        return await self._command(self._staff(operator, role), None, request_id, key,
                                   name, _simple_transition(states, target))

    async def _command(self, principal, subject, request_id, key, name, action, *, binding_parts=(),
                       task_id=None, outcome=None, proof_ref=None, priority=False):
        validate_uuid(request_id)
        validate_uuid(key)
        binding = fingerprint(request_id, name, *binding_parts)

        def job():
            with self._repository._transaction(write=True) as db:
                request = _require_request(db, request_id, subject)
                replay = event_replay(db, principal, key, binding)
                if replay:
                    return replay
                when = utc_timestamp(self._clock())
                state = action(db, request, when, fingerprint(principal, key))
                db.execute('UPDATE lifecycle_requests SET state=? WHERE id=?', (state, request_id))
                append_event(db, request_id, principal, key, binding, name, state, when,
                             task_id=task_id, outcome=outcome, proof_ref=proof_ref)
                return Receipt(request_id, state)

        return await run_synthetic(job, priority=priority)


def _require_request(db, request_id, subject=None):
    request = read_request(db, request_id)
    if request is None or (subject is not None and request.subject != subject):
        raise PrivacyAccessDenied('This lifecycle request is unavailable.')
    return request


def _source_registry(db):
    return db.execute('SELECT registry_id FROM registry_identity').fetchone()[0]


def _require_state(request, *states):
    if request.state not in states:
        raise InvalidTransition('The request is not at the required stage.')


def _simple_transition(states, target):
    def action(db, request, when, command):
        _require_state(request, *states)
        return target

    return action


def _encode_task(task):
    row = asdict(task)
    row.pop('outcome')
    row.pop('task_id')
    row['deadline'] = utc_timestamp(task.deadline) if task.deadline else None
    return encode(row)


def _tasks(db, request_id):
    for task_id, metadata, outcome in db.execute(
            'SELECT task_id,metadata,outcome FROM lifecycle_tasks WHERE request_id=? ORDER BY task_id', (request_id,)):
        try:
            row = json.loads(metadata)
            yield Task(row['material_ref'], Store(row['store']), Disposition(row['disposition']), Reason(row['reason']),
                       Category(row['category']) if row['category'] else None, row['order_ref'],
                       OrderState(row['order_state']), row['paid_right'], tuple(row['dependencies']),
                       Provider(row['provider']) if row['provider'] else None,
                       datetime.fromisoformat(row['deadline']) if row['deadline'] else None, Outcome(outcome), task_id)
        except (KeyError, ValueError, TypeError):
            raise RegistryUnavailable('Invalid lifecycle task data.') from None


def _aggregate(kind, tasks):
    outcomes = {task.outcome for task in tasks}
    if kind is Kind.RESTRICT and outcomes == {Outcome.RESTRICTED}:
        return State.RESTRICTED
    verified = {Outcome.VERIFIED_TEST_REMOVAL, Outcome.VERIFIED_EXTERNAL_TEST}
    if kind is Kind.DELETE and outcomes and outcomes <= verified:
        return State.COMPLETED
    if Outcome.RETAINED in outcomes and outcomes <= verified | {Outcome.RETAINED}:
        return State.RETAINED_EXCEPTION
    if outcomes & (verified | {Outcome.RETAINED, Outcome.RESTRICTED}):
        return State.PARTIAL
    if Outcome.EXTERNAL_PENDING in outcomes or Outcome.RESPONSE_UNKNOWN in outcomes:
        return State.EXTERNAL_PENDING
    if Outcome.FAILED in outcomes:
        return State.FAILED
    return State.EXECUTING
