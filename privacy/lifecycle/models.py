"""Closed metadata contracts for the TEST lifecycle."""
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from privacy.errors import InvalidPrivacyInput, PrivacyAccessDenied as AccessDenied
from privacy.models import Actor, Subject, utc_timestamp, validate_uuid


class InvalidTransition(InvalidPrivacyInput):
    pass


class Category(StrEnum):
    IDENTITY = 'identity'
    SESSION = 'session'
    SOURCE_PHOTO = 'source_photo'
    THIRD_PARTY_PHOTO = 'third_party_photo'
    CHILD_PHOTO = 'child_photo'
    USER_TEXT = 'user_text'
    LYRICS = 'lyrics'
    AUDIO = 'audio'
    IMAGE = 'image'
    VIDEO = 'video'
    AVATAR = 'avatar'
    SCRIPT = 'script'
    TRANSCRIPT = 'transcript'
    TEMPORARY = 'temporary'
    DRAFT = 'draft'
    ORDER = 'order'
    PAYMENT = 'payment'
    BALANCE = 'balance'
    ENTITLEMENT = 'entitlement'
    ATTRIBUTION = 'attribution'
    REVIEW = 'review'
    CONSENT = 'consent'
    AUDIT = 'audit'
    LOG = 'log'
    BACKUP = 'backup'
    PORTFOLIO = 'portfolio'


PHOTOS = frozenset({Category.SOURCE_PHOTO, Category.THIRD_PARTY_PHOTO, Category.CHILD_PHOTO})
WORKS = frozenset({Category.AUDIO, Category.IMAGE, Category.VIDEO, Category.AVATAR})
REVIEW_RECORDS = frozenset({Category.PAYMENT, Category.ORDER, Category.BALANCE, Category.ENTITLEMENT,
                            Category.CONSENT, Category.AUDIT})


class Store(StrEnum):
    APPLICATION_DB = 'application_db'
    WEB_DB = 'web_db'
    PRIVACY_REGISTRY = 'privacy_registry'
    PRIVATE_MEDIA = 'private_media'
    LEGACY_PUBLIC = 'legacy_public'
    LOCAL = 'local'
    REPOSITORY = 'repository'
    BACKUP = 'backup'
    EXTERNAL = 'external'


class Provider(StrEnum):
    MAX = 'max'
    OBJECT_STORAGE = 'yandex_object_storage'
    OPENAI = 'openai'
    TTAPI = 'ttapi_suno'
    PIAPI = 'piapi_kling'
    HEYGEN = 'heygen'
    SPEECHKIT = 'yandex_speechkit'
    PRODAMUS = 'prodamus'
    METRIKA = 'yandex_metrika'
    ELEVENLABS = 'elevenlabs'
    SMTP = 'smtp'
    UNKNOWN = 'unknown'


class Anchor(StrEnum):
    PROCESSING_FINISHED = 'processing_finished'
    ORDER_COMPLETED = 'order_completed'
    LAST_DRAFT_ACTIVITY = 'last_draft_activity'
    WORK_COMPLETED = 'work_completed'


class OrderState(StrEnum):
    NONE = 'none'
    UNPAID = 'unpaid'
    PAID_NOT_STARTED = 'paid_not_started'
    RUNNING = 'running'
    EXTERNAL_POST_UNKNOWN = 'external_post_unknown'
    RESULT_SAVED = 'result_saved'
    SETTLEMENT_PENDING = 'settlement_pending'
    DELIVERY_UNCONFIRMED = 'delivery_unconfirmed'
    DISPUTED = 'disputed'
    COMPLETED = 'completed'


class Reason(StrEnum):
    POLICY_REQUIRED = 'policy_required'
    DEADLINE_UNVERIFIED = 'deadline_unverified'
    INVENTORY_UNVERIFIED = 'inventory_unverified'
    OPEN_ORDER = 'open_order'
    EXTERNAL_POST_UNKNOWN = 'external_post_unknown'
    PAID_RIGHT = 'paid_right'
    FINANCIAL_OR_AUDIT_REVIEW = 'financial_or_audit_review'
    ESTABLISHED_HOLD = 'established_hold'
    UNKNOWN_OWNER = 'unknown_owner'
    UNRESOLVED_DEPENDENCY = 'unresolved_dependency'
    LEGACY_OR_PUBLISHED = 'legacy_or_published'
    EXTERNAL_COPY = 'external_copy'
    SUBJECT_RESTRICTION = 'subject_restriction'
    VERIFIED_TEST_SCOPE = 'verified_test_scope'


class HoldBasis(StrEnum):
    APPROVED_LEGAL_EXCEPTION = 'approved_legal_exception'
    DISPUTE_REVIEW = 'dispute_review'


@dataclass(frozen=True)
class Material:
    ref: str = field(repr=False)
    owner: Subject | None
    category: Category
    store: Store
    order_ref: str | None = field(default=None, repr=False)
    order_state: OrderState = OrderState.NONE
    paid_right: bool = False
    hold: HoldBasis | None = None
    dependencies: tuple[str, ...] = field(default=(), repr=False)
    external: tuple[Provider, ...] = ()
    anchors: tuple[tuple[Anchor, datetime], ...] = field(default=(), repr=False)

    def __post_init__(self):
        validate_uuid(self.ref)
        if self.order_ref is not None:
            validate_uuid(self.order_ref)
        if ((self.owner is not None and not isinstance(self.owner, Subject))
                or not isinstance(self.category, Category) or not isinstance(self.store, Store)
                or not isinstance(self.order_state, OrderState) or type(self.paid_right) is not bool
                or (self.hold is not None and not isinstance(self.hold, HoldBasis))
                or (self.order_ref is None) != (self.order_state is OrderState.NONE)):
            raise InvalidPrivacyInput('Invalid material metadata.')
        if not isinstance(self.dependencies, tuple) or len(self.dependencies) > 16:
            raise InvalidPrivacyInput('Invalid material dependencies.')
        for ref in self.dependencies:
            validate_uuid(ref)
        if (self.ref in self.dependencies or len(set(self.dependencies)) != len(self.dependencies)
                or not isinstance(self.external, tuple)
                or any(not isinstance(provider, Provider) for provider in self.external)
                or len(set(self.external)) != len(self.external)
                or not isinstance(self.anchors, tuple) or len(self.anchors) > len(Anchor)):
            raise InvalidPrivacyInput('Invalid material dependencies or anchors.')
        seen = set()
        for pair in self.anchors:
            if (not isinstance(pair, tuple) or len(pair) != 2
                    or not isinstance(pair[0], Anchor) or pair[0] in seen):
                raise InvalidPrivacyInput('Invalid retention anchor.')
            utc_timestamp(pair[1])
            seen.add(pair[0])


class Scope(StrEnum):
    SUBJECT = 'subject'
    MATERIAL = 'material'
    WORKS = 'works'
    SOURCE_PHOTOS = 'source_photos'

    def includes(self, category):
        return {
            Scope.SUBJECT: True,
            Scope.MATERIAL: True,
            Scope.WORKS: category in WORKS,
            Scope.SOURCE_PHOTOS: category in PHOTOS,
        }[self]


class Kind(StrEnum):
    INFORMATION = 'information'
    RESTRICT = 'restrict'
    DELETE = 'delete'


@dataclass(frozen=True)
class Selection:
    kind: Kind
    scope: Scope = Scope.SUBJECT
    material_ref: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if not isinstance(self.kind, Kind) or not isinstance(self.scope, Scope):
            raise InvalidPrivacyInput('Invalid lifecycle selection.')
        if self.scope is Scope.MATERIAL:
            validate_uuid(self.material_ref)
        elif self.material_ref is not None:
            raise InvalidPrivacyInput('Unexpected material reference.')


class State(StrEnum):
    RECEIVED = 'received'
    IDENTITY_VERIFIED = 'identity_verified'
    REVIEWING = 'reviewing'
    RESTRICTED = 'restricted'
    PLANNED = 'planned'
    APPROVED = 'approved'
    EXECUTING = 'executing'
    PARTIAL = 'partially_completed'
    EXTERNAL_PENDING = 'external_pending'
    RETAINED_EXCEPTION = 'retained_exception'
    COMPLETED = 'completed'
    FAILED = 'failed'
    CANCELLED = 'cancelled'


class Role(StrEnum):
    REVIEWER = 'reviewer'
    APPROVER = 'approver'
    EXECUTOR = 'executor'


@dataclass(frozen=True)
class Operator:
    """A TEST staff assertion from the trusted adapter, separate from Actor."""
    ref: str = field(repr=False)
    role: Role

    def __post_init__(self):
        validate_uuid(self.ref)
        if not isinstance(self.role, Role):
            raise AccessDenied('Unknown lifecycle operator role.')


class Disposition(StrEnum):
    ELIGIBLE = 'can_delete'
    RESTRICT = 'restrict_processing'
    RETAIN = 'retain_exception'
    REVIEW = 'manual_review'
    EXTERNAL = 'external_pending'
    UNKNOWN_OWNER = 'owner_unestablished'


class Outcome(StrEnum):
    PENDING = 'pending'
    VERIFIED_TEST_REMOVAL = 'verified_test_removal'
    VERIFIED_EXTERNAL_TEST = 'verified_external_test'
    RESTRICTED = 'restricted'
    RETAINED = 'retained_exception'
    EXTERNAL_PENDING = 'external_pending'
    RESPONSE_UNKNOWN = 'response_unknown'
    FAILED = 'failed'


@dataclass(frozen=True)
class Receipt:
    request_id: str = field(repr=False)
    state: State
    replayed: bool = False


def authenticated(actor):
    if not isinstance(actor, Actor):
        raise AccessDenied('An authenticated subject is required.')
    return actor.subject
