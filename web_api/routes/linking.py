from dataclasses import asdict
from fastapi import APIRouter, Request
from ..dependencies import current_account, mutation, service as auth_service
from ..security import APIError, client_source
from ..schemas import StrictSchema, EmptyRequest
from privacy.models import DocumentRef
from .privacy import DocumentVersion
from payment_receipts.errors import RegistryUnavailable
from typing import Annotated, Literal
from pydantic import Field

router=APIRouter(prefix='/api/v1/account',tags=['account linking'])


class LinkOperation(StrictSchema):
    operation_id: str
    status: Literal['pending','max_confirmed','completed','cancelled','expired','conflict']
    expires_at: int
    max_confirmed: bool
    max_hint: str | None


class LinkTerms(DocumentVersion):
    text: str


class LinkStatus(StrictSchema):
    operation: LinkOperation | None


class LinkStart(LinkStatus):
    code: str
    bot_url: str
    command: str


class LinkID(StrictSchema):
    operation_id: Annotated[str,Field(pattern=r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$')]


class LinkConfirmation(LinkID):
    accepted: DocumentVersion | None = None


class Identity(StrictSchema):
    provider: str
    verified: bool


class Identities(StrictSchema):
    identities: list[Identity]


def linking(request):
    service=request.app.state.linking
    if service is None:
        raise APIError(503,'linking_disabled')
    return service


async def token(request,*,change=False):
    value=request.cookies.get(request.app.state.settings.session_cookie)
    if change:
        mutation(request,value or '')
    await current_account(request)
    return value


def result(operation):
    return {'operation':asdict(operation) if operation else None}


@router.get('/identities',response_model=Identities)
async def identities(request: Request):
    account=await current_account(request)
    items=await auth_service(request).repository.accounts.list_account_identities(account.id)
    return {'identities':[{'provider':provider,'verified':True} for provider in sorted({item.provider for item in items})]}


@router.post('/max-link/start',response_model=LinkStart)
async def start(body: EmptyRequest,request: Request):
    value=await token(request,change=True)
    backend = linking(request)
    cabinet = request.app.state.owner_cabinet
    if cabinet is not None:
        try:
            await cabinet.wallet.require_cohort(cabinet.wallet.cohort)
        except RegistryUnavailable:
            raise APIError(503, 'link_unavailable') from None
    started=await backend.start(value,source=client_source(request,request.app.state.settings))
    return {**result(started.operation),'code':started.code,
            'bot_url':'https://max.ru/se14596751_1_bot','command':'/link_account'}


class LinkStatusWithTerms(LinkStatus):
    terms: LinkTerms | None = None


@router.get('/max-link/status',response_model=LinkStatusWithTerms,response_model_exclude_unset=True)
async def status(request: Request):
    value=await token(request)
    backend = linking(request)
    operation = await backend.status(value)
    response = result(operation)
    if operation and operation.status == 'max_confirmed' and backend.terms is not None:
        document = await backend.terms()
        if document:
            ref = document.reference
            response['terms'] = {'id': ref.document_id, 'version': ref.version, 'sha256': ref.sha256,
                                 'text': document.text}
    return response


@router.post('/max-link/confirm',response_model=LinkStatus)
async def confirm(body: LinkConfirmation,request: Request):
    value=await token(request,change=True)
    accepted = DocumentRef(body.accepted.id, body.accepted.version, body.accepted.sha256) if body.accepted else None
    return result(await linking(request).confirm(value,body.operation_id,
                        source=client_source(request,request.app.state.settings),accepted=accepted))


@router.post('/max-link/cancel',response_model=LinkStatus)
async def cancel(body: LinkID,request: Request):
    value=await token(request,change=True)
    return result(await linking(request).cancel(value,body.operation_id,source=client_source(request,request.app.state.settings)))
