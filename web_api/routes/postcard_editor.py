"""Editor-only routes. The upload request has no body parser."""

from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import Field
from starlette.responses import StreamingResponse
from starlette.background import BackgroundTask
from contextlib import AsyncExitStack

from accounts.errors import AccountError
from auth.errors import InvalidSession
from privacy.errors import PrivacyError
from privacy.models import Action, DocumentRef, Permission
from web_api.account_data.media import stream
from web_api.commerce.card_materials import complete
from web_api.commerce.render import THEMES, VISION
from web_payment_checkout import image_offers
from web_api.commerce.trial import eligible_for_trial
from dataclasses import asdict
from entitlements.repository import one
from accounts.storage import connect
from web_api.commerce.upload_storage import MIMES, RAW_LIMIT
from web_api.dependencies import current_account
from web_api.schemas import EmptyRequest, ErrorResponse, StrictSchema
from web_api.security import APIError

from .commerce import CheckoutRequest, CheckoutView, Package, Permissions, ScopedChallenge, Theme, checkout_view, owner
from .privacy import ChallengeRequest, Consume, UUIDText, _execute

router = APIRouter(prefix='/api/v1/commerce/editor', tags=['TEST postcard editor'])


ImageProduct = Literal['postcard','vision_board']
EditorTheme = Literal['winter','lights','travel','home','career','custom','builder']
PhotoKind = Literal['own_adult','third_party','child','group_adults','group_children']


class CardDesign(StrictSchema):
    event: Annotated[str, Field(max_length=32)]
    template: Annotated[str, Field(max_length=48)] | None = None
    occasion: Annotated[str, Field(max_length=100)] | None = None
    subject: Annotated[str, Field(max_length=32)] | None = None
    subject_custom: Annotated[str, Field(max_length=120)] | None = None
    style: Annotated[str, Field(max_length=32)] | None = None
    details: Annotated[str, Field(max_length=2000)] | None = None
    theme_info: Annotated[str, Field(max_length=500)] | None = None
    people: Annotated[int, Field(ge=1, le=6)] | None = None
    age: Literal['children','teen','adult_or_mixed'] | None = None
    photos: Annotated[list[PhotoKind], Field(min_length=1, max_length=6)] | None = None


class Create(StrictSchema):
    theme: EditorTheme
    product: ImageProduct = 'postcard'
    idempotency_key: UUIDText
    design: CardDesign | None = None


class PhotoScope(StrictSchema):
    subject: Literal['own_adult']
    previous_slot: UUIDText | None = None


class Wish(StrictSchema):
    wish: Annotated[str, Field(max_length=600)]


class DraftPhoto(StrictSchema):
    id: UUIDText
    subject: PhotoKind
    ready: bool


class Draft(StrictSchema):
    id: UUIDText
    theme: EditorTheme
    product: ImageProduct
    title: str
    expires_at: int
    state: Literal['draft', 'queued', 'running', 'blocked', 'unknown', 'ready', 'expired', 'cancelled']
    slot: UUIDText | None
    photos: list[DraftPhoto]
    photo_ready: bool
    wish_ready: bool
    blank_caption: bool
    locked: bool
    work_id: UUIDText | None
    error: Literal['insufficient_image_credits', 'reconciliation_required', 'dispatch_not_started', 'provider_blocked',
                   'provider_rejected', 'provider_configuration', 'provider_rate_limit', 'provider_billing', 'provider_quota',
                   'provider_timeout', 'provider_unknown', 'provider_invalid_response', 'provider_moderation'] | None


class Review(StrictSchema):
    unlimited: bool = False
    draft: Draft
    available: int
    after_generation: int | None
    cost: Literal[1] = 1
    trial_available: bool
    sales_open: bool
    terms_accepted: bool
    offers: list[Package]
    checkout: CheckoutView | None


class WithdrawalSlots(StrictSchema):
    slots: list[UUIDText]


class Options(StrictSchema):
    unlimited: bool = False
    themes: dict[EditorTheme, str]
    available: int
    latest: Draft | None
    wish_limit: Literal[200, 300]
    builder: 'BuilderOptions | None' = None


class BuilderOptions(StrictSchema):
    events: dict[str, str]
    styles: dict[str, str]
    subjects: dict[str, str]
    templates: dict[str, list[tuple[str, str]]]
    max_people: int
    max_photos: int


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
async def options(request: Request, product: ImageProduct = 'postcard'):
    authenticated = (await current_account(request, query_keys={'product'})).id
    editor = worker(request).editor
    row = await editor.postcards.latest(authenticated, editor=True, product=product)
    themes = VISION if product == 'vision_board' else ({'winter': THEMES['winter']} if editor.private_media else THEMES)
    builder = None
    if editor.store.working and product == 'postcard' and editor.allows_route(product, 'builder'):
        from web_api.commerce.max_images import builder_catalog

        catalog = builder_catalog()
        builder = {key: catalog[key] for key in ('events', 'styles', 'subjects', 'max_people', 'max_photos')}
        builder['templates'] = {event: list(templates) for event, templates in catalog['templates'].items()}
        themes = {'builder': 'Конструктор открыток', **themes}
    themes = {key: value for key, value in themes.items() if editor.allows_route(product, key)}
    check = editor.postcards.unlimited_owner
    unlimited = check is not None and await check(authenticated)
    return {'themes': themes, 'latest': await editor.status(row) if row else None, 'wish_limit': 200 if editor.private_media else 300,
            'unlimited': unlimited, 'available': 0 if unlimited else
            await editor.finance.get_available(authenticated, 'image_credit', product), 'builder': builder}


@router.post('', response_model=Draft)
async def create(request: Request, body: Create):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    design = body.design.model_dump(exclude_none=True) if body.design else None
    return await editor.status(await editor.create(authenticated, body.idempotency_key, body.theme, body.product, design))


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
    def execute(_, actor):
        if actor.subject.identifier != authenticated:
            raise APIError(403, 'access_denied')
        row = editor.scope_for_decision(authenticated, identifier, slot, withdrawal)
        return action(editor.privacy, row)

    # The challenge is bound to the exact server slot. Rotation cannot carry it forward.
    return await _execute(request, execute, change=change, priority=withdrawal, withdrawal=withdrawal)


@router.get('/{identifier}/photo/{slot}/permissions', response_model=Permissions)
async def permissions(request: Request, identifier: UUIDText, slot: UUIDText):
    return await scoped(request, identifier, slot, lambda service, row: {'items': service.permissions(row)})


@router.get('/{identifier}/withdrawal-slots', response_model=WithdrawalSlots)
async def withdrawal_slots(request: Request, identifier: UUIDText):
    authenticated = await owner(request)
    return {'slots': await worker(request).editor.withdrawal_slots(authenticated, identifier)}


@router.get('/{identifier}/photo/{slot}/withdrawals', response_model=Permissions)
async def withdrawals(request: Request, identifier: UUIDText, slot: UUIDText):
    return await scoped(request, identifier, slot, lambda service, row: {'items': [
        {**item, 'allowed': False, 'document': None} for item in service.permissions(row)
        if item['withdrawal_document'] is not None
    ]}, withdrawal=True)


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
    def apply(service, row):
        items = service.decide(row, body.challenge, withdrawal=True)
        if row['withdrawal_only']:
            items = [{**item, 'allowed': False, 'document': None} for item in items]
        return {'items': items}
    return await scoped(request, identifier, slot, apply, change=True, withdrawal=True)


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
    row = await editor.preview_row(authenticated, identifier, slot)
    stack = AsyncExitStack()
    try:
        asset, stored = await stack.enter_async_context(editor.open_source(row))
    except BaseException:
        await stack.aclose()
        raise

    async def allowed():
        try:
            if not await recheck():
                return False
            row = await editor.preview_row(authenticated, identifier, slot)
            return await editor.check_source(row, asset, stored, hash_bytes=False)
        except (APIError, PrivacyError, AccountError):
            return False

    try:
        if not await allowed():
            raise APIError(409, 'material_unavailable')
    except BaseException:
        await stack.aclose()
        raise
    return StreamingResponse(stream(asset, 0, asset.size - 1, allowed, cleanup=stack.aclose),
                             background=BackgroundTask(stack.aclose), media_type='image/webp',
                             headers={'Content-Length': str(asset.size), 'Cross-Origin-Resource-Policy': 'same-origin',
                                      'Referrer-Policy': 'no-referrer',
                                      'Content-Security-Policy': "default-src 'none'"})


@router.get('/{identifier}/photo/{slot}/wish', response_model=Wish)
async def read_wish(request: Request, identifier: UUIDText, slot: UUIDText):
    authenticated = await owner(request)
    wish = await worker(request).editor.read_wish(authenticated, identifier, slot)
    if wish is None:
        raise APIError(404, 'not_found')
    return {'wish': wish}


@router.post('/{identifier}/photo/{slot}/wish', response_model=Draft)
async def save_wish(request: Request, identifier: UUIDText, slot: UUIDText, body: Wish):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    return await editor.status(await editor.wish(authenticated, identifier, slot, body.wish))


@router.get('/{identifier}/review', response_model=Review)
async def review(request: Request, identifier: UUIDText):
    authenticated = await owner(request)
    editor = worker(request).editor
    row = await editor.read(authenticated, identifier)
    backend = request.app.state.commerce
    check = editor.postcards.unlimited_owner
    unlimited = check is not None and await check(authenticated)
    available = 0 if unlimited else await editor.finance.get_available(authenticated, 'image_credit', row['product'])
    async with connect(editor.store.path, 3, readonly=True) as db:
        linked = await one(db, 'SELECT order_num FROM web_checkout_drafts WHERE owner=? AND draft_id=?',
                           (authenticated, identifier))
    payment = backend.payment
    checkout = await checkout_view(await payment.read(authenticated, linked['order_num'][4:]), payment) if linked else None
    accepted = await backend.consent.terms(authenticated)
    enabled = editor.allows_route(row['product'], row['theme'])
    return {'draft': await editor.status(row), 'available': available, 'after_generation': available-1 if available else None,
            'unlimited': unlimited,
            'trial_available': enabled and not unlimited and not available and await eligible_for_trial(
                editor.store, authenticated, shared=editor.finance is not backend.data.ledger,
                authority=backend.data.image_wallet),
            'sales_open': enabled and payment.web.issue_enabled, 'terms_accepted': accepted, 'offers': [asdict(item) for item in image_offers(int(payment.web.clock())).values()], 'checkout': checkout}


@router.post('/{identifier}/checkout', response_model=CheckoutView)
async def draft_checkout(request: Request, identifier: UUIDText, body: CheckoutRequest):
    from media_lifecycle_runtime import operation_fence

    async with operation_fence():
        return await _draft_checkout(request, identifier, body)


async def _draft_checkout(request, identifier, body):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    row = await editor.read(authenticated, identifier)
    editor.active(row)
    editor.require_route(row['product'], row['theme'])
    if not complete(row):
        raise APIError(409, 'draft_incomplete')
    await editor.require_all(row)
    backend = request.app.state.commerce
    if not await backend.consent.terms(authenticated):
        raise APIError(409, 'terms_required')
    if request.app.state.settings.working_commerce:
        await backend.require_sale_wallet()
    current = await backend.payment.create(authenticated, body.package, body.idempotency_key, draft=identifier)
    return await checkout_view(current, backend.payment)


@router.post('/{identifier}/start', response_model=Draft, status_code=202)
async def start(request: Request, identifier: UUIDText, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    engine = worker(request)
    return await engine.editor.status(await engine.submit(authenticated, identifier))


@router.post('/{identifier}/reconcile', response_model=Draft)
async def reconcile(request: Request, identifier: UUIDText, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    engine = worker(request)
    return await engine.editor.status(await engine.reconcile(authenticated, identifier))


@router.post('/{identifier}/cancel', response_model=Draft)
async def cancel(request: Request, identifier: UUIDText, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    editor = worker(request).editor
    return await editor.status(await editor.cancel(authenticated, identifier))
