"""Owner-only editorial controls, separate from commercial rights."""

import re
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import Field, field_validator

from ..articles import ArticleConflict, PRODUCTS
from ..dependencies import current_account, mutation, service
from ..schemas import StrictSchema
from ..security import APIError

PREFIX = '/api/v1/admin/articles'
BODY_LIMIT = 64 * 1024
router = APIRouter(prefix=PREFIX, tags=['Article editor'])
UUIDText = Annotated[str, Field(pattern=r'^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$')]
Revision = Annotated[int, Field(ge=0, le=2**31 - 1)]


def text(value):
    if not isinstance(value, str):
        return value
    clean = value.strip()
    if re.search(r'[\x00-\x08\x0b-\x1f]', clean):
        raise ValueError('Unexpected control characters')
    return clean


class Section(StrictSchema):
    heading: Annotated[str, Field(min_length=3, max_length=120)]
    text: Annotated[str, Field(min_length=40, max_length=3500)]
    _normalize = field_validator('heading', 'text', mode='before')(text)


class Draft(StrictSchema):
    slug: Annotated[str, Field(max_length=70, pattern=r'^[a-z0-9]+(?:-[a-z0-9]+)*$')]
    title: Annotated[str, Field(min_length=8, max_length=120)]
    seoTitle: Annotated[str, Field(min_length=8, max_length=90)]
    description: Annotated[str, Field(min_length=45, max_length=180)]
    cover: Annotated[str, Field(max_length=200)]
    sections: Annotated[list[Section], Field(min_length=2, max_length=12)]
    products: Annotated[list[str], Field(min_length=1, max_length=6)]
    _normalize = field_validator('title', 'seoTitle', 'description', mode='before')(text)


class RevisionedDraft(StrictSchema):
    id: UUIDText | None = None
    revision: Revision
    draft: Draft


class Publication(StrictSchema):
    id: UUIDText
    revision: Revision
    action: Literal['publish', 'unpublish']


async def editor(request, *, write=False):
    account = await current_account(request)
    settings = request.app.state.settings
    if account.id not in settings.article_editors:
        raise APIError(404, 'not_found')
    if write:
        mutation(request, request.cookies.get(settings.session_cookie, ''))
    return account.id


@router.get('')
async def dashboard(request: Request):
    await editor(request)
    store = request.app.state.article_store
    return {'articles': await store.items(), 'covers': sorted(store.covers), 'products': PRODUCTS}


@router.post('')
async def save(request: Request, body: RevisionedDraft):
    actor = await editor(request, write=True)
    try:
        identifier = await request.app.state.article_store.save(body.id, body.revision, body.draft.model_dump(),
                                                                actor, int(service(request).clock()))
    except ArticleConflict:
        raise APIError(409, 'article_conflict') from None
    return {'id': identifier}


@router.post('/publish')
async def publish(request: Request, body: Publication):
    actor = await editor(request, write=True)
    try:
        await request.app.state.article_store.publish(body.id, body.revision, body.action, actor,
                                                      int(service(request).clock()))
    except ArticleConflict:
        raise APIError(409, 'article_conflict') from None
    return {'id': body.id}
