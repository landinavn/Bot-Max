"""Authenticated private-media order and operator endpoints."""
import asyncio
from io import BytesIO
from typing import Annotated, Literal
from zipfile import ZIP_STORED, ZipFile

from fastapi import APIRouter, Path, Request
from pydantic import Field
from starlette.responses import Response, StreamingResponse

from accounts.storage import connect
from auth.security import token_hash
from commercial_catalog import FULFILLMENT_PRODUCTS
from media_lifecycle_runtime import operation_fence
from privacy.models import Action, DocumentRef, Permission
from web_api.account_data.media import bounds, stream
from web_api.commerce.upload_storage import normalize, read_checked, thread_call
from web_api.commerce.store import one
from web_api.schemas import EmptyRequest, StrictSchema
from web_api.security import APIError

from .commerce import owner
from .postcard_editor import session_check
from .privacy import ChallengeRequest, Consume, UUIDText, _execute


router = APIRouter(prefix='/api/v1/commerce/fulfillment', tags=['Media orders'])
operator_router = APIRouter(prefix='/api/v1/admin/fulfillment', tags=['Media operations'])
ProductCode = Literal['photosession','animation','mother','mother_bday','cartoon_short','cartoon_long',
                      'ded_single','ded_family','multstudio','custom_order']
Slot = Annotated[int, Path(ge=1,le=7)]


class DraftInput(StrictSchema):
    idempotency_key: UUIDText
    product: ProductCode
    offer: Annotated[str, Field(pattern=r'^[A-Za-z0-9_]{1,20}$')]
    theme: Annotated[str, Field(pattern=r'^[a-z0-9_]{1,40}$')]
    second_theme: Annotated[str, Field(pattern=r'^[a-z0-9_]{0,40}$')] = ''
    subject: Literal['adult','third_party','child','none','group_adults','group_children']


class Child(StrictSchema):
    name: Annotated[str, Field(min_length=1,max_length=64,pattern=r"^[\w .'-]+$")]
    age: Annotated[int, Field(ge=0,le=17)]
    facts: Annotated[str, Field(max_length=280)] = ''
    gender: Literal['','мальчик','девочка'] = ''
    wish: Annotated[str, Field(max_length=60)] = ''


class Brief(StrictSchema):
    note: Annotated[str, Field(max_length=1600)] = ''
    children: Annotated[list[Child], Field(max_length=6)] = Field(default_factory=list)
    caption: Annotated[str, Field(max_length=260)] = ''
    birthday_number: Annotated[int, Field(ge=0,le=99)] | None = None
    ded_achievement: Annotated[str, Field(max_length=300)] = ''
    ded_quality: Annotated[str, Field(max_length=300)] = ''
    ded_task: Annotated[str, Field(max_length=300)] = ''
    ded_common: Annotated[str, Field(max_length=60)] = ''


class Checkout(StrictSchema):
    idempotency_key: UUIDText
    quote_revision: Annotated[str, Field(pattern=r'^(?:WEB|TEST)-quote-[a-f0-9]{16}$')] | None = None


class Quote(StrictSchema):
    amount_kopecks: Annotated[int, Field(ge=100,le=100000000)]


StudioStage = Literal['script', 'characters', 'scenes', 'preview', 'final']
StudioVideoStage = Literal['preview', 'final']
StudioRevision = Annotated[int, Path(ge=1,le=10)]
DedRevision = Annotated[int, Path(ge=1,le=2)]


class DedVoiceApproval(StrictSchema):
    checksum: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]


class StudioProposal(StrictSchema):
    stage: StudioStage
    content: dict


class MaxStudioReview(StrictSchema):
    format: Literal['max-studio-review-v1']
    project: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
    episode: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
    stage: StudioStage
    native_revision: Annotated[int, Field(ge=1,le=1_000_000)]
    native_context: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
    checksum: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
    content: dict


class StudioDecision(StrictSchema):
    stage: StudioStage
    revision: Annotated[int, Field(ge=1, le=10)]
    digest: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
    action: Literal['approve', 'changes']


def fulfillment(request):
    return request.app.state.commerce.fulfillment


async def operator(request, *, change=False):
    account = await owner(request, change=change)
    if account not in request.app.state.settings.fulfillment_operators:
        raise APIError(404, 'not_found')
    settings = request.app.state.settings
    now = int(request.app.state.auth.clock())
    async with connect(settings.database, settings.database_timeout, readonly=True) as db:
        session = await one(db, '''SELECT 1 FROM auth_sessions WHERE account_id=? AND token_hash=?
            AND revoked_at IS NULL AND expires_at>? AND idle_expires_at>? AND created_at BETWEEN ? AND ?''',
                            (account, token_hash(request.cookies.get(settings.session_cookie)), now, now, now-300, now))
    if session is None:
        raise APIError(403, 'fresh_auth_required')
    return account


@router.get('')
async def catalog(request: Request):
    await owner(request)
    return fulfillment(request).catalog()


@router.post('')
async def create(request: Request, body: DraftInput):
    user = await owner(request, change=True)
    service = fulfillment(request)
    identifier = await service.create(user, body.idempotency_key, body.product, body.offer, body.subject,
                                      body.theme, body.second_theme)
    return await service.status(user, identifier)


@router.get('/{identifier}')
async def read(request: Request, identifier: UUIDText):
    return await fulfillment(request).status(await owner(request), identifier)


@router.get('/{identifier}/photos.zip')
async def photo_package(request: Request, identifier: UUIDText):
    user = await owner(request)
    service = fulfillment(request)
    order = await service.status(user, identifier)
    if order['product'] != 'photosession' or order['stage'] != 'ready' or len(order['slots']) != order['quantity']:
        raise APIError(404, 'not_found')
    recheck = session_check(request, user)
    output = BytesIO()
    async with operation_fence():
        with ZipFile(output, 'w', compression=ZIP_STORED) as archive:
            for slot in order['slots']:
                async with service.commerce.data.open_content(user, slot['work']) as (asset, _):
                    with read_checked(asset.path, asset.version) as file:
                        archive.writestr(f"photo-{slot['slot']:02d}.webp", await thread_call(file.read))
        last = await service.commerce.data.work(user, order['slots'][-1]['work'])
        if not last.content_available or not await recheck():
            raise APIError(409, 'material_unavailable')
    return Response(output.getvalue(), media_type='application/zip', headers={
        'Content-Disposition': 'attachment; filename="photosession.zip"',
    })


@router.get('/checkout/{identifier}')
async def return_from_checkout(request: Request, identifier: UUIDText):
    service = fulfillment(request)
    user = await owner(request)
    async with connect(service.store.path, 3, readonly=True) as db:
        row = await one(db, '''SELECT f.id FROM web_checkout_drafts c JOIN web_fulfillment_orders f
            ON c.owner=f.owner AND c.draft_id=f.id WHERE c.owner=? AND c.order_num=?''', (user, 'web-'+identifier))
    if row is None:
        raise APIError(404, 'not_found')
    return await service.status(user, row['id'])


@router.get('/{identifier}/permissions')
async def permissions(request: Request, identifier: UUIDText):
    service = fulfillment(request)
    row = await service.read(await owner(request), identifier)
    return await _execute(request, lambda *_: {'items': service.permission_items(row)})


@router.post('/{identifier}/permissions/challenge')
async def challenge(request: Request, identifier: UUIDText, body: ChallengeRequest):
    service = fulfillment(request)
    row = await service.read(await owner(request, change=True), identifier)
    ref = DocumentRef(body.document.id, body.document.version, body.document.sha256)
    withdraw = body.action == Action.REVOKE
    paid = False
    if not withdraw and service.store.now() >= row['expires']:
        checkout = (await service.status(row['owner'], identifier))['checkout']
        paid = checkout is not None and checkout['state'] == 'paid'
    return await _execute(request, lambda *_: service.challenge(row, Permission(body.permission), Action(body.action), ref, paid=paid),
                          change=True, priority=withdraw, withdrawal=withdraw)


@router.post('/{identifier}/permissions/decision')
async def decision(request: Request, identifier: UUIDText, body: Consume):
    service = fulfillment(request)
    row = await service.read(await owner(request, change=True), identifier)
    return await _execute(request, lambda *_: {'items': service.decide(row, body.challenge)}, change=True)


@router.post('/{identifier}/permissions/withdraw')
async def withdraw(request: Request, identifier: UUIDText, body: Consume):
    service = fulfillment(request)
    row = await service.read(await owner(request, change=True), identifier)
    return await _execute(request, lambda *_: {'items': service.decide(row, body.challenge, withdrawal=True)},
                          change=True, priority=True, withdrawal=True)


@router.post('/{identifier}/photo/{slot}')
async def photo(request: Request, identifier: UUIDText, slot: Annotated[int, Path(ge=1,le=6)]):
    user = await owner(request, change=True)
    service = fulfillment(request)
    size = request.headers.get('content-length')
    await service.store_photo(user, identifier, slot, request, int(size) if size is not None else None,
                              request.headers['content-type'], session_check(request, user))
    return await service.status(user, identifier)


@router.post('/{identifier}/submit')
async def submit(request: Request, identifier: UUIDText, body: Brief):
    user = await owner(request, change=True)
    service = fulfillment(request)
    row = await service.read(user, identifier)
    exclude = None if service._ded_order(row) else {'ded_achievement': True, 'ded_quality': True,
        'ded_task': True, 'ded_common': True, 'children': {'__all__': {'gender','wish'}}}
    await service.submit(user, identifier, body.model_dump(exclude=exclude))
    return await service.status(user, identifier)


def ded_review(request):
    review = fulfillment(request).ded
    if review is None:
        raise APIError(404, 'not_found')
    return review


@router.get('/{identifier}/ded-review')
async def ded_status(request: Request, identifier: UUIDText):
    user = await owner(request)
    return await ded_review(request).read(user, identifier)


@router.post('/{identifier}/ded-review/{revision}/revise')
async def ded_revise(request: Request, identifier: UUIDText, revision: DedRevision, body: Brief):
    user = await owner(request, change=True)
    review = ded_review(request)
    await review.revise(user, identifier, revision, body.model_dump())
    return await review.read(user, identifier)


@router.post('/{identifier}/ded-review/{revision}/approve')
async def ded_approve(request: Request, identifier: UUIDText, revision: DedRevision, body: DedVoiceApproval):
    user = await owner(request, change=True)
    review = ded_review(request)
    await review.approve(user, identifier, revision, body.checksum)
    return await review.read(user, identifier)


@router.get('/{identifier}/ded-review/{revision}/audio')
async def ded_audio(request: Request, identifier: UUIDText, revision: DedRevision):
    user = await owner(request)
    review = ded_review(request)
    asset = await review.audio(user, identifier, revision)
    interval = bounds(asset.size, request.headers)
    if interval is None:
        return Response(status_code=416, headers={'Content-Range':f'bytes */{asset.size}'})
    first, last, status = interval
    session = session_check(request, user)

    async def recheck():
        try:
            return await session() and await review.audio(user, identifier, revision) == asset
        except APIError:
            return False

    headers = {'Accept-Ranges':'bytes','Content-Length':str(last-first+1), 'Referrer-Policy':'no-referrer'}
    if status == 206:
        headers['Content-Range'] = f'bytes {first}-{last}/{asset.size}'
    return StreamingResponse(stream(asset, first, last, recheck), media_type='audio/mpeg', status_code=status, headers=headers)


@router.post('/{identifier}/checkout')
async def checkout(request: Request, identifier: UUIDText, body: Checkout):
    user = await owner(request, change=True)
    service = fulfillment(request)
    await service.checkout(user, identifier, body.idempotency_key, body.quote_revision)
    return await service.status(user, identifier)


@router.post('/{identifier}/start', status_code=202)
async def start(request: Request, identifier: UUIDText, body: EmptyRequest):
    user = await owner(request, change=True)
    service = fulfillment(request)
    await service.start(user, identifier)
    return await service.status(user, identifier)


@router.post('/{identifier}/retry/{slot}', status_code=202)
async def retry(request: Request, identifier: UUIDText, slot: Slot, body: EmptyRequest):
    user = await owner(request, change=True)
    service = fulfillment(request)
    await service.retry(user, identifier, slot)
    return await service.status(user, identifier)


@operator_router.get('')
async def queue(request: Request):
    await operator(request)
    return {'items': await fulfillment(request).operator_queue()}


@operator_router.get('/{identifier}')
async def detail(request: Request, identifier: UUIDText):
    return await fulfillment(request).operator_order(await operator(request), identifier)


@router.get('/{identifier}/studio')
async def studio_history(request: Request, identifier: UUIDText):
    return await fulfillment(request).studio.items(await owner(request), identifier)


@router.post('/{identifier}/studio')
async def studio_decision(request: Request, identifier: UUIDText, body: StudioDecision):
    actor = await owner(request, change=True)
    review = fulfillment(request).studio
    await review.decide(actor, identifier, body.stage, body.revision, body.digest, body.action)
    return await review.items(actor, identifier)


@operator_router.get('/{identifier}/studio')
async def studio_operator_history(request: Request, identifier: UUIDText):
    await operator(request)
    return await fulfillment(request).studio.items(None, identifier)


@operator_router.post('/{identifier}/studio')
async def studio_proposal(request: Request, identifier: UUIDText, body: StudioProposal):
    actor = await operator(request, change=True)
    review = fulfillment(request).studio
    await review.propose(actor, identifier, body.stage, body.content)
    return await review.items(None, identifier)


@operator_router.post('/{identifier}/studio-import')
async def studio_import(request: Request, identifier: UUIDText, body: MaxStudioReview):
    actor = await operator(request, change=True)
    review = fulfillment(request).studio
    await review.import_max(actor, identifier, body.model_dump())
    return await review.items(None, identifier)


@router.get('/{identifier}/studio-video/{stage}/{revision}')
async def studio_video(request: Request, identifier: UUIDText, stage: StudioVideoStage, revision: StudioRevision):
    account = await owner(request)
    service = fulfillment(request)
    asset = await service.studio.video(account, identifier, stage, revision)
    interval = bounds(asset.size, request.headers)
    if interval is None:
        return Response(status_code=416, headers={'Content-Range':f'bytes */{asset.size}'})
    first, last, status = interval
    session = session_check(request, account)

    async def recheck():
        return await session() and await service.allowed(await service.read(account, identifier))

    headers = {'Accept-Ranges':'bytes','Content-Length':str(last-first+1)}
    if status == 206:
        headers['Content-Range'] = f'bytes {first}-{last}/{asset.size}'
    return StreamingResponse(stream(asset, first, last, recheck), media_type='video/mp4', status_code=status, headers=headers)


@operator_router.post('/{identifier}/studio-video/{stage}/{revision}')
async def studio_attach_video(request: Request, identifier: UUIDText, stage: StudioVideoStage, revision: StudioRevision):
    actor = await operator(request, change=True)
    review = fulfillment(request).studio
    await review._latest(None, identifier, stage, revision)
    if request.headers['content-type'] != 'video/mp4':
        raise APIError(415, 'invalid_service_result')
    data = await video_result(await result_bytes(request, 32 * 1024**2))
    if await operator(request, change=True) != actor:
        raise APIError(403, 'access_denied')
    await review.attach_video(actor, identifier, stage, revision, data)
    return await review.items(None, identifier)


@operator_router.post('/{identifier}/studio-publish/{revision}')
async def studio_publish_video(request: Request, identifier: UUIDText, revision: StudioRevision, body: EmptyRequest):
    actor = await operator(request, change=True)
    service = fulfillment(request)
    await service.studio.publish_video(actor, identifier, revision)
    return await service.operator_order(actor, identifier)


@operator_router.get('/{identifier}/photo/{slot}')
async def operator_photo(request: Request, identifier: UUIDText, slot: Slot):
    actor = await operator(request)
    service = fulfillment(request)
    asset, row = await service.operator_input(actor, identifier, slot)
    session = session_check(request, actor)

    async def recheck():
        return await session() and await service.allowed(row)

    return StreamingResponse(stream(asset, 0, asset.size-1, recheck), media_type='image/webp', headers={
        'Content-Disposition': 'attachment; filename="source.webp"',
        'Content-Length': str(asset.size),
    })


@operator_router.post('/{identifier}/quote')
async def quote(request: Request, identifier: UUIDText, body: Quote):
    actor = await operator(request, change=True)
    service = fulfillment(request)
    await service.quote(actor, identifier, body.amount_kopecks)
    return await service.operator_order(actor, identifier)


async def video_result(data):
    # ffprobe reads exclusively the supplied local data. External references, attachments,
    # secondary containers and executable playlist formats do not enter the published object.
    if len(data) < 24 or data[4:8] != b'ftyp':
        raise APIError(422, 'invalid_service_result')
    import json
    from pathlib import Path
    from media_scratch import temporary_media

    with temporary_media(prefix='web-inspection-') as target:
        path = Path(target) / 'result.mp4'
        await thread_call(path.write_bytes, data)
        process = await asyncio.create_subprocess_exec(
            'ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-f', 'mov',
            '-enable_drefs', '0',
            '-show_entries', 'stream=codec_name,codec_type,width,height:format=duration', '-of', 'json',
            str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 10)
            evidence = json.loads(stdout)
            video = [s for s in evidence['streams'] if s['codec_type'] == 'video']
            if (process.returncode or len(video) != 1 or len(evidence['streams']) > 2
                    or any(s['codec_type'] not in ('audio','video') for s in evidence['streams'])
                    or video[0]['codec_name'] not in ('h264','hevc','av1')
                    or not 1 <= video[0]['width'] <= 4096 or not 1 <= video[0]['height'] <= 4096
                    or not 0 < float(evidence['format']['duration']) <= 600):
                raise ValueError('Unsupported result')
        except (ValueError, KeyError, TimeoutError) as error:
            raise APIError(422, 'invalid_service_result') from error
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    return data


async def result_bytes(request, limit):
    data = bytearray()
    try:
        async with asyncio.timeout(30):
            async for part in request.stream():
                if len(part)+len(data) > limit:
                    raise APIError(413, 'upload_too_large')
                data.extend(part)
    except TimeoutError:
        raise APIError(408, 'upload_timed_out') from None
    return bytes(data)


@operator_router.post('/{identifier}/results/{slot}')
async def result(request: Request, identifier: UUIDText, slot: Slot):
    actor = await operator(request, change=True)
    service = fulfillment(request)
    from web_api.commerce.fulfillment import output_kind
    order = await service.operator_order(actor, identifier)
    mime = request.headers['content-type']
    kind = output_kind(order['product'])
    if mime != ('image/webp' if kind == 'image' else 'video/mp4'):
        raise APIError(415, 'invalid_service_result')
    limit = (2 if kind == 'image' else 32) * 1024**2
    data = await result_bytes(request, limit)
    if await operator(request, change=True) != actor:
        raise APIError(403, 'access_denied')
    clean = await (thread_call(normalize, BytesIO(data), len(data), mime) if kind == 'image' else video_result(data))
    await service.manual_result(actor, identifier, slot, clean)
    return await service.operator_order(actor, identifier)


assert set(ProductCode.__args__) == FULFILLMENT_PRODUCTS.keys()
