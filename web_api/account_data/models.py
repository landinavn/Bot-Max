from typing import Literal
from uuid import UUID

from pydantic import Field
from web_api.schemas import StrictSchema


Product = Literal['postcards', 'vision-board', 'photosessions', 'songs', 'musical-postcards',
                  'animation', 'cartoons', 'ded-moroz', 'custom', 'multstudio', 'custom-order']
OrderState = Literal['awaiting_payment', 'paid', 'queued', 'running', 'ready', 'delivered',
                     'needs_review', 'cancelled', 'failed']
WorkState = Literal['processing', 'ready', 'error', 'recovery', 'unavailable']
WorkKind = Literal['image', 'audio', 'video']
Unit = Literal['image_credit', 'photo_frame', 'animation', 'audio_order', 'musical_order',
               'cartoon_order', 'ded_moroz_order', 'assisted_order']
Bucket = Literal['paid', 'trial', 'promo', 'bonus', 'compensation', 'mixed']
RightState = Literal['available', 'held', 'expired', 'exhausted', 'needs_review', 'reference_only']


class OrderView(StrictSchema):
    id: UUID
    product: Product
    title: str = Field(min_length=1, max_length=100)
    state: OrderState
    created_at: str | None
    resume_service: bool = False
    resume_fulfillment: bool = False
    resume_image: bool = False


class WorkView(StrictSchema):
    id: UUID
    order_id: UUID
    type: Product
    title: str = Field(min_length=1, max_length=100)
    kind: WorkKind
    state: WorkState
    created_at: str | None
    # The browser constructs the relative authenticated route from the opaque work ID.
    content_available: bool
    available_until: int | None = None


class OrderPage(StrictSchema):
    items: list[OrderView]
    next_cursor: str | None


class WorkPage(StrictSchema):
    items: list[WorkView]
    next_cursor: str | None
    history: Literal['verified_only'] = 'verified_only'


class RightView(StrictSchema):
    unit: Unit
    source: Bucket
    products: list[Product]
    available: int | None = Field(ge=0)
    reserved: int | None = Field(ge=0)
    state: RightState


class MaxReference(StrictSchema):
    rights: list[RightView]
    trial_granted: bool


class EntitlementView(StrictSchema):
    rights: list[RightView]
    max_reference: MaxReference | None
    shared_images: int | None = Field(default=None, ge=0)


class Overview(StrictSchema):
    orders: list[OrderView]
    works: list[WorkView]
    entitlements: EntitlementView
    history: Literal['verified_only'] = 'verified_only'
