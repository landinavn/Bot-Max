from contextlib import AsyncExitStack
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from starlette.responses import StreamingResponse
from starlette.background import BackgroundTask

from accounts.errors import AccountError
from auth.errors import InvalidSession
from privacy.errors import PrivacyError
from web_api.app import error_response
from web_api.dependencies import current_account
from web_api.security import APIError
from web_api.schemas import ErrorResponse
from web_api.account_data.media import MIME, bounds, stream
from web_api.account_data.models import EntitlementView, OrderPage, OrderView, Overview, Product, WorkPage, WorkView


router = APIRouter(prefix='/api/v1/account', tags=['account data'], responses={
    404: {'model': ErrorResponse}, 409: {'model': ErrorResponse},
})
Limit = Annotated[int, Query(ge=1, le=20)]
Cursor = Annotated[str | None, Query(min_length=1, max_length=80)]
PAGING = frozenset({'limit', 'cursor'})
MEDIA_TYPES = {mime: {'schema': {'type': 'string', 'format': 'binary'}} for mime in MIME.values()}


async def owned(request, *, query_keys=frozenset()):
    account = await current_account(request, query_keys=query_keys)
    return request.app.state.account_data, account.id


@router.get('/overview', response_model=Overview)
async def overview(request: Request):
    backend, owner = await owned(request)
    return await backend.overview(owner)


@router.get('/entitlements', response_model=EntitlementView)
async def entitlements(request: Request):
    backend, owner = await owned(request)
    return await backend.entitlements(owner)


@router.get('/orders', response_model=OrderPage)
async def orders(request: Request, limit: Limit = 10, cursor: Cursor = None):
    backend, owner = await owned(request, query_keys=PAGING)
    items, next_cursor = await backend.orders(owner, limit, cursor)
    return OrderPage(items=items, next_cursor=next_cursor)


@router.get('/orders/{ref}', response_model=OrderView)
async def order(request: Request, ref: UUID):
    backend, owner = await owned(request)
    return await backend.order(owner, str(ref))


@router.get('/works', response_model=WorkPage)
async def works(request: Request, limit: Limit = 10, cursor: Cursor = None, product: Product | None = None):
    backend, owner = await owned(request, query_keys=PAGING | {'product'})
    items, next_cursor = await backend.works(owner, limit, cursor, product)
    return WorkPage(items=items, next_cursor=next_cursor)


@router.get('/works/{ref}', response_model=WorkView)
async def work(request: Request, ref: UUID):
    backend, owner = await owned(request)
    return await backend.work(owner, str(ref))


@router.get('/works/{ref}/content', response_class=StreamingResponse, openapi_extra={
    'parameters': [{
        'name': 'Range', 'in': 'header', 'required': False, 'schema': {'type': 'string'},
        'description': 'One bytes range. Multi-range requests are rejected after authorization.',
    }],
}, responses={
    200: {'description': 'Authorized media', 'content': MEDIA_TYPES},
    206: {'description': 'Authorized single byte range', 'content': MEDIA_TYPES},
    416: {'model': ErrorResponse, 'description': 'Invalid or unsatisfiable range'},
})
async def content(request: Request, ref: UUID):
    return await deliver(request, str(ref))


@router.get('/works/{ref}/download', response_class=StreamingResponse, responses={
    200: {'description': 'Authorized media download', 'content': MEDIA_TYPES},
    206: {'description': 'Authorized single byte range', 'content': MEDIA_TYPES},
    409: {'model': ErrorResponse, 'description': 'Media no longer available or ownership unverified'},
    416: {'model': ErrorResponse, 'description': 'Invalid or unsatisfiable range'},
})
async def download(request: Request, ref: UUID):
    return await deliver(request, str(ref), attachment=True)


async def deliver(request, ref, *, attachment=False):
    backend, owner = await owned(request)
    stack = AsyncExitStack()
    try:
        asset, identity = await stack.enter_async_context(backend.open_content(owner, ref))
        selected = bounds(asset.size, request.headers)
        if selected is None:
            await stack.aclose()
            response = error_response(416, 'range_not_satisfiable')
            response.headers['Content-Range'] = f'bytes */{asset.size}'
            return response
        start, end, status = selected

        async def recheck():
            try:
                account = await current_account(request)
                return account.id == owner and await backend.content(owner, ref) == identity
            except (APIError, InvalidSession, AccountError, PrivacyError):
                return False

        if not await recheck():
            raise APIError(409, 'material_unavailable')
        headers = {'Accept-Ranges': 'bytes', 'Content-Length': str(end - start + 1),
                   'Cache-Control': 'private, no-store',
                   'Referrer-Policy': 'no-referrer', 'Cross-Origin-Resource-Policy': 'same-origin',
                   'Content-Security-Policy': "default-src 'none'"}
        if status == 206:
            headers['Content-Range'] = f'bytes {start}-{end}/{asset.size}'
        if attachment:
            filename = {'image': 'postcard.webp', 'audio': 'song.mp3', 'video': 'video.mp4'}[asset.kind]
            headers['Content-Disposition'] = f'attachment; filename="{filename}"'
        return StreamingResponse(stream(asset, start, end, recheck, cleanup=stack.aclose), status_code=status,
                                 background=BackgroundTask(stack.aclose), headers=headers, media_type=MIME[asset.kind])
    except BaseException:
        await stack.aclose()
        raise
