"""Editor-only routes. The upload request has no body parser."""

from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import Field
from starlette.responses import StreamingResponse

from accounts.errors import AccountError
from auth.errors import InvalidSession
from privacy.errors import PrivacyError
from privacy.models import Action, DocumentRef, Permission
from web_api.account_data.media import stream
from web_api.commerce.render import THEMES
from web_api.commerce.upload_storage import MIMES, RAW_LIMIT
from web_api.dependencies import current_account
from web_api.schemas import EmptyRequest, ErrorResponse, StrictSchema
from web_api.security import APIError

from .commerce import Permissions, ScopedChallenge, Theme, owner
from .privacy import ChallengeRequest, Consume, UUIDText, _execute

router = APIRouter(prefix='/api/v1/commerce/editor', tags=['TEST postcard editor'])


class Create(StrictSchema):
    theme: Theme
    idempotency_key: UUIDText


class PhotoScope(StrictSchema):
    subject: Literal['own_adult']
    previous_slot: UUIDText | None = None


class Wish(StrictSchema):
    wish: Annotated[str, Field(min_length=1, max_length=600)]


class Draft(StrictSchema):
    id: UUIDText
    theme: Theme
    expires_at: int
    state: Literal['draft', 'queued', 'running', 'blocked', 'unknown', 'ready', 'expired', 'cancelled']
    slot: UUIDText | None
    photo_ready: bool
    wish_ready: bool
    locked: bool
    work_id: UUIDText | None
    error: Literal['insufficient_image_credits'] | None


class Options(StrictSchema):
    themes: dict[Theme, str]
    available: int
    latest: Draft | None


def worker(request):
    return request.app.state.postcard_worker


def session_check(request, account):
    async def recheck():
        try:
            return (await current_account(request)).id == account
        except InvalidSession:
            return False
    return recheck


@router.get('', response_model=Options)
async def options(request: Request):
    authenticated = await owner(request)
    editor = worker(request).editor
    row = await editor.postcards.latest(authenticated, editor=True)
    return {'themes': THEMES, 'latest': await editor.status(row) if row else None,
            'available': await editor.finance.get_available(authenticated, 'image_credit', 'postcard')}


@router.post('', response_model=Draft)
async def create(request: Request, body: Create):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    return await editor.status(await editor.create(authenticated, body.idempotency_key, body.theme))


@router.get('/{identifier}', response_model=Draft)
async def read(request: Request, identifier: UUIDText):
    authenticated = await owner(request)
    editor = worker(request).editor
    return await editor.status(await editor.read(authenticated, identifier))


@router.post('/{identifier}/photo-scope', response_model=Draft)
async def select_scope(request: Request, identifier: UUIDText, body: PhotoScope):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    return await editor.status(await editor.photo_scope(authenticated, identifier, body.previous_slot))


async def scoped(request, identifier, slot, action, *, change=False, withdrawal=False):
    authenticated = await owner(request, change=change)
    editor = worker(request).editor
    row = await editor.read(authenticated, identifier)
    editor.check_slot(row, slot)

    def execute(_, actor):
        if actor.subject.identifier != authenticated:
            raise APIError(403, 'access_denied')
        return action(editor.privacy, row)

    # The challenge is bound to the exact server slot. Rotation cannot carry it forward.
    return await _execute(request, execute, change=change, priority=withdrawal, withdrawal=withdrawal)


@router.get('/{identifier}/photo/{slot}/permissions', response_model=Permissions)
async def permissions(request: Request, identifier: UUIDText, slot: UUIDText):
    return await scoped(request, identifier, slot, lambda service, row: {'items': service.permissions(row)})


@router.post('/{identifier}/photo/{slot}/permissions/challenge', response_model=ScopedChallenge)
async def challenge(request: Request, identifier: UUIDText, slot: UUIDText, body: ChallengeRequest):
    reference = DocumentRef(body.document.id, body.document.version, body.document.sha256)
    return await scoped(request, identifier, slot, lambda service, row: service.challenge(
        row, Permission(body.permission), Action(body.action), reference),
        change=True, withdrawal=body.action == 'revoke')


@router.post('/{identifier}/photo/{slot}/permissions/decision', response_model=Permissions)
async def decision(request: Request, identifier: UUIDText, slot: UUIDText, body: Consume):
    return await scoped(request, identifier, slot, lambda service, row: {
        'items': service.decide(row, body.challenge, withdrawal=False)}, change=True)


@router.post('/{identifier}/photo/{slot}/permissions/withdraw', response_model=Permissions)
async def withdraw(request: Request, identifier: UUIDText, slot: UUIDText, body: Consume):
    return await scoped(request, identifier, slot, lambda service, row: {
        'items': service.decide(row, body.challenge, withdrawal=True)}, change=True, withdrawal=True)


@router.post('/{identifier}/photo/{slot}', response_model=Draft, openapi_extra={
    'requestBody': {'required': True, 'content': {
        mime: {'schema': {'type': 'string', 'format': 'binary', 'maxLength': RAW_LIMIT}} for mime in MIMES
    }},
}, responses={408: {'model': ErrorResponse}, 507: {'model': ErrorResponse}})
async def upload(request: Request, identifier: UUIDText, slot: UUIDText):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    length = request.headers.get('content-length')
    mime = request.headers['content-type']
    row = await editor.upload(authenticated, identifier, slot, request, int(length) if length else None,
                              mime, session_check(request, authenticated))
    return await editor.status(row)


@router.get('/{identifier}/photo/{slot}/preview', response_class=StreamingResponse, responses={
    200: {'content': {'image/webp': {'schema': {'type': 'string', 'format': 'binary'}}}},
})
async def preview(request: Request, identifier: UUIDText, slot: UUIDText):
    authenticated = await owner(request)
    editor = worker(request).editor
    recheck = session_check(request, authenticated)
    asset = await editor.preview(authenticated, identifier, slot)

    async def allowed():
        try:
            return await recheck() and await editor.preview(authenticated, identifier, slot) == asset
        except (APIError, PrivacyError, AccountError):
            return False

    if not await allowed():
        raise APIError(409, 'material_unavailable')
    return StreamingResponse(stream(asset, 0, asset.size - 1, allowed), media_type='image/webp',
                             headers={'Content-Length': str(asset.size), 'Cross-Origin-Resource-Policy': 'same-origin',
                                      'Referrer-Policy': 'no-referrer',
                                      'Content-Security-Policy': "default-src 'none'"})


@router.get('/{identifier}/photo/{slot}/wish', response_model=Wish)
async def read_wish(request: Request, identifier: UUIDText, slot: UUIDText):
    authenticated = await owner(request)
    wish = await worker(request).editor.read_wish(authenticated, identifier, slot)
    if not wish:
        raise APIError(404, 'not_found')
    return {'wish': wish}


@router.post('/{identifier}/photo/{slot}/wish', response_model=Draft)
async def save_wish(request: Request, identifier: UUIDText, slot: UUIDText, body: Wish):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    return await editor.status(await editor.wish(authenticated, identifier, slot, body.wish))


@router.post('/{identifier}/start', response_model=Draft, status_code=202)
async def start(request: Request, identifier: UUIDText, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    engine = worker(request)
    return await engine.editor.status(await engine.submit(authenticated, identifier))


@router.post('/{identifier}/cancel', response_model=Draft)
async def cancel(request: Request, identifier: UUIDText, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    return await editor.status(await editor.cancel(authenticated, identifier))
