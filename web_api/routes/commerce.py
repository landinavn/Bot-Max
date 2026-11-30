"""Authenticated TEST commerce routes. No provider callback is exposed here."""

from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from accounts.storage import connect
from auth.errors import InvalidSession
from entitlements.repository import one
from pydantic import Field

from privacy.models import Action, DocumentRef, Permission
from web_api.commerce.catalog import PACKAGES
from web_api.commerce.render import PHOTOS, THEMES, WISHES
from web_api.dependencies import current_account, mutation
from web_api.routes.privacy import ChallengeRequest, Consume, DocumentDetail, UUIDText, _execute
from web_api.schemas import EmptyRequest, OKResponse, StrictSchema
from web_api.security import APIError


router = APIRouter(prefix='/api/v1/commerce', tags=['TEST Web commerce'])
generation = APIRouter(prefix='/api/v1/commerce/postcards', tags=['TEST Web postcards'])
PackageCode = Literal['one', 'three', 'five', 'fifteen']
Theme = Literal['winter', 'lights']
Photo = Literal['snow', 'paper']
Wish = Literal['warm', 'snow']


class Package(StrictSchema):
    code: PackageCode
    credits: int
    amount_kopecks: int
    currency: Literal['RUB']
    version: str


class Catalogue(StrictSchema):
    items: list[Package]
    mode: Literal['TEST'] = 'TEST'
    terms_accepted: bool
    generation_enabled: bool
    editor_enabled: bool


class CheckoutRequest(StrictSchema):
    package: PackageCode
    idempotency_key: UUIDText


class CheckoutView(StrictSchema):
    id: UUIDText
    package: Package
    state: Literal['pending', 'confirmed', 'paid', 'declined', 'cancelled', 'expired', 'link_unknown', 'late_confirmed', 'reconciliation_required']
    expires_at: int
    payment_flow: Literal['simulator','prodamus_mock'] = 'simulator'
    simulator: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None


class LatestCheckout(StrictSchema):
    checkout: CheckoutView | None


class DraftRequest(StrictSchema):
    theme: Theme
    photo: Photo
    wish: Wish
    idempotency_key: UUIDText


class DraftView(StrictSchema):
    id: UUIDText
    theme: Theme
    photo: Photo
    wish: Wish
    state: Literal['draft', 'running', 'blocked', 'unknown', 'ready']
    requires_new_draft: bool
    work_id: UUIDText | None


class PostcardOptions(StrictSchema):
    themes: dict[Theme, str]
    photos: dict[Photo, str]
    wishes: dict[Wish, str]
    latest: DraftView | None
    available: int


class ScopedPermission(StrictSchema):
    permission: Literal['personal_data_processing', 'photo_processing', 'terms_acceptance']
    allowed: bool
    last_action: Literal['grant', 'accept', 'decline', 'revoke'] | None
    document: DocumentDetail | None
    withdrawal_document: DocumentDetail | None


class Permissions(StrictSchema):
    items: list[ScopedPermission]


class ScopedChallenge(StrictSchema):
    challenge: UUIDText
    expires_at: datetime


async def owner(request, *, change=False):
    account = await current_account(request)
    if change:
        mutation(request, request.cookies.get(request.app.state.settings.session_cookie))
    return account.id


async def checkout_view(row, payment):
    flow = 'simulator'
    if (display := getattr(payment, 'display', None)) is not None:
        flow = 'prodamus_mock'
        state, simulator = await display(row)
    else:
        state = row['state']
        if state == 'pending' and payment.store.now() >= row['expires']:
            state = 'expired'
        simulator = state in ('pending', 'confirmed', 'paid')
    return {'id': row['id'], 'state': state, 'expires_at': row['expires'],
            'package': {**{key: row[key] for key in ('credits', 'amount_kopecks', 'currency', 'version')},
                        'code': row['package']},
            'payment_flow': flow, 'simulator': payment.link_token(row) if simulator else None}


def draft_view(row):
    return {**{key: row[key] for key in ('id', 'theme', 'photo', 'wish', 'state')},
            'requires_new_draft': bool(row['state'] == 'blocked' and row['reservation_id']),
            'work_id': row['work_id'] if row['state'] == 'ready' else None}


@router.get('/packages', response_model=Catalogue)
async def packages(request: Request):
    authenticated = await owner(request)
    backend = request.app.state.commerce
    return {'items': [asdict(item) for item in PACKAGES.values()],
            'terms_accepted': await backend.consent.terms(authenticated),
            'generation_enabled': request.app.state.settings.web_postcard_generation_enabled,
            'editor_enabled': request.app.state.settings.web_postcard_upload_enabled}


@router.post('/checkout', response_model=CheckoutView)
async def checkout(request: Request, body: CheckoutRequest):
    authenticated = await owner(request, change=True)
    backend = request.app.state.commerce
    if not await backend.consent.terms(authenticated):
        raise APIError(409, 'terms_required')
    row = await backend.payment.create(authenticated, body.package, body.idempotency_key)
    return await checkout_view(row, backend.payment)


@router.get('/checkout', response_model=LatestCheckout)
async def latest_checkout(request: Request):
    authenticated = await owner(request)
    backend = request.app.state.commerce
    async with connect(backend.store.path, 3, readonly=True) as db:
        row = await one(db, 'SELECT * FROM web_checkouts WHERE owner=? ORDER BY created DESC,rowid DESC LIMIT 1',
                        (authenticated,))
    return {'checkout': await checkout_view(row, backend.payment) if row else None}


@router.get('/checkout/{identifier}', response_model=CheckoutView)
async def read_checkout(request: Request, identifier: UUIDText):
    authenticated = await owner(request)
    backend = request.app.state.commerce
    row = await backend.store.read('checkout', authenticated, identifier)
    return await checkout_view(row, backend.payment)


@router.post('/checkout/{identifier}/reconcile', response_model=CheckoutView)
async def reconcile_payment(request: Request, identifier: UUIDText, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    payment = request.app.state.commerce.payment
    return await checkout_view(await payment.settle(authenticated, identifier), payment)


@generation.get('', response_model=PostcardOptions)
async def options(request: Request):
    authenticated = await owner(request)
    backend = request.app.state.commerce
    row = await backend.postcards.latest(authenticated)
    return {'themes': THEMES, 'photos': {key: value[0] for key, value in PHOTOS.items()}, 'wishes': WISHES,
            'latest': draft_view(row) if row else None,
            'available': await backend.data.ledger.get_available(authenticated, 'image_credit', 'postcard')}


@generation.post('/trial', response_model=OKResponse)
async def trial(request: Request, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    await request.app.state.commerce.trial(authenticated)
    return {'status': 'ok'}


@generation.post('', response_model=DraftView)
async def create_draft(request: Request, body: DraftRequest):
    authenticated = await owner(request, change=True)
    row = await request.app.state.commerce.postcards.create(
        authenticated, body.idempotency_key, body.theme, body.photo, body.wish)
    return draft_view(row)


@generation.get('/{identifier}', response_model=DraftView)
async def read_draft(request: Request, identifier: UUIDText):
    authenticated = await owner(request)
    row = await request.app.state.commerce.store.read('postcard', authenticated, identifier)
    if row['editor']:
        raise APIError(404, 'not_found')
    return draft_view(row)


async def _consent(request, identifier, action, *, change=False, withdrawal=False):
    authenticated = await owner(request, change=change)
    backend = request.app.state.commerce
    row = await backend.store.read('postcard', authenticated, identifier)
    if row['editor']:
        raise APIError(404, 'not_found')

    def execute(web_privacy, actor):
        if actor.subject.identifier != authenticated:
            raise APIError(403, 'access_denied')
        return action(backend.consent, row)

    return await _execute(request, execute, change=change, priority=withdrawal, withdrawal=withdrawal)


@generation.get('/{identifier}/permissions', response_model=Permissions)
async def permissions(request: Request, identifier: UUIDText):
    return await _consent(request, identifier, lambda service, row: {'items': service.permissions(row)})


@generation.post('/{identifier}/permissions/challenge', response_model=ScopedChallenge)
async def permission_challenge(request: Request, identifier: UUIDText, body: ChallengeRequest):
    reference = DocumentRef(body.document.id, body.document.version, body.document.sha256)
    return await _consent(request, identifier, lambda service, row: service.challenge(
        row, Permission(body.permission), Action(body.action), reference),
        change=True, withdrawal=body.action == 'revoke')


@generation.post('/{identifier}/permissions/decision', response_model=Permissions)
async def permission_decision(request: Request, identifier: UUIDText, body: Consume):
    return await _consent(request, identifier, lambda service, row: {'items': service.decide(row, body.challenge, withdrawal=False)},
                          change=True)


@generation.post('/{identifier}/permissions/withdraw', response_model=Permissions)
async def permission_withdraw(request: Request, identifier: UUIDText, body: Consume):
    return await _consent(request, identifier, lambda service, row: {
        'items': service.decide(row, body.challenge, withdrawal=True)},
        change=True, withdrawal=True)


async def _execute_generation(request, identifier, *, allow_new):
    authenticated = await owner(request, change=True)

    async def recheck():
        try:
            return (await current_account(request)).id == authenticated
        except InvalidSession:
            return False
    backend = request.app.state.commerce
    if (await backend.store.read('postcard', authenticated, identifier))['editor']:
        raise APIError(404, 'not_found')
    result = await backend.postcards.run(authenticated, identifier, recheck, allow_new=allow_new)
    return draft_view(result)


@generation.post('/{identifier}/start', response_model=DraftView)
async def start(request: Request, identifier: UUIDText, body: EmptyRequest):
    return await _execute_generation(request, identifier, allow_new=True)


@generation.post('/{identifier}/reconcile', response_model=DraftView)
async def reconcile_generation(request: Request, identifier: UUIDText, body: EmptyRequest):
    return await _execute_generation(request, identifier, allow_new=False)
