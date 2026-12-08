"""Authenticated service drafts. The browser never confirms a payment."""

from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import Field

from web_api.routes.commerce import owner
from web_api.routes.privacy import UUIDText
from web_api.schemas import EmptyRequest, StrictSchema
from web_api.security import APIError


router = APIRouter(prefix='/api/v1/commerce/services', tags=['Web service orders'])
Lyrics = Annotated[str, Field(min_length=1, max_length=5000)]


class DraftInput(StrictSchema):
    idempotency_key: UUIDText
    product: Literal['song_short', 'song_full', 'musical_direct', 'musical_upsell']
    offer: Literal['fun', 'gift', 'direct', 'upsell']
    details: Annotated[str, Field(min_length=1, max_length=1000)]
    occasion: Annotated[str, Field(min_length=1, max_length=60)]
    style: Annotated[str, Field(max_length=100)] = ''
    voice: Literal['male', 'female', 'mixed']
    lyrics: Lyrics | None = None
    source_work: UUIDText | None = None


class LyricsReview(StrictSchema):
    lyrics: Lyrics


class SavedAudio(StrictSchema):
    audio_work: UUIDText


class CheckoutCommand(StrictSchema):
    idempotency_key: UUIDText


class MediaInput(StrictSchema):
    source_draft: UUIDText | None = None
    audio_work: UUIDText | None = None


def backend(request):
    return request.app.state.commerce.service_orders


@router.get('')
async def list_services(request: Request):
    authenticated = await owner(request)
    service = backend(request)
    return {'offers': service.public_offers(),
            'latest': await service.latest(authenticated), 'consent': await service.allowed(authenticated)}


@router.post('')
async def new_draft(request: Request, body: DraftInput):
    authenticated = await owner(request, change=True)
    service = backend(request)
    identifier = await service.create(authenticated, body.idempotency_key, body.product, body.offer,
                                      body.details, body.occasion, body.style, body.voice, body.lyrics,
                                      source_work=body.source_work)
    return await service.status(authenticated, identifier)


@router.get('/{identifier}')
async def read_draft(request: Request, identifier: UUIDText):
    return await backend(request).status(await owner(request), identifier)


@router.get('/checkout/{identifier}')
async def return_from_checkout(request: Request, identifier: UUIDText):
    return await backend(request).from_payment(await owner(request), identifier)


@router.post('/{identifier}/lyrics')
async def lyrics(request: Request, identifier: UUIDText, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    service = backend(request)
    await service.draft_lyrics(authenticated, identifier)
    return await service.status(authenticated, identifier)


@router.post('/{identifier}/approve')
async def approve(request: Request, identifier: UUIDText, body: LyricsReview):
    authenticated = await owner(request, change=True)
    service = backend(request)
    await service.approve(authenticated, identifier, body.lyrics)
    return await service.status(authenticated, identifier)


@router.post('/{identifier}/approve-audio')
async def approve_audio(request: Request, identifier: UUIDText, body: SavedAudio):
    authenticated = await owner(request, change=True)
    service = backend(request)
    await service.approve_saved_audio(authenticated, identifier, body.audio_work)
    return await service.status(authenticated, identifier)


@router.post('/{identifier}/checkout')
async def checkout(request: Request, identifier: UUIDText, body: CheckoutCommand):
    authenticated = await owner(request, change=True)
    service = backend(request)
    if await service.checkout(authenticated, identifier, body.idempotency_key) is None:
        raise APIError(409, 'checkout_unavailable')
    return await service.status(authenticated, identifier)


@router.post('/{identifier}/media')
async def media(request: Request, identifier: UUIDText, body: MediaInput):
    authenticated = await owner(request, change=True)
    if not body.source_draft and not body.audio_work:
        raise APIError(422, 'invalid_service_source')
    service = backend(request)
    await service.attach(authenticated, identifier, body.source_draft, body.audio_work)
    return await service.status(authenticated, identifier)


@router.post('/{identifier}/start', status_code=202)
async def start(request: Request, identifier: UUIDText, body: EmptyRequest):
    authenticated = await owner(request, change=True)
    service = backend(request)
    await service.start(authenticated, identifier)
    return await service.status(authenticated, identifier)
