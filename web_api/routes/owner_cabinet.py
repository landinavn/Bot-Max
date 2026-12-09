"""Authenticated profile information and aggregate local administration."""

from fastapi import APIRouter, Request
from privacy.models import Permission

from ..dependencies import current_account
from ..security import APIError, origin_check


router = APIRouter(prefix='/api/v1')


@router.get('/account/owner-mode')
async def role(request: Request):
    account = await current_account(request)
    return await request.app.state.owner_cabinet.role(account.id)


@router.get('/admin/owner-cabinet')
async def summary(request: Request):
    account = await current_account(request)
    cabinet = request.app.state.owner_cabinet
    if not (await cabinet.role(account.id))['admin']:
        raise APIError(404, 'not_found')
    return await cabinet.counts()


@router.get('/auth/privacy-notice')
async def notice(request: Request):
    origin_check(request, request.app.state.settings)
    if request.query_params:
        raise APIError(422, 'invalid_request')
    privacy = request.app.state.owner_cabinet.privacy
    document = await privacy.run(lambda: privacy.service.current_document(Permission.PERSONAL_DATA))
    if document is None:
        raise APIError(503, 'documents_unavailable')
    return {'version': document.reference.version, 'text': document.text}
