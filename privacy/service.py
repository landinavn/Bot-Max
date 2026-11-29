"""Self-service consent decisions scoped to an authenticated actor."""

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

from .documents import Document, DocumentRegistry, DocumentStatus, _validate_lookup
from .errors import (
    ChallengeExpired, ChallengeLimit, ChallengeUnavailable, DocumentUnavailable, IdempotencyConflict,
    InvalidPrivacyInput, PrivacyAccessDenied, RegistryUnavailable,
)
from .models import (
    Action, Actor, Channel, ConsentChallenge, ConsentEvent, DocumentRef, Evidence, MutationResult,
    Namespace, Permission, Product,
    Purpose, Scope, ScopeKind, Subject, utc_timestamp, validate_uuid,
)
from .repository import PrivacyRepository
from .requirements import required_permissions


_POSITIVE_ACTION = {
    Permission.TERMS: Action.ACCEPT,
    Permission.THIRD_PARTY_PHOTO: Action.ATTEST,
    Permission.CHILD_REPRESENTATIVE: Action.ATTEST,
}

_NEGATIVE = (Action.DECLINE, Action.REVOKE)

_SCOPE_FILTER = '''namespace = ? AND subject_id = ? AND permission = ? AND scope = ?
                   AND product = ? AND order_id = ? AND material_id = ? AND purpose = ?'''
_SELECT_EVENT = '''SELECT id, namespace, subject_id, channel, permission, action, scope, product,
                          order_id, material_id, purpose, document_id, document_version,
                          document_sha256, occurred_at, evidence, request_id FROM consent_events'''


class PrivacyService:
    requirements = staticmethod(required_permissions)

    def __init__(
        self, repository: PrivacyRepository, *, allow_previous: Iterable[Permission] = (),
    ):
        self._repository = repository
        self._documents = DocumentRegistry(repository)
        self._allow_previous = frozenset(allow_previous)
        if (Permission.TERMS in self._allow_previous
                or any(not isinstance(permission, Permission) for permission in self._allow_previous)):
            raise InvalidPrivacyInput('Invalid reconfirmation policy.')

    def current_document(self, permission: Permission, language: str = 'ru') -> Document | None:
        return self._documents.current(permission, language)

    def confirm(
        self, actor: Actor, permission: Permission, scope: Scope, document: DocumentRef,
        request_id: str, *, subject: Subject | None = None,
    ) -> MutationResult:
        _validate_context(actor, subject, permission, scope)
        return self._record(actor, permission, scope, document, request_id, _positive_action(permission))

    def decline(
        self, actor: Actor, permission: Permission, scope: Scope, document: DocumentRef,
        request_id: str, *, subject: Subject | None = None,
    ) -> MutationResult:
        _validate_context(actor, subject, permission, scope)
        return self._record(actor, permission, scope, document, request_id, Action.DECLINE)

    def revoke(
        self, actor: Actor, permission: Permission, scope: Scope, document: DocumentRef,
        request_id: str, *, subject: Subject | None = None,
    ) -> MutationResult:
        _validate_context(actor, subject, permission, scope)
        if permission is Permission.TERMS:
            raise InvalidPrivacyInput('Terms acceptance is handled separately from consent withdrawal.')
        return self._record(actor, permission, scope, document, request_id, Action.REVOKE)

    def issue_challenge(
        self, actor: Actor, permission: Permission, scope: Scope, document: DocumentRef,
        action: Action, *, ttl_seconds: int = 300, enforce_budget: bool = False,
        presentation_revision: int | None = None,
    ) -> ConsentChallenge:
        """Bind a server-generated action before presenting the exact document."""
        _validate_context(actor, None, permission, scope)
        _validate_action(permission, action)
        _validate_reference(document)
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 600:
            raise InvalidPrivacyInput('Invalid consent challenge lifetime.')
        token = str(uuid4())
        with self._repository._transaction(write=True) as db:
            self._validate_document(db, actor, permission, scope, document, action)
            if (presentation_revision is not None
                    and presentation_revision != _scope_revision(db, actor, permission, scope)):
                raise ChallengeUnavailable('Consent changed during document presentation.')
            issued_at = _now()
            if enforce_budget:
                _check_challenge_budget(db, actor, issued_at, action)
            expires_at = issued_at + timedelta(seconds=ttl_seconds)
            high_water = db.execute('SELECT COALESCE(MAX(id), 0) FROM consent_events').fetchone()[0]
            db.execute(
                """INSERT INTO consent_challenges (token_hash, namespace, subject_id, channel, permission,
                           action, scope, product, order_id, material_id, purpose, document_id,
                           document_version, document_sha256, issued_at, expires_at, issued_after_event_id, request_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (_token_hash(token), *_binding(actor, permission, scope, document, action),
                 utc_timestamp(issued_at), utc_timestamp(expires_at), high_water, str(uuid4())),
            )
        return ConsentChallenge(token, expires_at)

    def consume_challenge(
        self, actor: Actor, token: str, permission: Permission, scope: Scope,
        document: DocumentRef, action: Action,
    ) -> MutationResult:
        _validate_context(actor, None, permission, scope)
        _validate_action(permission, action)
        _validate_reference(document)
        with self._repository._transaction(write=True) as db:
            challenge = _lookup_challenge(db, actor, token)
            if challenge[:-4] != _binding(actor, permission, scope, document, action):
                raise ChallengeUnavailable('Consent challenge is unavailable.')
            return self._consume(db, actor, permission, scope, document, action, challenge[-4:])

    def consume_challenge_token(
        self, actor: Actor, token: str, *, permits: Callable[[Permission, Scope, Action], bool],
    ) -> MutationResult:
        """Resolve and reauthorize a server binding in its write transaction."""
        _authorize(actor, None)
        with self._repository._transaction(write=True) as db:
            challenge = _lookup_challenge(db, actor, token)
            _, _, _, kind, decision, level, product, order, material, purpose, doc_id, version, digest = challenge[:-4]
            permission, action = Permission(kind), Action(decision)
            scope = Scope(ScopeKind(level), Product(product) if product else None,
                          order or None, material or None, Purpose(purpose))
            document = DocumentRef(doc_id, version, digest)
            _validate_context(actor, None, permission, scope)
            _validate_action(permission, action)
            if not permits(permission, scope, action):
                raise ChallengeUnavailable('Consent challenge is unavailable.')
            return self._consume(db, actor, permission, scope, document, action, challenge[-4:])

    def _consume(self, db, actor, permission, scope, document, action, metadata):
        issued_at, expires_at, high_water, request_id = metadata
        previous = self._replay(db, actor, permission, scope, document, request_id, action)
        if previous:
            return MutationResult(previous, replayed=True)
        if not issued_at <= utc_timestamp(_now()) < expires_at:
            raise ChallengeExpired('Consent challenge expired.')
        if action is _positive_action(permission):
            for level in (scope, *_parents(scope)):
                latest = _last_event(db, actor, permission, level)
                if latest is not None and latest.event_id > high_water:
                    raise ChallengeUnavailable('Consent state changed after the challenge was issued.')
        return self._append(db, actor, permission, scope, document, request_id, action)

    def presentation_revision(self, actor: Actor, permission: Permission, scope: Scope) -> int:
        _validate_context(actor, None, permission, scope)
        with self._repository._transaction() as db:
            return _scope_revision(db, actor, permission, scope)

    def check_challenge_budget(self, actor: Actor) -> None:
        _authorize(actor, None)
        with self._repository._transaction() as db:
            _check_challenge_budget(db, actor, _now(), Action.GRANT)

    def prune_challenges(self, *, retention_days: int, limit: int = 500) -> int:
        """Explicit maintenance only. Preserve durable consent events and recent replays."""
        if type(retention_days) is not int or not 7 <= retention_days <= 3650 or type(limit) is not int or not 1 <= limit <= 1000:
            raise InvalidPrivacyInput('Invalid challenge retention settings.')
        cutoff = utc_timestamp(_now() - timedelta(days=retention_days))
        with self._repository._transaction(write=True) as db:
            return db.execute(
                """DELETE FROM consent_challenges WHERE token_hash IN
                   (SELECT token_hash FROM consent_challenges WHERE expires_at < ? ORDER BY expires_at LIMIT ?)""",
                (cutoff, limit),
            ).rowcount

    def withdrawal_document(self, actor: Actor, permission: Permission, scope: Scope = Scope()) -> Document | None:
        """Resolve the document for withdrawal of the user's global category."""
        _validate_context(actor, None, permission, scope)
        _validate_action(permission, Action.REVOKE)
        if scope.kind is not ScopeKind.GLOBAL:
            raise InvalidPrivacyInput('Expected a global withdrawal scope.')
        with self._repository._transaction() as db:
            latest = _last_event(db, actor, permission, scope, actions=(_positive_action(permission),))
            if latest is None:
                row = db.execute(
                    _SELECT_EVENT + """ WHERE namespace = ? AND subject_id = ? AND permission = ?
                        AND purpose = ? AND action = ? ORDER BY id DESC LIMIT 1""",
                    (actor.subject.namespace, actor.subject.identifier, permission, scope.purpose,
                     _positive_action(permission)),
                ).fetchone()
                latest = _event(row) if row else None
            return self._documents._require(db, latest.document.document_id) if latest else None

    def material_withdrawal_document(self, actor: Actor, permission: Permission, scope: Scope) -> Document | None:
        """Resolve a withdrawal document only for the exact caller-authorized material."""
        _validate_context(actor, None, permission, scope)
        _validate_action(permission, Action.REVOKE)
        if scope.kind is not ScopeKind.MATERIAL:
            raise InvalidPrivacyInput('Expected an exact material withdrawal scope.')
        with self._repository._transaction() as db:
            latest = _last_event(db, actor, permission, scope, actions=(_positive_action(permission),))
            return self._documents._require(db, latest.document.document_id) if latest else None

    def _record(self, actor, permission, scope, document, request_id, action):
        validate_uuid(request_id)
        _validate_reference(document)
        with self._repository._transaction(write=True) as db:
            previous = self._replay(db, actor, permission, scope, document, request_id, action)
            if previous:
                return MutationResult(previous, replayed=True)
            if db.execute('SELECT 1 FROM consent_challenges WHERE request_id = ?', (request_id,)).fetchone():
                raise IdempotencyConflict('Consent request key is reserved for a challenge.')
            return self._append(db, actor, permission, scope, document, request_id, action)

    @staticmethod
    def _replay(db, actor, permission, scope, document, request_id, action):
        previous = db.execute(
            _SELECT_EVENT + ' WHERE namespace = ? AND subject_id = ? AND request_id = ?',
            (actor.subject.namespace, actor.subject.identifier, request_id),
        ).fetchone()
        if previous is None:
            return None
        event = _event(previous)
        if (event.actor, event.permission, event.scope, event.document, event.action) != (
            actor, permission, scope, document, action,
        ):
            raise IdempotencyConflict('Consent request key was already used for a different action.')
        return event

    def _validate_document(self, db, actor, permission, scope, document, action):
        version = self._documents._require(db, document.document_id)
        if version.kind is not permission or version.reference != document:
            raise DocumentUnavailable('Document does not match the consent request.')
        if version.status is DocumentStatus.ACTIVE:
            return
        if (action is not Action.REVOKE or version.status is not DocumentStatus.RETIRED
                or not _withdrawal_matches_history(db, actor, permission, scope, document)):
            raise DocumentUnavailable('Only the active document version can be used for this action.')

    def _append(self, db, actor, permission, scope, document, request_id, action):
        self._validate_document(db, actor, permission, scope, document, action)
        if action is _positive_action(permission) and _ancestor_barrier(db, actor, permission, scope) is None:
            raise PrivacyAccessDenied('An enclosing scope is currently withdrawn.')
        evidence = Evidence.MAX_EXPLICIT_ACTION if actor.channel is Channel.MAX else Evidence.WEB_EXPLICIT_ACTION
        occurred_at = _now()
        event_id = db.execute(
            """INSERT INTO consent_events (namespace, subject_id, channel, permission, action, scope,
                   product, order_id, material_id, purpose, document_id, document_version, document_sha256,
                   occurred_at, evidence, request_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*_binding(actor, permission, scope, document, action), utc_timestamp(occurred_at), evidence, request_id),
        ).lastrowid
        event = ConsentEvent(event_id, actor, permission, action, scope, document, occurred_at, evidence, request_id)
        return MutationResult(event, replayed=False)

    def has_permission(
        self, actor: Actor, permission: Permission, scope: Scope, *, language: str = 'ru',
        subject: Subject | None = None,
    ) -> bool:
        confirmed, current = self._confirmation_state(actor, permission, scope, language, subject)
        return confirmed is not None and current is not None and (
            permission in self._allow_previous or confirmed == current
        )

    def needs_reconfirmation(
        self, actor: Actor, permission: Permission, scope: Scope, *, language: str = 'ru',
        subject: Subject | None = None,
    ) -> bool:
        confirmed, current = self._confirmation_state(actor, permission, scope, language, subject)
        return (permission not in self._allow_previous and confirmed is not None
                and current is not None and confirmed != current)

    def allows_in_transaction(self, db, actor: Actor, permission: Permission, scope: Scope,
                              *, language: str = 'ru') -> bool:
        """Trusted callers supply a transaction from this service's repository."""
        _validate_context(actor, None, permission, scope)
        _validate_lookup(permission, language)
        event = _last_event(db, actor, permission, scope)
        confirmed = self._confirmed(db, actor, permission, scope, language, event)
        current = self._documents._current(db, permission, language)
        return confirmed is not None and current is not None and (
            permission in self._allow_previous or confirmed == current.reference
        )

    def consent_status(
        self, actor: Actor, permission: Permission, scope: Scope, *, language: str = 'ru',
    ) -> tuple[ConsentEvent | None, bool, bool]:
        """Return the latest event, active-document presence and permission from one read snapshot."""
        _validate_context(actor, None, permission, scope)
        _validate_lookup(permission, language)
        with self._repository._transaction() as db:
            event = _last_event(db, actor, permission, scope)
            current = self._documents._current(db, permission, language)
            confirmed = self._confirmed(db, actor, permission, scope, language, event)
            allows = confirmed is not None and current is not None and (
                permission in self._allow_previous or confirmed == current.reference
            )
            return event, current is not None, allows

    def _confirmation_state(self, actor, permission, scope, language, subject):
        _validate_context(actor, subject, permission, scope)
        _validate_lookup(permission, language)
        with self._repository._transaction() as db:
            event = _last_event(db, actor, permission, scope)
            confirmed = self._confirmed(db, actor, permission, scope, language, event)
            current = self._documents._current(db, permission, language)
            return confirmed, current.reference if current else None

    def _confirmed(self, db, actor, permission, scope, language, event):
        if permission is Permission.PORTFOLIO and scope.kind is ScopeKind.GLOBAL:
            return None
        if event is None or event.action is not _positive_action(permission):
            return None
        barrier = _ancestor_barrier(db, actor, permission, scope)
        if barrier is None or event.event_id <= barrier:
            return None
        original = self._documents._require(db, event.document.document_id)
        if (original.reference != event.document or original.kind is not permission
                or original.status not in (DocumentStatus.ACTIVE, DocumentStatus.RETIRED)):
            raise RegistryUnavailable('Consent document integrity check failed.')
        return event.document if original.language == language else None

    def history(
        self, actor: Actor, *, subject: Subject | None = None, limit: int = 100,
        before_event_id: int | None = None, before_receipt: str | None = None,
    ) -> tuple[ConsentEvent, ...]:
        _authorize(actor, subject)
        if type(limit) is not int or not 1 <= limit <= 500:
            raise InvalidPrivacyInput('Invalid consent history limit.')
        if before_event_id is not None and (
            type(before_event_id) is not int or not 0 < before_event_id < 2**63
        ):
            raise InvalidPrivacyInput('Invalid consent history cursor.')
        with self._repository._transaction() as db:
            if before_receipt is not None:
                validate_uuid(before_receipt)
                if before_event_id is not None:
                    raise InvalidPrivacyInput('Use only one consent history cursor.')
                row = db.execute(
                    'SELECT id FROM consent_events WHERE namespace=? AND subject_id=? AND request_id=?',
                    (actor.subject.namespace, actor.subject.identifier, before_receipt),
                ).fetchone()
                if row is None:
                    raise PrivacyAccessDenied('Consent history cursor is unavailable.')
                before_event_id = row[0]
            rows = db.execute(
                _SELECT_EVENT + ''' WHERE namespace = ? AND subject_id = ?
                    AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?''',
                (actor.subject.namespace, actor.subject.identifier, before_event_id, before_event_id, limit),
            )
            return tuple(map(_event, rows))

    def visible_document(self, actor: Actor, document_id: str, *, language: str = 'ru') -> Document:
        """Expose current text or a retired version from this actor's own decisions."""
        _authorize(actor, None)
        validate_uuid(document_id)
        with self._repository._transaction() as db:
            document = self._documents._require(db, document_id)
            if document.language == language:
                if document.status is DocumentStatus.ACTIVE:
                    return document
                if document.status is DocumentStatus.RETIRED and db.execute(
                    'SELECT 1 FROM consent_events WHERE namespace=? AND subject_id=? AND document_id=? LIMIT 1',
                    (actor.subject.namespace, actor.subject.identifier, document_id),
                ).fetchone() is not None:
                    return document
            raise DocumentUnavailable('Document is unavailable.')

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
    if permission is Permission.PORTFOLIO and scope.kind not in (ScopeKind.GLOBAL, ScopeKind.MATERIAL):
        raise InvalidPrivacyInput('Portfolio requires a global preference or specific material.')


def _positive_action(permission):
    return _POSITIVE_ACTION.get(permission, Action.GRANT)


def _state_key(actor, permission, scope):
    return (actor.subject.namespace, actor.subject.identifier, permission, scope.kind,
            scope.product or '', scope.order_id or '', scope.material_id or '', scope.purpose)


def _now():
    return datetime.now(timezone.utc)


def _lookup_challenge(db, actor, token):
    validate_uuid(token)
    challenge = db.execute(
        """SELECT namespace, subject_id, channel, permission, action, scope, product, order_id,
                  material_id, purpose, document_id, document_version, document_sha256,
                  issued_at, expires_at, issued_after_event_id, request_id
           FROM consent_challenges WHERE token_hash = ?""",
        (_token_hash(token),),
    ).fetchone()
    if challenge is None or challenge[:3] != (actor.subject.namespace, actor.subject.identifier, actor.channel):
        raise ChallengeUnavailable('Consent challenge is unavailable.')
    return challenge


def _check_challenge_budget(db, actor, now, action):
    withdrawal = action is Action.REVOKE
    issued_limit, active_limit = (6, 3) if withdrawal else (20, 12)
    minute = utc_timestamp(now - timedelta(minutes=1))
    current = utc_timestamp(now)
    count, active = db.execute(
        """SELECT COUNT(*) FILTER (WHERE c.issued_at > ?),
                  COUNT(*) FILTER (WHERE c.expires_at > ? AND e.id IS NULL)
           FROM consent_challenges AS c
           LEFT JOIN consent_events AS e ON e.namespace = c.namespace
                AND e.subject_id = c.subject_id AND e.request_id = c.request_id
           WHERE c.namespace = ? AND c.subject_id = ?
                AND (c.action = 'revoke') = ?
                AND (c.issued_at > ? OR c.expires_at > ?)""",
        (minute, current, actor.subject.namespace, actor.subject.identifier, withdrawal, minute, current),
    ).fetchone()
    if count >= issued_limit or active >= active_limit:
        raise ChallengeLimit('Consent challenge limit reached.')


def _token_hash(token):
    return sha256(token.encode('ascii')).hexdigest()


def _validate_reference(document):
    if not isinstance(document, DocumentRef):
        raise InvalidPrivacyInput('Expected the exact document reference.')


def _validate_action(permission, action):
    if action in (Action.DECLINE, _positive_action(permission)) and isinstance(action, Action):
        return
    if action is Action.REVOKE and permission is not Permission.TERMS:
        return
    raise InvalidPrivacyInput('Invalid action for this consent category.')


def _binding(actor, permission, scope, document, action):
    owner, identifier, kind, scope_kind, product, order_id, material_id, purpose = _state_key(
        actor, permission, scope,
    )
    return (owner, identifier, actor.channel, kind, action, scope_kind, product, order_id, material_id,
            purpose, document.document_id, document.version, document.sha256)


def _parents(scope):
    if scope.kind is ScopeKind.MATERIAL:
        yield Scope(ScopeKind.ORDER, scope.product, scope.order_id)
    if scope.kind in (ScopeKind.MATERIAL, ScopeKind.ORDER):
        yield Scope(ScopeKind.PRODUCT, scope.product)
    if scope.kind is not ScopeKind.GLOBAL:
        yield Scope(purpose=scope.purpose)


def _scope_revision(db, actor, permission, scope):
    latest = (_last_event(db, actor, permission, level) for level in (scope, *_parents(scope)))
    return max((event.event_id for event in latest if event is not None), default=0)


def _ancestor_barrier(db, actor, permission, scope):
    barrier = 0
    for parent in _parents(scope):
        last = _last_event(db, actor, permission, parent)
        if last is not None and last.action in _NEGATIVE:
            return None
        negative = _last_event(db, actor, permission, parent, actions=_NEGATIVE)
        if negative is not None:
            barrier = max(barrier, negative.event_id)
    return barrier


def _withdrawal_matches_history(db, actor, permission, scope, document):
    exact = _last_event(db, actor, permission, scope, actions=(_positive_action(permission),))
    if exact is not None or scope.kind is ScopeKind.MATERIAL:
        return exact is not None and exact.document == document
    # A broad withdrawal can reference a retired positive document from a narrower scope.
    # It may also reference the last exact confirmation, but not an unrelated subject's history.
    keys = _state_key(actor, permission, scope)
    clauses = ['namespace = ?', 'subject_id = ?', 'permission = ?', 'purpose = ?', 'action = ?',
               'document_id = ?']
    parameters = [*keys[:3], scope.purpose, _positive_action(permission), document.document_id]
    if scope.product is not None:
        clauses.append('product = ?')
        parameters.append(scope.product)
    if scope.order_id is not None:
        clauses.append('order_id = ?')
        parameters.append(scope.order_id)
    return db.execute(
        'SELECT 1 FROM consent_events WHERE ' + ' AND '.join(clauses) + ' LIMIT 1', parameters,
    ).fetchone() is not None


def _last_event(db, actor, permission, scope, *, actions=()):
    query = _SELECT_EVENT + ' WHERE ' + _SCOPE_FILTER
    parameters = _state_key(actor, permission, scope)
    if actions:
        query += ' AND action IN (' + ','.join('?' for _ in actions) + ')'
        parameters += actions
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
