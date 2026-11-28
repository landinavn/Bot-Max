"""Self-service consent decisions scoped to an authenticated actor."""

from collections.abc import Iterable
from datetime import datetime, timezone

from .documents import Document, DocumentRegistry, DocumentStatus, _validate_lookup
from .errors import (
    DocumentUnavailable, IdempotencyConflict, InvalidPrivacyInput, PrivacyAccessDenied, RegistryUnavailable,
)
from .models import (
    Action, Actor, Channel, ConsentEvent, DocumentRef, Evidence, Namespace, Permission, Product,
    Purpose, Scope, ScopeKind, Subject, utc_timestamp, validate_uuid,
)
from .repository import PrivacyRepository
from .requirements import required_permissions


_POSITIVE_ACTION = {
    Permission.TERMS: Action.ACCEPT,
    Permission.THIRD_PARTY_PHOTO: Action.ATTEST,
    Permission.CHILD_REPRESENTATIVE: Action.ATTEST,
}

_SCOPE_FILTER = '''namespace = ? AND subject_id = ? AND permission = ? AND scope = ?
                   AND product = ? AND order_id = ? AND material_id = ? AND purpose = ?'''
_SELECT_EVENT = '''SELECT id, namespace, subject_id, channel, permission, action, scope, product,
                          order_id, material_id, purpose, document_id, document_version,
                          document_sha256, occurred_at, evidence, request_id FROM consent_events'''


class PrivacyService:
    requirements = staticmethod(required_permissions)

    def __init__(
        self, repository: PrivacyRepository, *, require_current: Iterable[Permission] = (),
    ):
        self._repository = repository
        self._documents = DocumentRegistry(repository)
        self._require_current = frozenset(require_current)
        if any(not isinstance(permission, Permission) for permission in self._require_current):
            raise InvalidPrivacyInput('Invalid reconfirmation policy.')

    def current_document(self, permission: Permission, language: str = 'ru') -> Document | None:
        return self._documents.current(permission, language)

    def confirm(
        self, actor: Actor, permission: Permission, scope: Scope, document: DocumentRef,
        request_id: str, *, subject: Subject | None = None,
    ) -> ConsentEvent:
        _validate_context(actor, subject, permission, scope)
        return self._record(actor, permission, scope, document, request_id, _positive_action(permission))

    def decline(
        self, actor: Actor, permission: Permission, scope: Scope, document: DocumentRef,
        request_id: str, *, subject: Subject | None = None,
    ) -> ConsentEvent:
        _validate_context(actor, subject, permission, scope)
        return self._record(actor, permission, scope, document, request_id, Action.DECLINE)

    def revoke(
        self, actor: Actor, permission: Permission, scope: Scope, document: DocumentRef,
        request_id: str, *, subject: Subject | None = None,
    ) -> ConsentEvent:
        _validate_context(actor, subject, permission, scope)
        if permission is Permission.TERMS:
            raise InvalidPrivacyInput('Terms acceptance is handled separately from consent withdrawal.')
        return self._record(actor, permission, scope, document, request_id, Action.REVOKE)

    def _record(self, actor, permission, scope, document, request_id, action):
        validate_uuid(request_id)
        if not isinstance(document, DocumentRef):
            raise InvalidPrivacyInput('Expected the exact document reference.')
        with self._repository._transaction(write=True) as db:
            previous = db.execute(
                _SELECT_EVENT + ' WHERE namespace = ? AND subject_id = ? AND request_id = ?',
                (actor.subject.namespace, actor.subject.identifier, request_id),
            ).fetchone()
            if previous:
                event = _event(previous)
                if (event.actor, event.permission, event.scope, event.document, event.action) != (
                    actor, permission, scope, document, action,
                ):
                    raise IdempotencyConflict('Consent request key was already used for a different action.')
                return event

            version = self._documents._require(db, document.document_id)
            if version.kind is not permission or version.reference != document:
                raise DocumentUnavailable('Document does not match the consent request.')
            if action is Action.REVOKE:
                positive = _last_event(db, actor, permission, scope, action=_positive_action(permission))
                if positive is None or positive.document != document:
                    raise DocumentUnavailable('Withdrawal must reference the last confirmation in this scope.')
            elif version.status is not DocumentStatus.ACTIVE:
                raise DocumentUnavailable('Only the active document version can be used for this action.')

            evidence = Evidence.MAX_EXPLICIT_ACTION if actor.channel is Channel.MAX else Evidence.WEB_EXPLICIT_ACTION
            occurred_at = datetime.now(timezone.utc)
            owner, identifier, kind, scope_kind, product, order_id, material_id, purpose = _state_key(
                actor, permission, scope,
            )
            event_id = db.execute(
                '''INSERT INTO consent_events (namespace, subject_id, channel, permission, action, scope,
                       product, order_id, material_id, purpose, document_id, document_version, document_sha256,
                       occurred_at, evidence, request_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (owner, identifier, actor.channel, kind, action, scope_kind, product, order_id,
                 material_id, purpose, document.document_id, document.version, document.sha256,
                 utc_timestamp(occurred_at), evidence, request_id),
            ).lastrowid
            return ConsentEvent(event_id, actor, permission, action, scope, document, occurred_at, evidence, request_id)

    def has_permission(
        self, actor: Actor, permission: Permission, scope: Scope, *, language: str = 'ru',
        subject: Subject | None = None,
    ) -> bool:
        confirmed, current = self._confirmation_state(actor, permission, scope, language, subject)
        return confirmed is not None and current is not None and (
            permission not in self._require_current or confirmed == current
        )

    def needs_reconfirmation(
        self, actor: Actor, permission: Permission, scope: Scope, *, language: str = 'ru',
        subject: Subject | None = None,
    ) -> bool:
        confirmed, current = self._confirmation_state(actor, permission, scope, language, subject)
        return (permission in self._require_current and confirmed is not None
                and current is not None and confirmed != current)

    def _confirmation_state(self, actor, permission, scope, language, subject):
        _validate_context(actor, subject, permission, scope)
        _validate_lookup(permission, language)
        with self._repository._transaction() as db:
            event = _last_event(db, actor, permission, scope)
            if event is None or event.action is not _positive_action(permission):
                return None, None
            original = self._documents._require(db, event.document.document_id)
            if (original.reference != event.document or original.kind is not permission
                    or original.status not in (DocumentStatus.ACTIVE, DocumentStatus.RETIRED)):
                raise RegistryUnavailable('Consent document integrity check failed.')
            current = self._documents._current(db, permission, language)
            return (
                event.document if original.language == language else None,
                current.reference if current else None,
            )

    def history(
        self, actor: Actor, *, subject: Subject | None = None, limit: int = 100,
        before_event_id: int | None = None,
    ) -> tuple[ConsentEvent, ...]:
        _authorize(actor, subject)
        if type(limit) is not int or not 1 <= limit <= 500:
            raise InvalidPrivacyInput('Invalid consent history limit.')
        if before_event_id is not None and (
            type(before_event_id) is not int or not 0 < before_event_id < 2**63
        ):
            raise InvalidPrivacyInput('Invalid consent history cursor.')
        with self._repository._transaction() as db:
            rows = db.execute(
                _SELECT_EVENT + ''' WHERE namespace = ? AND subject_id = ?
                    AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?''',
                (actor.subject.namespace, actor.subject.identifier, before_event_id, before_event_id, limit),
            )
            return tuple(map(_event, rows))

    def allows_marketing_messages(self, actor: Actor, scope: Scope = Scope(), *, language: str = 'ru') -> bool:
        return self.has_permission(actor, Permission.MARKETING, scope, language=language)

    def allows_promotional_offers(self, actor: Actor, scope: Scope = Scope(), *, language: str = 'ru') -> bool:
        return self.has_permission(actor, Permission.MARKETING, scope, language=language)

    def allows_portfolio_publication(self, actor: Actor, scope: Scope, *, language: str = 'ru') -> bool:
        return self.has_permission(actor, Permission.PORTFOLIO, scope, language=language)

    def allows_browser_analytics(self, actor: Actor, *, language: str = 'ru') -> bool:
        return self.has_permission(actor, Permission.ANALYTICS, Scope(purpose=Purpose.BROWSER_ANALYTICS),
                                   language=language)

    def allows_offline_conversions(self, actor: Actor, *, language: str = 'ru') -> bool:
        return self.has_permission(actor, Permission.ANALYTICS, Scope(purpose=Purpose.OFFLINE_CONVERSIONS),
                                   language=language)


def _authorize(actor: Actor, subject: Subject | None) -> None:
    if not isinstance(actor, Actor) or (
        subject is not None and (not isinstance(subject, Subject) or subject != actor.subject)
    ):
        raise PrivacyAccessDenied('Consent access is restricted to the authenticated subject.')


def _validate_context(actor, subject, permission, scope):
    _authorize(actor, subject)
    if not isinstance(permission, Permission) or not isinstance(scope, Scope):
        raise InvalidPrivacyInput('Invalid consent permission or scope.')
    if (permission is Permission.ANALYTICS) == (scope.purpose is Purpose.GENERAL):
        raise InvalidPrivacyInput('Consent purpose does not match the permission.')
    if scope.purpose is Purpose.BROWSER_ANALYTICS and actor.channel is not Channel.WEB:
        raise PrivacyAccessDenied('Browser analytics requires a Web subject.')
    if permission is Permission.MARKETING and scope.kind is not ScopeKind.GLOBAL:
        raise InvalidPrivacyInput('Marketing consent uses global scope.')
    if permission is Permission.PORTFOLIO and scope.kind is not ScopeKind.MATERIAL:
        raise InvalidPrivacyInput('Portfolio consent requires a specific material.')


def _positive_action(permission):
    return _POSITIVE_ACTION.get(permission, Action.GRANT)


def _state_key(actor, permission, scope):
    return (actor.subject.namespace, actor.subject.identifier, permission, scope.kind,
            scope.product or '', scope.order_id or '', scope.material_id or '', scope.purpose)


def _last_event(db, actor, permission, scope, *, action=None):
    query = _SELECT_EVENT + ' WHERE ' + _SCOPE_FILTER
    parameters = _state_key(actor, permission, scope)
    if action is not None:
        query += ' AND action = ?'
        parameters += (action,)
    row = db.execute(query + ' ORDER BY id DESC LIMIT 1', parameters).fetchone()
    return _event(row) if row else None


def _event(row):
    (event_id, namespace, identifier, channel, permission, action, scope, product, order_id,
     material_id, purpose, document_id, version, digest, occurred_at, evidence, request_id) = row
    try:
        return ConsentEvent(
            event_id, Actor(Subject(Namespace(namespace), identifier), Channel(channel)),
            Permission(permission), Action(action),
            Scope(ScopeKind(scope), Product(product) if product else None,
                  order_id or None, material_id or None, Purpose(purpose)),
            DocumentRef(document_id, version, digest), datetime.fromisoformat(occurred_at),
            Evidence(evidence), request_id,
        )
    except (ValueError, TypeError):
        raise RegistryUnavailable('Consent event integrity check failed.') from None
