"""Scoped technical checks and an explicitly supplied approval policy."""

from dataclasses import dataclass

from .errors import InvalidPrivacyInput, PrivacyError
from .models import Actor, Permission, Product, Scope, ScopeKind, validate_uuid
from .repository import DispatchRepository, PostcardPilotRepository, WorkingPrivacyRepository
from .requirements import Input, Stage, required_permissions
from .service import PrivacyService


@dataclass(frozen=True)
class ApprovedPolicy:
    product: Product
    rules: tuple[tuple[Stage, frozenset[Permission]], ...]
    synthetic: bool

    def __post_init__(self):
        if (not isinstance(self.product, Product) or type(self.synthetic) is not bool
                or len({stage for stage, _ in self.rules}) != len(self.rules)
                or any(not isinstance(stage, Stage) or not isinstance(values, frozenset)
                       or not values or any(not isinstance(item, Permission) for item in values)
                       for stage, values in self.rules)):
            raise InvalidPrivacyInput('Invalid approved product policy.')


@dataclass(frozen=True)
class ProductContext:
    actor: Actor
    product: Product
    operation_id: str
    scope: Scope
    inputs: frozenset[Input]
    stage: Stage
    owner_verified: bool
    material_bound: bool


class ProductGate:
    def __init__(self, repository: DispatchRepository, approval: ApprovedPolicy):
        if not (isinstance(repository, PostcardPilotRepository) if approval.synthetic
                else isinstance(repository, WorkingPrivacyRepository)):
            raise InvalidPrivacyInput('Product approval belongs to a different registry authority.')
        self.repository = repository
        self.approval = approval
        self._service = PrivacyService(repository)

    def allows(self, context: ProductContext) -> bool:
        try:
            with self.repository._transaction() as db:
                return self.allows_in_transaction(db, context)
        except PrivacyError:
            return False

    def allows_in_transaction(self, db, context: ProductContext) -> bool:
        try:
            validate_uuid(context.operation_id)
            if (context.product is not self.approval.product or not isinstance(context.actor, Actor)
                    or context.owner_verified is not True or context.scope.product is not context.product
                    or context.scope.kind not in (ScopeKind.ORDER, ScopeKind.MATERIAL)
                    or (context.stage is not Stage.BEFORE_NEW_RETRY and context.operation_id != context.scope.order_id)):
                return False
            if context.stage in (Stage.BEFORE_PROVIDER, Stage.BEFORE_TEXT_PROVIDER,
                                 Stage.BEFORE_PAID_OPERATION, Stage.BEFORE_NEW_RETRY):
                if context.material_bound is not True or context.scope.kind is not ScopeKind.MATERIAL:
                    return False
            matrix = required_permissions(context.product, context.inputs, context.stage)
            approved = dict(self.approval.rules).get(context.stage)
            if matrix.private_media_blocked or not approved or not approved <= matrix.proposed:
                return False
            return all(self._service.allows_in_transaction(db, context.actor, permission, context.scope)
                       for permission in approved)
        except PrivacyError:
            return False
