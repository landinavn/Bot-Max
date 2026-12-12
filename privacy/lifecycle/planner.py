"""Pure dry-run. Only trusted metadata and closed codes enter the plan."""
from dataclasses import dataclass, field
from datetime import datetime

from privacy.models import utc_timestamp

from .models import (
    Category, Disposition, Kind, Material, OrderState, Outcome, Provider, Reason,
    REVIEW_RECORDS, Store, Subject,
)
from .policies import ExpiryAction, OPEN_ORDERS, Policy


@dataclass(frozen=True)
class Task:
    material_ref: str | None = field(repr=False)
    store: Store
    disposition: Disposition
    reason: Reason
    category: Category | None = None
    order_ref: str | None = field(default=None, repr=False)
    order_state: OrderState = OrderState.NONE
    paid_right: bool = False
    dependencies: tuple[str, ...] = field(default=(), repr=False)
    provider: Provider | None = None
    deadline: datetime | None = None
    outcome: Outcome = Outcome.PENDING
    task_id: int | None = None


@dataclass(frozen=True)
class Plan:
    subject: Subject
    policy_version: str | None
    tasks: tuple[Task, ...]


def _disposition(row, policy, now, unresolved, *, expiry_only):
    if row.owner is None:
        return Disposition.UNKNOWN_OWNER, Reason.UNKNOWN_OWNER, None
    if row.hold is not None:
        return Disposition.RETAIN, Reason.ESTABLISHED_HOLD, None
    if row.order_state in OPEN_ORDERS:
        reason = (Reason.EXTERNAL_POST_UNKNOWN if row.order_state is OrderState.EXTERNAL_POST_UNKNOWN
                  else Reason.OPEN_ORDER)
        return Disposition.RESTRICT, reason, None
    if row.paid_right:
        return Disposition.RESTRICT, Reason.PAID_RIGHT, None
    if row.category in REVIEW_RECORDS:
        return Disposition.REVIEW, Reason.FINANCIAL_OR_AUDIT_REVIEW, None
    if unresolved:
        return Disposition.REVIEW, Reason.UNRESOLVED_DEPENDENCY, None
    if row.store is Store.EXTERNAL:
        return Disposition.EXTERNAL, Reason.EXTERNAL_COPY, None
    if row.store in (Store.LEGACY_PUBLIC, Store.BACKUP, Store.REPOSITORY):
        return Disposition.REVIEW, Reason.LEGACY_OR_PUBLISHED, None
    rule = policy.rule_for(row.category) if policy else None
    start = dict(row.anchors).get(rule.anchor) if rule else None
    deadline = rule.deadline(start) if start is not None else None
    if not (policy and policy.allows_planning and rule and rule.action is ExpiryAction.PLAN_ONLY):
        return Disposition.REVIEW, Reason.POLICY_REQUIRED, deadline
    if expiry_only and (deadline is None or deadline > now):
        return Disposition.REVIEW, Reason.DEADLINE_UNVERIFIED, deadline
    return Disposition.ELIGIBLE, Reason.VERIFIED_TEST_SCOPE, deadline


def _task(row: Material, disposition, reason, dependencies, deadline, *, provider=None):
    return Task(row.ref, Store.EXTERNAL if provider is not None else row.store, disposition, reason,
                row.category, row.order_ref, row.order_state, row.paid_right, dependencies,
                provider, deadline)


def build_plan(inventory, subject: Subject, selection, policy: Policy | None, now, *, expiry_only=False):
    utc_timestamp(now)
    rows = inventory.select(subject, selection)
    edges = {row.ref: inventory.references(subject, row) for row in rows}
    decisions = {row.ref: _disposition(row, policy, now, edges[row.ref][1], expiry_only=expiry_only)
                 for row in rows}
    if selection.kind is Kind.DELETE:
        # Shared/dependent material must be included, known and independently eligible.
        # Propagate a hold through the component instead of allowing a partial cascade.
        eligible = {ref for ref, (decision, _, _) in decisions.items() if decision is Disposition.ELIGIBLE}
        blocked = {ref for ref in eligible if set(edges[ref][0]) - eligible}
        while blocked:
            for ref in blocked:
                decisions[ref] = Disposition.REVIEW, Reason.UNRESOLVED_DEPENDENCY, decisions[ref][2]
            eligible.difference_update(blocked)
            blocked = {ref for ref in eligible if set(edges[ref][0]) - eligible}
    tasks = []
    for row in rows:
        refs, unresolved = edges[row.ref]
        if selection.kind is Kind.RESTRICT:
            tasks.append(_task(row, Disposition.RESTRICT, Reason.SUBJECT_RESTRICTION, refs, None))
            continue
        disposition, reason, deadline = decisions[row.ref]
        providers = row.external or ((Provider.UNKNOWN,) if row.store is Store.EXTERNAL else ())
        if row.store is not Store.EXTERNAL or disposition is not Disposition.EXTERNAL:
            tasks.append(_task(row, disposition, reason, refs, deadline))
        if unresolved:
            tasks.append(Task(None, row.store, Disposition.UNKNOWN_OWNER, Reason.UNKNOWN_OWNER))
        for provider in providers:
            tasks.append(_task(row, Disposition.EXTERNAL, Reason.EXTERNAL_COPY, (), None, provider=provider))
    if not tasks and selection.kind is Kind.DELETE:
        tasks.append(Task(None, Store.APPLICATION_DB, Disposition.REVIEW, Reason.INVENTORY_UNVERIFIED))
    return Plan(subject, policy.version if policy else None, tuple(tasks))
