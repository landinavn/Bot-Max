from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import socket
import sqlite3
from uuid import uuid4

import pytest

from accounts import AccountRepository
from accounts.migrations import migrate
from privacy import DocumentRegistry, PrivacyService
from privacy.documents import DocumentStatus
from privacy.errors import IdempotencyConflict, InvalidPrivacyInput, PrivacyAccessDenied, RegistryUnavailable
from privacy.models import Actor, Permission, Scope as ConsentScope
from privacy.repository import PrivacyRepository
from privacy.lifecycle.inventory import TestInventory
from privacy.lifecycle.models import (
    Anchor, Category, Disposition, HoldBasis, InvalidTransition, Kind, Material,
    Operator, OrderState, Outcome, Provider, Reason, Role, Scope, Selection, State, Store,
)
from privacy.lifecycle.policies import PROPOSED, PolicyStatus
from privacy.lifecycle.repository import SyntheticLifecycleRepository, SyntheticWitnessRepository
from privacy.lifecycle.service import LifecycleService


NOW = datetime(2026, 11, 29, 10, tzinfo=timezone.utc)
MAX = Actor.from_max(120)
WEB = Actor.from_web(str(uuid4()))
OTHER = Actor.from_max(121)
ACTIVE = replace(PROPOSED, version='TEST-active-1', status=PolicyStatus.ACTIVE, environment='TEST')


def key():
    return str(uuid4())


def sample(category=Category.IMAGE, *, owner=MAX.subject, store=Store.PRIVATE_MEDIA, **kwargs):
    return Material(key(), owner, category, store, **kwargs)


def for_material(row, kind=Kind.DELETE):
    return Selection(kind, Scope.MATERIAL, row.ref)


@pytest.fixture
def fixture(tmp_path):
    primary, independent = tmp_path / 'primary', tmp_path / 'independent'
    primary.mkdir(mode=0o700)
    independent.mkdir(mode=0o700)
    registry = SyntheticLifecycleRepository.initialize(primary / 'lifecycle-test.sqlite')
    witness = SyntheticWitnessRepository.initialize(independent / 'witness-test.sqlite')
    staff = tuple(Operator(key(), role) for role in Role)

    def factory(*materials, policy=ACTIVE, checkpoint=None, repository=registry):
        return LifecycleService(repository, witness, checkpoint or witness.checkpoint(),
                                TestInventory(materials), operators=staff, policy=policy, clock=lambda: NOW)

    return factory, registry, witness, staff


async def until_plan(service, reviewer, selection, *, expiry_only=False):
    receipt = await service.submit(MAX, selection, key())
    await service.verify(MAX, receipt.request_id, key())
    await service.review(reviewer, receipt.request_id, key())
    await service.plan(reviewer, receipt.request_id, key(), expiry_only=expiry_only)
    return receipt.request_id


async def until_execution(service, staff, selection):
    reviewer, approver, executor = staff
    request_id = await until_plan(service, reviewer, selection)
    await service.approve(approver, request_id, key())
    await service.start_simulation(executor, request_id, key())
    return request_id


async def test_max_web_and_unknown_material_are_isolated_even_with_a_linked_fixture(fixture, tmp_path):
    make, _, _, _ = fixture
    accounts_path = tmp_path / 'TEST-accounts.sqlite'
    with closing(sqlite3.connect(accounts_path)) as db:
        db.execute('CREATE TABLE users(user_id INTEGER PRIMARY KEY, balance INTEGER, free_trial_used INTEGER)')
        db.execute('INSERT INTO users VALUES (?, 7, 1)', (int(MAX.subject.identifier),))
        db.commit()
    await migrate(accounts_path)
    accounts = AccountRepository(accounts_path)
    linked = await accounts.get_or_create_max_account(int(MAX.subject.identifier))
    assert (await accounts.get_account_by_identity('max', MAX.subject.identifier)).id == linked.id
    web_actor = Actor.from_web(linked.id)
    local = sample()
    web = sample(owner=web_actor.subject)
    unknown = sample(owner=None)
    service = make(local, web, unknown)
    for actor, inaccessible in ((MAX, web), (web_actor, local), (MAX, unknown), (OTHER, local)):
        with pytest.raises(PrivacyAccessDenied, match='not available'):
            await service.submit(actor, for_material(inaccessible), key())
        with pytest.raises(PrivacyAccessDenied):
            await service.dry_run(actor, for_material(inaccessible))
    assert await service.information(MAX) == (local,)
    assert await service.information(web_actor) == (web,)
    receipt = await service.submit(web_actor, Selection(Kind.DELETE), key())
    with pytest.raises(PrivacyAccessDenied):
        await service.status(MAX, receipt.request_id)
    with pytest.raises(PrivacyAccessDenied):
        await service.verify(MAX, receipt.request_id, key())
    with pytest.raises(TypeError):
        await service.submit(MAX, Selection(Kind.DELETE), key(), target=web_actor.subject)
    with closing(sqlite3.connect(accounts_path)) as db:
        assert db.execute('SELECT balance FROM users').fetchone() == (7,)


async def test_submission_and_transition_replay_are_bound_to_actor_scope_and_action(fixture):
    make, _, _, staff = fixture
    service = make(sample())
    command = key()
    received = await service.submit(MAX, Selection(Kind.DELETE), command)
    assert received.state is State.RECEIVED
    request = received.request_id
    await service.verify(MAX, request, key())
    replay = await service.submit(MAX, Selection(Kind.DELETE), command)
    assert replay.request_id == request and replay.replayed and replay.state is State.RECEIVED
    with pytest.raises(IdempotencyConflict):
        await service.submit(MAX, Selection(Kind.DELETE, Scope.WORKS), command)
    with pytest.raises(PrivacyAccessDenied):
        await service.review(MAX, request, key())
    with pytest.raises(PrivacyAccessDenied):
        await service.review(Operator(key(), Role.REVIEWER), request, key())
    old_key = key()
    await service.review(staff[0], request, old_key)
    assert (await service.review(staff[0], request, old_key)).replayed
    with pytest.raises(IdempotencyConflict):
        await service.plan(staff[0], request, old_key)
    assert [row[2] for row in await service.history(MAX, request)] == [
        State.RECEIVED, State.IDENTITY_VERIFIED, State.REVIEWING,
    ]
    assert len(await service.history(MAX, request, after=(await service.history(MAX, request))[0][0], limit=1)) == 1


async def test_restriction_applies_only_to_selected_scope_and_cancellation_does_not_lift_it(fixture):
    make, _, witness, _ = fixture
    photo = sample(Category.CHILD_PHOTO)
    result = sample()
    web_photo = sample(Category.SOURCE_PHOTO, owner=WEB.subject)
    service = make(photo, result, web_photo)
    request_id = (await service.submit(MAX, Selection(Kind.RESTRICT, Scope.SOURCE_PHOTOS), key())).request_id
    with pytest.raises(InvalidTransition):
        await service.restrict(MAX, request_id, key())
    await service.verify(MAX, request_id, key())
    restriction = key()
    assert (await service.restrict(MAX, request_id, restriction)).state is State.RESTRICTED
    assert (await service.restrict(MAX, request_id, restriction)).replayed
    assert witness.checkpoint().sequence == 1
    assert not await service.processing_allowed(MAX, photo.ref)
    assert await service.processing_allowed(MAX, result.ref)
    assert await service.processing_allowed(WEB, web_photo.ref)
    await service.cancel(MAX, request_id, key())
    assert not await service.processing_allowed(MAX, photo.ref)


@pytest.mark.parametrize('policy', [None, PROPOSED, replace(ACTIVE, status=PolicyStatus.APPROVED),
                                    replace(ACTIVE, status=PolicyStatus.RETIRED)])
async def test_inactive_policy_returns_review_even_when_expired_and_cannot_be_approved(fixture, policy):
    make, _, _, staff = fixture
    row = sample(anchors=((Anchor.WORK_COMPLETED, NOW - timedelta(days=500)),))
    service = make(row, policy=policy)
    plan = await service.dry_run(MAX, for_material(row), expiry_only=True)
    assert plan.tasks[0].reason is Reason.POLICY_REQUIRED
    request_id = await until_plan(service, staff[0], for_material(row), expiry_only=True)
    with pytest.raises(InvalidTransition, match='active TEST'):
        await service.approve(staff[1], request_id, key())


def test_proposed_clocks_and_calendar_retention():
    period = PROPOSED.rule_for(Category.IMAGE)
    assert period.deadline(datetime(2024, 2, 29, 23, tzinfo=timezone.utc)) == datetime(2025, 2, 28, 23, tzinfo=timezone.utc)
    for category, days in ((Category.TEMPORARY, 1), (Category.SOURCE_PHOTO, 30),
                           (Category.CHILD_PHOTO, 30), (Category.DRAFT, 7)):
        assert PROPOSED.rule_for(category).deadline(NOW) == NOW + timedelta(days=days)
    with pytest.raises(InvalidPrivacyInput):
        replace(ACTIVE, environment='DRAFT')
    with pytest.raises(InvalidPrivacyInput):
        period.deadline(datetime(2025, 1, 1))


@pytest.mark.parametrize('order_state', list(OrderState)[1:-1])
async def test_expired_open_orders_and_uncertain_posts_remain_held(fixture, order_state):
    make, _, _, _ = fixture
    row = sample(order_ref=key(), order_state=order_state,
                 anchors=((Anchor.WORK_COMPLETED, NOW - timedelta(days=500)),))
    plan = await make(row).dry_run(MAX, for_material(row), expiry_only=True)
    task = plan.tasks[0]
    assert task.disposition is Disposition.RESTRICT
    assert task.reason is (Reason.EXTERNAL_POST_UNKNOWN if order_state is OrderState.EXTERNAL_POST_UNKNOWN
                           else Reason.OPEN_ORDER)
    assert task.order_state == order_state and task.order_ref == row.order_ref


async def test_expiry_needs_known_clock_and_does_not_remove_paid_rights_or_financial_evidence(fixture):
    make, _, _, _ = fixture
    expired = sample(Category.DRAFT, anchors=((Anchor.LAST_DRAFT_ACTIVITY, NOW - timedelta(days=7)),))
    fresh = sample(Category.DRAFT, anchors=((Anchor.LAST_DRAFT_ACTIVITY, NOW - timedelta(days=6)),))
    photo = sample(Category.SOURCE_PHOTO)
    paid = sample(paid_right=True)
    finance = sample(Category.PAYMENT, store=Store.APPLICATION_DB, hold=HoldBasis.APPROVED_LEGAL_EXCEPTION)
    balance = sample(Category.BALANCE, store=Store.APPLICATION_DB)
    tasks = {task.material_ref: task for task in (
        await make(expired, fresh, photo, paid, finance, balance).dry_run(
            MAX, Selection(Kind.DELETE), expiry_only=True)).tasks}
    assert tasks[expired.ref].disposition is Disposition.ELIGIBLE
    assert tasks[expired.ref].deadline == NOW
    assert tasks[fresh.ref].reason is tasks[photo.ref].reason is Reason.DEADLINE_UNVERIFIED
    assert tasks[paid.ref].reason is Reason.PAID_RIGHT
    assert tasks[finance.ref].disposition is Disposition.RETAIN
    assert tasks[balance.ref].reason is Reason.FINANCIAL_OR_AUDIT_REVIEW


async def test_dry_run_is_read_only_off_network_and_blinds_foreign_dependency(fixture, tmp_path, monkeypatch):
    make, registry, witness, _ = fixture
    foreign = sample(owner=WEB.subject)
    shared = sample(dependencies=(foreign.ref,), external=(Provider.UNKNOWN,))
    local_file = tmp_path / 'TEST-original'
    local_file.write_bytes(b'TEST data')
    def deny(*args, **kwargs):
        pytest.fail('Lifecycle must not open a network connection.')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    service = make(foreign, shared)
    before = registry.path.read_bytes(), witness.path.read_bytes()
    plan = await service.dry_run(MAX, for_material(shared))
    assert {task.disposition for task in plan.tasks} == {
        Disposition.REVIEW, Disposition.UNKNOWN_OWNER, Disposition.EXTERNAL,
    }
    assert plan.tasks[-1].provider is Provider.UNKNOWN
    assert all(task.material_ref != foreign.ref and foreign.ref not in task.dependencies for task in plan.tasks)
    assert (registry.path.read_bytes(), witness.path.read_bytes()) == before
    assert local_file.read_bytes() == b'TEST data'


async def test_known_dependencies_require_complete_scope_and_individual_eligibility(fixture):
    make, _, _, _ = fixture
    original = sample(Category.SOURCE_PHOTO)
    result = sample(dependencies=(original.ref,))
    service = make(original, result)
    assert (await service.dry_run(MAX, for_material(original))).tasks[0].reason is Reason.UNRESOLVED_DEPENDENCY
    assert {task.disposition for task in (await service.dry_run(MAX, Selection(Kind.DELETE))).tasks} == {
        Disposition.ELIGIBLE,
    }
    protected = make(original, replace(result, paid_right=True))
    assert all(task.disposition is not Disposition.ELIGIBLE
               for task in (await protected.dry_run(MAX, Selection(Kind.DELETE))).tasks)


async def test_partial_execution_external_unavailable_and_lost_response(fixture):
    make, _, witness, staff = fixture
    original = sample(external=(Provider.OPENAI,))
    service = make(original)
    request_id = await until_execution(service, staff, for_material(original))
    executor = staff[2]
    own, external = (await service.read_plan(MAX, request_id)).tasks

    await service.record_simulation(executor, request_id, key(), own.task_id, Outcome.RESPONSE_UNKNOWN)
    assert (await service.status(MAX, request_id)).state is State.EXTERNAL_PENDING
    assert witness.checkpoint().sequence == 0
    assert await service.information(MAX) == (original,)
    command, proof = key(), key()
    receipt = await service.record_simulation(executor, request_id, command, own.task_id,
                                              Outcome.VERIFIED_TEST_REMOVAL, proof_ref=proof)
    assert receipt.state is State.PARTIAL and witness.checkpoint().sequence == 1
    retry = await service.record_simulation(executor, request_id, command, own.task_id,
                                            Outcome.VERIFIED_TEST_REMOVAL, proof_ref=proof)
    assert retry.replayed and witness.checkpoint().sequence == 1
    with pytest.raises(IdempotencyConflict):
        await service.record_simulation(executor, request_id, command, own.task_id,
                                        Outcome.VERIFIED_TEST_REMOVAL, proof_ref=key())
    assert (await service.record_simulation(executor, request_id, key(), external.task_id,
                                            Outcome.EXTERNAL_PENDING)).state is State.PARTIAL
    assert await service.information(MAX) == ()
    with pytest.raises(InvalidPrivacyInput):
        await service.record_simulation(executor, request_id, key(), external.task_id,
                                        Outcome.VERIFIED_EXTERNAL_TEST)
    with pytest.raises(InvalidTransition):
        await service.record_simulation(executor, request_id, key(), external.task_id,
                                        Outcome.VERIFIED_TEST_REMOVAL, proof_ref=key())
    assert (await service.record_simulation(executor, request_id, key(), external.task_id,
                                            Outcome.VERIFIED_EXTERNAL_TEST, proof_ref=key())).state is State.COMPLETED


async def test_hold_retained_and_empty_inventory_cannot_pretend_deletion(fixture):
    make, _, witness, staff = fixture
    held = sample(Category.PAYMENT, hold=HoldBasis.APPROVED_LEGAL_EXCEPTION)
    service = make(held)
    request_id = await until_execution(service, staff, for_material(held))
    task = (await service.read_plan(MAX, request_id)).tasks[0]
    with pytest.raises(InvalidTransition):
        await service.record_simulation(staff[2], request_id, key(), task.task_id,
                                        Outcome.VERIFIED_TEST_REMOVAL, proof_ref=key())
    receipt = await service.record_simulation(staff[2], request_id, key(), task.task_id,
                                               Outcome.RETAINED, proof_ref=key())
    assert receipt.state is State.RETAINED_EXCEPTION
    assert witness.checkpoint().sequence == 0
    assert (await make().dry_run(MAX, Selection(Kind.DELETE))).tasks[0].reason is Reason.INVENTORY_UNVERIFIED


async def test_unknown_provider_cannot_be_recorded_as_verified(fixture):
    make, _, _, staff = fixture
    row = sample(store=Store.EXTERNAL)
    service = make(row)
    request_id = await until_execution(service, staff, for_material(row))
    task = (await service.read_plan(MAX, request_id)).tasks[0]
    assert task.provider is Provider.UNKNOWN
    with pytest.raises(InvalidTransition, match='must be established'):
        await service.record_simulation(staff[2], request_id, key(), task.task_id,
                                        Outcome.VERIFIED_EXTERNAL_TEST, proof_ref=key())


async def test_changed_order_requires_new_review_before_recording_simulated_removal(fixture):
    make, _, witness, staff = fixture
    row = sample()
    request_id = await until_execution(make(row), staff, for_material(row))
    service = make(replace(row, order_ref=key(), order_state=OrderState.DISPUTED))
    with pytest.raises(InvalidTransition, match='metadata changed'):
        await service.record_simulation(staff[2], request_id, key(), 1,
                                        Outcome.VERIFIED_TEST_REMOVAL, proof_ref=key())
    assert witness.checkpoint().sequence == 0


def backup(source, target):
    with closing(sqlite3.connect(source)) as origin, closing(sqlite3.connect(target)) as destination:
        origin.backup(destination)


async def test_old_backup_cannot_restore_deleted_work_or_reenable_held_photos(fixture, tmp_path):
    make, registry, witness, staff = fixture
    removed = sample()
    blocked = sample(Category.SOURCE_PHOTO)
    web = sample(owner=WEB.subject)
    service = make(removed, blocked, web)
    old = tmp_path / 'TEST-old-backup.sqlite'
    backup(registry.path, old)
    stale_witness = tmp_path / 'TEST-old-independent.sqlite'
    backup(witness.path, stale_witness)
    hold = await service.submit(MAX, Selection(Kind.RESTRICT, Scope.SOURCE_PHOTOS), key())
    await service.verify(MAX, hold.request_id, key())
    await service.restrict(MAX, hold.request_id, key())
    request_id = await until_execution(service, staff, for_material(removed))
    await service.record_simulation(staff[2], request_id, key(), 1, Outcome.VERIFIED_TEST_REMOVAL, proof_ref=key())
    latest = await service.checkpoint_for_restore(staff[0])
    backup(old, registry.path)
    recovered = make(removed, blocked, web, checkpoint=latest)
    view = await recovered.recover_test_inventory(staff[0], TestInventory((removed, blocked, web)))
    assert view.available.materials == (blocked, web)
    assert view.held == {blocked.ref} and view.suppressed == {removed.ref}
    assert not await recovered.processing_allowed(MAX, blocked.ref)
    assert await recovered.processing_allowed(WEB, web.ref)
    with pytest.raises(PrivacyAccessDenied):
        await recovered.status(MAX, request_id)
    backup(stale_witness, witness.path)
    with pytest.raises(RegistryUnavailable, match='stale'):
        await recovered.information(MAX)


async def test_failed_event_rolls_back_primary_and_failed_witness_never_marks_completed(fixture, monkeypatch):
    make, registry, witness, staff = fixture
    row = sample()
    service = make(row)
    from privacy.lifecycle import service as module

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError('TEST write rejected')

    command = key()
    with monkeypatch.context() as patch:
        patch.setattr(module, 'append_event', fail)
        with pytest.raises(RegistryUnavailable):
            await service.submit(MAX, for_material(row), command)
    with registry._transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM lifecycle_requests').fetchone() == (0,)
    assert not (await service.submit(MAX, for_material(row), command)).replayed
    request_id = await until_execution(service, staff, for_material(row))
    with monkeypatch.context() as patch:
        patch.setattr(witness, 'record', fail)
        with pytest.raises(RegistryUnavailable):
            await service.record_simulation(staff[2], request_id, key(), 1,
                                            Outcome.VERIFIED_TEST_REMOVAL, proof_ref=key())
    assert (await service.status(MAX, request_id)).state is State.EXECUTING
    assert await service.information(MAX) == (row,)

    proof, operation = key(), key()
    with monkeypatch.context() as patch:
        patch.setattr(module, 'append_event', fail)
        with pytest.raises(RegistryUnavailable):
            await service.record_simulation(staff[2], request_id, operation, 1,
                                            Outcome.VERIFIED_TEST_REMOVAL, proof_ref=proof)
    assert (await service.status(MAX, request_id)).state is State.EXECUTING
    assert await service.information(MAX) == ()
    assert witness.checkpoint().sequence == 1
    assert (await service.record_simulation(staff[2], request_id, operation, 1,
                                            Outcome.VERIFIED_TEST_REMOVAL, proof_ref=proof)).state is State.COMPLETED
    assert witness.checkpoint().sequence == 1


async def test_withdrawal_uses_consent_core_and_does_not_create_deletion_request(fixture, tmp_path):
    make, registry, _, _ = fixture
    kind, scope = Permission.PERSONAL_DATA, ConsentScope()
    docs = DocumentRegistry(registry)
    doc = docs.register_draft(kind, 'TEST-1', 'ru', 'Synthetic text only')
    docs.approve(doc.reference.document_id)
    active = docs.activate(doc.reference.document_id)
    assert active.status is DocumentStatus.ACTIVE
    consent = PrivacyService(registry)
    consent.confirm(MAX, kind, scope, active.reference, key())
    obsolete_consent = tmp_path / 'TEST-before-withdrawal.sqlite'
    backup(registry.path, obsolete_consent)
    result = await make().withdraw(MAX, kind, scope, active.reference, key())
    assert result.event.action == 'revoke'
    assert not consent.has_permission(MAX, kind, scope)
    with registry._transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM lifecycle_requests').fetchone() == (0,)
    backup(obsolete_consent, registry.path)
    with pytest.raises(RegistryUnavailable, match='reconciliation'):
        consent.has_permission(MAX, kind, scope)


def test_lifecycle_cannot_open_existing_privacy_registry(fixture, tmp_path):
    _, _, witness, _ = fixture
    directory = tmp_path / 'regular'
    directory.mkdir(mode=0o700)
    existing = PrivacyRepository.initialize(directory / 'consent-test.sqlite')
    with pytest.raises(RegistryUnavailable):
        SyntheticLifecycleRepository(existing.path)
    with pytest.raises(InvalidPrivacyInput):
        LifecycleService(existing, witness, witness.checkpoint(), TestInventory(()))
