"""Values crossing trusted server-side boundaries in the consent core."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
import re
from uuid import UUID

from .errors import InvalidPrivacyInput


class Namespace(StrEnum):
    MAX = 'max'
    ACCOUNT = 'account'


class Channel(StrEnum):
    MAX = 'max'
    WEB = 'web'


class Permission(StrEnum):
    PERSONAL_DATA = 'personal_data_processing'
    TERMS = 'terms_acceptance'
    PHOTO = 'photo_processing'
    THIRD_PARTY_PHOTO = 'third_party_photo_authorization'
    CHILD_REPRESENTATIVE = 'child_data_representative_confirmation'
    MARKETING = 'marketing_messages'
    ANALYTICS = 'analytics'
    PORTFOLIO = 'portfolio_publication'


class Product(StrEnum):
    POSTCARDS = 'postcards'
    VISION_BOARD = 'vision_board'
    PHOTOSESSION = 'photosession'
    SONG = 'song'
    MUSICAL_CARD = 'musical_card'
    ANIMATION = 'animation'
    CARTOON = 'cartoon'
    DED_MOROZ = 'ded_moroz'
    MULTSTUDIO = 'multstudio'
    CUSTOM_ORDER = 'custom_order'


class ScopeKind(StrEnum):
    GLOBAL = 'global'
    PRODUCT = 'product'
    ORDER = 'order'
    MATERIAL = 'material'


class Purpose(StrEnum):
    GENERAL = 'general'
    BROWSER_ANALYTICS = 'browser_analytics'
    OFFLINE_CONVERSIONS = 'offline_conversions'


class Action(StrEnum):
    GRANT = 'grant'
    ACCEPT = 'accept'
    ATTEST = 'attest'
    DECLINE = 'decline'
    REVOKE = 'revoke'


class Evidence(StrEnum):
    MAX_EXPLICIT_ACTION = 'max_explicit_action'
    WEB_EXPLICIT_ACTION = 'web_explicit_action'


def validate_uuid(value: str) -> None:
    try:
        if isinstance(value, str) and str(UUID(value)) == value:
            return
    except ValueError:
        pass
    raise InvalidPrivacyInput('Expected a canonical internal UUID.')


def validate_language(language: str) -> None:
    if not isinstance(language, str) or not re.fullmatch(r'[a-z]{2,3}(?:-[A-Z]{2})?', language):
        raise InvalidPrivacyInput('Invalid document language.')


def utc_timestamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise InvalidPrivacyInput('Expected a timezone-aware timestamp.')
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds')


@dataclass(frozen=True)
class Subject:
    namespace: Namespace
    identifier: str = field(repr=False)

    def __post_init__(self):
        if self.namespace is Namespace.ACCOUNT:
            validate_uuid(self.identifier)
        elif (self.namespace is not Namespace.MAX or not isinstance(self.identifier, str)
              or not re.fullmatch(r'[1-9][0-9]{0,18}', self.identifier)
              or int(self.identifier) >= 2**63):
            raise InvalidPrivacyInput('Invalid MAX subject.')

    @classmethod
    def max(cls, user_id: int) -> 'Subject':
        if type(user_id) is not int:
            raise InvalidPrivacyInput('Invalid MAX subject.')
        return cls(Namespace.MAX, str(user_id))

    @classmethod
    def web(cls, account_id: str) -> 'Subject':
        return cls(Namespace.ACCOUNT, account_id)


@dataclass(frozen=True)
class Actor:
    """An assertion from an authenticated adapter. Construct only after authentication."""

    subject: Subject
    channel: Channel

    def __post_init__(self):
        if not isinstance(self.subject, Subject):
            raise InvalidPrivacyInput('Invalid consent actor.')
        expected = Channel.MAX if self.subject.namespace is Namespace.MAX else Channel.WEB
        if self.channel is not expected:
            raise InvalidPrivacyInput('Channel does not match the authenticated subject.')

    @classmethod
    def from_max(cls, user_id: int) -> 'Actor':
        return cls(Subject.max(user_id), Channel.MAX)

    @classmethod
    def from_web(cls, account_id: str) -> 'Actor':
        return cls(Subject.web(account_id), Channel.WEB)


@dataclass(frozen=True)
class Scope:
    kind: ScopeKind = ScopeKind.GLOBAL
    product: Product | None = None
    order_id: str | None = field(default=None, repr=False)
    material_id: str | None = field(default=None, repr=False)
    purpose: Purpose = Purpose.GENERAL

    def __post_init__(self):
        if not isinstance(self.kind, ScopeKind) or not isinstance(self.purpose, Purpose):
            raise InvalidPrivacyInput('Invalid consent scope.')
        if (self.kind is not ScopeKind.GLOBAL) != isinstance(self.product, Product):
            raise InvalidPrivacyInput('Invalid scope product.')
        if self.kind is ScopeKind.GLOBAL and self.product is not None:
            raise InvalidPrivacyInput('Invalid scope product.')
        for required, value in (
            (self.kind in (ScopeKind.ORDER, ScopeKind.MATERIAL), self.order_id),
            (self.kind is ScopeKind.MATERIAL, self.material_id),
        ):
            if required:
                validate_uuid(value)
            elif value is not None:
                raise InvalidPrivacyInput('Unexpected resource in consent scope.')
        if self.purpose is not Purpose.GENERAL and self.kind is not ScopeKind.GLOBAL:
            raise InvalidPrivacyInput('Analytics purposes use global scope.')


@dataclass(frozen=True)
class DocumentRef:
    document_id: str
    version: str
    sha256: str

    def __post_init__(self):
        validate_uuid(self.document_id)
        if not isinstance(self.version, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', self.version):
            raise InvalidPrivacyInput('Invalid document version.')
        if not isinstance(self.sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', self.sha256):
            raise InvalidPrivacyInput('Invalid document digest.')


@dataclass(frozen=True)
class ConsentEvent:
    event_id: int
    actor: Actor
    permission: Permission
    action: Action
    scope: Scope
    document: DocumentRef
    occurred_at: datetime
    evidence: Evidence
    request_id: str = field(repr=False)


@dataclass(frozen=True)
class MutationResult:
    """Receipt for a write or replay. Check current permission independently."""

    event: ConsentEvent
    replayed: bool

    def __bool__(self):
        raise TypeError('A consent receipt is not an authorization decision.')


@dataclass(frozen=True)
class ConsentChallenge:
    token: str = field(repr=False)
    expires_at: datetime
