"""Authenticated access to consent documents, decisions and withdrawal history."""

import asyncio
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field

from privacy.errors import (
    ChallengeExpired, ChallengeLimit, ChallengeUnavailable, DocumentUnavailable,
    IdempotencyConflict, InvalidPrivacyInput, PrivacyAccessDenied, RegistryUnavailable,
)
from privacy.models import Action, Actor, DocumentRef, Permission
from privacy.registry_executor import RegistryBusy
from ..dependencies import current_account, mutation, service
from ..schemas import ErrorResponse, StrictSchema
from ..security import APIError

router = APIRouter(prefix='/api/v1/account/privacy', tags=['Web Privacy'])
_UUID = r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$'
UUIDText = Annotated[str, Field(pattern=_UUID)]
ActionName = Literal['grant', 'accept', 'attest', 'decline', 'revoke']
PermissionName = Literal[
    'personal_data_processing', 'terms_acceptance', 'photo_processing', 'third_party_photo_authorization',
    'child_data_representative_confirmation', 'marketing_messages', 'analytics', 'portfolio_publication',
]


class DocumentVersion(StrictSchema):
    id: UUIDText
    version: Annotated[str, Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')]
    sha256: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


class ScopeView(StrictSchema):
    kind: Literal['global', 'product', 'order', 'material']
    purpose: Literal['general', 'browser_analytics', 'offline_conversions']


class DocumentSummary(DocumentVersion):
    permission: PermissionName
    language: str
    status: Literal['active', 'retired']


class DocumentDetail(DocumentSummary):
    text: str


class Documents(StrictSchema):
    documents: list[DocumentSummary]


class PermissionStatus(StrictSchema):
    permission: PermissionName
    scope: ScopeView | None
    state: Literal[
        'not_provided', 'provided', 'declined', 'withdrawn', 'reconfirmation_required',
        'documents_unavailable', 'scope_unavailable',
    ]
    allowed: bool
    can_decide: bool
    last_action: ActionName | None
    withdraw_document: DocumentSummary | None


class Status(StrictSchema):
    permissions: list[PermissionStatus]


class ChallengeRequest(StrictSchema):
    permission: PermissionName
    action: ActionName
    document: DocumentVersion


class ChallengeResponse(StrictSchema):
    challenge: UUIDText
    expires_at: datetime
    permission: PermissionName
    action: ActionName
    document: DocumentSummary
    scope: ScopeView


class Consume(StrictSchema):
    challenge: UUIDText


class Receipt(StrictSchema):
    id: UUIDText
    permission: PermissionName
    scope: ScopeView
    action: ActionName
    document: DocumentVersion
    occurred_at: datetime
    channel: Literal['web']


class Decision(StrictSchema):
    receipt: Receipt
    replayed: bool
    current: PermissionStatus


class History(StrictSchema):
    events: list[Receipt]
    next_before: UUIDText | None


class DeletionInfo(StrictSchema):
    available: Literal[False] = False
    message: str


async def _execute(request, operation, *, change=False, priority=False, withdrawal=False,
                   query_keys=frozenset(), detail=False):
    account = await current_account(request, query_keys=query_keys)
    cookie = request.cookies.get(request.app.state.settings.session_cookie)
    if change:
        mutation(request, cookie)
    backend = request.app.state.privacy
    if backend is None:
        raise APIError(503, 'privacy_unavailable')
    actor = Actor.from_web(account.id)
    auth = service(request)
    loop = asyncio.get_running_loop()

    def job():
        if change:
            # The queued command must still belong to a live session when it starts.
            # Authentication finishes before opening any Privacy SQLite transaction.
            pending = asyncio.run_coroutine_threadsafe(auth.get_current_account(cookie), loop)
            try:
                verified = pending.result(timeout=6)
            except TimeoutError:
                pending.cancel()
                raise RegistryUnavailable('Session recheck is unavailable.') from None
            if verified.id != account.id:
                raise APIError(403, 'access_denied')
        return operation(backend, actor)

    try:
        return await backend.run(job, priority=priority)
    except ChallengeExpired:
        raise APIError(409, 'challenge_expired') from None
    except DocumentUnavailable:
        if detail:
            raise APIError(404, 'access_denied') from None
        raise APIError(409, 'document_changed') from None
    except (ChallengeUnavailable, PrivacyAccessDenied, IdempotencyConflict):
        raise APIError(403, 'access_denied') from None
    except InvalidPrivacyInput:
        raise APIError(422, 'invalid_request') from None
    except ChallengeLimit:
        raise APIError(429, 'rate_limited') from None
    except RegistryBusy:
        if withdrawal:
            raise APIError(503, 'withdrawal_unconfirmed') from None
        raise APIError(429, 'rate_limited') from None
    except RegistryUnavailable:
        raise APIError(503, 'withdrawal_unconfirmed' if withdrawal else 'privacy_unavailable') from None


@router.get('/status', response_model=Status)
async def status(request: Request):
    return await _execute(request, lambda backend, actor: backend.status(actor))


@router.get('/documents', response_model=Documents)
async def documents(request: Request):
    return await _execute(request, lambda backend, actor: backend.documents(actor))


@router.get('/documents/{document_id}', response_model=DocumentDetail,
            responses={404: {'model': ErrorResponse, 'description': 'Document unavailable to this account.'}})
async def document(request: Request, document_id: UUIDText):
    return await _execute(request, lambda backend, actor: backend.document(actor, document_id), detail=True)


@router.post('/challenge', response_model=ChallengeResponse)
async def challenge(body: ChallengeRequest, request: Request):
    reference = DocumentRef(body.document.id, body.document.version, body.document.sha256)
    permission, action = Permission(body.permission), Action(body.action)
    return await _execute(request, lambda backend, actor: backend.challenge(actor, permission, action, reference),
                          change=True, priority=action is Action.REVOKE)


@router.post('/decision', response_model=Decision)
async def decision(body: Consume, request: Request):
    return await _execute(request, lambda backend, actor: backend.decision(actor, body.challenge, withdraw=False),
                          change=True)


@router.post('/withdraw', response_model=Decision)
async def withdraw(body: Consume, request: Request):
    return await _execute(request, lambda backend, actor: backend.decision(actor, body.challenge, withdraw=True),
                          change=True, priority=True, withdrawal=True)


@router.get('/history', response_model=History)
async def history(request: Request, limit: Annotated[int, Query(ge=1, le=50)] = 20,
                  before: Annotated[str | None, Query(pattern=_UUID)] = None):
    return await _execute(request, lambda backend, actor: backend.history(actor, limit=limit, before=before),
                          query_keys={'limit', 'before'})


@router.get('/deletion-info', response_model=DeletionInfo)
async def deletion_info(request: Request):
    await current_account(request)
    if request.app.state.privacy is None:
        raise APIError(503, 'privacy_unavailable')
    return {'message': 'Запрос на удаление или ограничение обработки можно направить в поддержку: landinavn@mail.ru.'}
