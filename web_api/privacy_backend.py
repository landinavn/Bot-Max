"""Web consent adapter with distinct working and fixture authorities."""

from contextlib import contextmanager

from privacy.errors import DocumentUnavailable, PrivacyAccessDenied, RegistryUnavailable
from privacy.models import Action, DocumentRef, Permission, Purpose, Scope
from privacy.registry_executor import run_synthetic
from privacy.repository import PostcardPilotRepository, WorkingPrivacyRepository
from privacy.service import PrivacyService
from privacy.working_owner import shared_anchor


_GLOBAL_PERMISSIONS = frozenset({
    Permission.PERSONAL_DATA, Permission.TERMS, Permission.MARKETING, Permission.ANALYTICS,
})
CHALLENGE_TTL = 180


class WebPilotRepository(PostcardPilotRepository):
    """Uses Privacy Core and its checkpoint, with an isolated SQLite authority."""

    application_id = 0x50525745

    def _check_contents(self, db):
        super()._check_contents(db)
        if db.execute(
            """SELECT 1 FROM documents
               WHERE substr(version,1,5) <> 'TEST-' OR substr(body,1,5) <> 'TEST ' LIMIT 1"""
        ).fetchone():
            raise RegistryUnavailable('Only synthetic Web Privacy documents are supported.')

    @contextmanager
    def _transaction(self, *, write=False):
        try:
            with shared_anchor(self.path), super()._transaction(write=write) as db:
                self._check_contents(db)
                yield db
                if write:
                    self._check_contents(db)
        except OSError:
            raise RegistryUnavailable('Web Privacy fixture is unavailable.') from None


def document_summary(document):
    return {
        'permission': document.kind,
        'id': document.reference.document_id,
        'version': document.reference.version,
        'sha256': document.reference.sha256,
        'language': document.language,
        'status': document.status,
    }


def receipt(event):
    return {
        'id': event.request_id,
        'permission': event.permission,
        'scope': {'kind': event.scope.kind, 'purpose': event.scope.purpose},
        'action': event.action,
        'document': {
            'id': event.document.document_id, 'version': event.document.version, 'sha256': event.document.sha256,
        },
        'occurred_at': event.occurred_at,
        'channel': event.actor.channel,
    }


def _scope(permission):
    purpose = Purpose.BROWSER_ANALYTICS if permission is Permission.ANALYTICS else Purpose.GENERAL
    return Scope(purpose=purpose)


class WebPrivacy:
    def __init__(self, repository):
        self.repository = repository
        self.service = PrivacyService(repository)

    async def run(self, function, *, priority=False):
        return await run_synthetic(function, priority=priority)

    def status(self, actor):
        return {'permissions': [self._status(actor, permission) for permission in Permission]}

    def _status(self, actor, permission):
        scope = _scope(permission)
        base = {'permission': permission, 'scope': {'kind': scope.kind, 'purpose': scope.purpose},
                'allowed': False, 'last_action': None, 'can_decide': False, 'withdraw_document': None}
        if permission not in _GLOBAL_PERMISSIONS:
            return {**base, 'scope': None, 'state': 'scope_unavailable'}

        latest, active, allowed = self.service.consent_status(actor, permission, scope)
        withdrawal = None if permission is Permission.TERMS else self.service.withdrawal_document(actor, permission, scope)
        if not active:
            state = 'documents_unavailable'
        elif latest is None:
            state = 'not_provided'
        elif allowed:
            state = 'provided'
        else:
            state = {Action.DECLINE: 'declined', Action.REVOKE: 'withdrawn'}.get(
                latest.action, 'reconfirmation_required',
            )
        return {**base, 'state': state, 'allowed': allowed, 'last_action': latest.action if latest else None,
                'can_decide': active, 'withdraw_document': document_summary(withdrawal) if withdrawal else None}

    def documents(self, actor):
        active = (self.service.current_document(permission) for permission in Permission)
        return {'documents': [document_summary(document) for document in active if document is not None]}

    def document(self, actor, document_id):
        document = self.service.visible_document(actor, document_id)
        return {**document_summary(document), 'text': document.text}

    def challenge(self, actor, permission, action, reference: DocumentRef):
        if permission not in _GLOBAL_PERMISSIONS or (permission is Permission.TERMS and action is Action.REVOKE):
            raise PrivacyAccessDenied('This Web action needs an authoritative scope.')
        scope = _scope(permission)
        document = (self.service.withdrawal_document(actor, permission, scope) if action is Action.REVOKE
                    else self.service.current_document(permission))
        if document is None or document.reference != reference:
            raise DocumentUnavailable('The displayed Web consent document changed.')
        challenge = self.service.issue_challenge(actor, permission, scope, reference, action,
                                                 ttl_seconds=CHALLENGE_TTL, enforce_budget=True)
        return {'challenge': challenge.token, 'expires_at': challenge.expires_at,
                'permission': permission, 'action': action, 'document': document_summary(document),
                'scope': {'kind': scope.kind, 'purpose': scope.purpose}}

    def decision(self, actor, token, *, withdraw):
        def permits(permission, scope, action):
            return (permission in _GLOBAL_PERMISSIONS and scope == _scope(permission)
                    and (action is Action.REVOKE) == withdraw)

        result = self.service.consume_challenge_token(actor, token, permits=permits)
        return {'receipt': receipt(result.event), 'replayed': result.replayed,
                'current': self._status(actor, result.event.permission)}

    def history(self, actor, *, limit, before):
        rows = self.service.history(actor, limit=limit + 1, before_receipt=before)
        return {'events': [receipt(event) for event in rows[:limit]],
                'next_before': rows[limit - 1].request_id if len(rows) > limit else None}


class SyntheticWebPrivacy(WebPrivacy):
    def __init__(self, repository: WebPilotRepository):
        if type(repository) is not WebPilotRepository:
            raise ValueError('Expected the dedicated Web fixture authority.')
        super().__init__(repository)


class WorkingWebPrivacy(WebPrivacy):
    def __init__(self, repository: WorkingPrivacyRepository):
        if type(repository) is not WorkingPrivacyRepository:
            raise ValueError('Expected the dedicated working authority.')
        super().__init__(repository)
