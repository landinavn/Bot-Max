from fastapi import Request
from auth.errors import InvalidSession
from .security import APIError, csrf_check, origin_check


async def checked_account(request, token):
    account = await service(request).get_current_account(token)
    if request.app.state.settings.working_commerce and not await request.app.state.commerce.allows_account(account.id):
        raise InvalidSession()
    cabinet = request.app.state.owner_cabinet
    if cabinet is not None and not await cabinet.allows_account(account.id):
        raise InvalidSession()
    return account


def service(request: Request):
    return request.app.state.auth


async def optional_account(request: Request):
    token=request.cookies.get(request.app.state.settings.session_cookie)
    if not token:
        return None
    try:
        return await checked_account(request, token)
    except InvalidSession:
        return None


async def current_account(request: Request, *, query_keys=frozenset()):
    settings=request.app.state.settings
    origin_check(request,settings)
    keys = [key for key, _ in request.query_params.multi_items()]
    if len(keys) != len(set(keys)) or set(keys) - query_keys:
        raise APIError(422,'invalid_request')
    token=request.cookies.get(settings.session_cookie)
    return await checked_account(request, token)


def mutation(request: Request, context):
    settings=request.app.state.settings
    origin_check(request,settings,required=True)
    csrf_check(request,settings,context)
    if request.query_params:
        raise APIError(422,'invalid_request')
