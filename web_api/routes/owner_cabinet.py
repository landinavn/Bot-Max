"""Authenticated profile information and aggregate local administration."""

from fastapi import APIRouter, Request
from privacy.models import Permission

from ..dependencies import current_account
from ..security import APIError, origin_check


router = APIRouter(prefix='/api/v1')


def profile(request):
    if request.app.state.settings.working_commerce:
        return request.app.state.commerce.cabinet
    return request.app.state.owner_cabinet


@router.get('/account/owner-mode')
async def role(request: Request):
    account = await current_account(request)
    if request.app.state.settings.working_commerce:
        settings = request.app.state.settings
        return {'admin': account.id in settings.admin_accounts, 'max_linking': settings.max_linking_enabled,
                'image_commerce': True}
    return await profile(request).role(account.id)


@router.get('/admin/owner-cabinet')
async def summary(request: Request):
    account = await current_account(request)
    cabinet = profile(request)
    if request.app.state.settings.working_commerce:
        admin = account.id in request.app.state.settings.admin_accounts
    else:
        admin = (await cabinet.role(account.id))['admin']
    if not admin:
        raise APIError(404, 'not_found')
    return await cabinet.counts()


@router.get('/auth/privacy-notice')
async def notice(request: Request):
    origin_check(request, request.app.state.settings)
    if request.query_params:
        raise APIError(422, 'invalid_request')
    privacy = profile(request).privacy
    document = await privacy.run(lambda: privacy.service.current_document(Permission.PERSONAL_DATA))
    if document is None:
        raise APIError(503, 'documents_unavailable')
    return {'version': document.reference.version, 'text': document.text}
