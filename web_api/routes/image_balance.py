"""Authenticated authoritative balance independently of the Web sales switch."""

from fastapi import APIRouter, Request
from pydantic import Field

from payment_receipts.guard import PaymentAuthorizationError
from payment_receipts.errors import RegistryUnavailable
from web_api.dependencies import current_account
from web_api.schemas import StrictSchema
from web_api.security import APIError

router = APIRouter(prefix='/api/v1/account', tags=['account'])


class ImageBalance(StrictSchema):
    unlimited: bool = False
    available: int = Field(ge=0)


@router.get('/image-balance', response_model=ImageBalance)
async def image_balance(request: Request):
    owner = await current_account(request)
    commerce = getattr(request.app.state, 'commerce', None)
    if request.app.state.settings.working_commerce and commerce and await commerce.unlimited_owner(owner.id):
        return ImageBalance(available=0, unlimited=True)
    try:
        available = await request.app.state.image_wallet.get_available(owner.id, 'image_credit', 'postcard')
    except (PaymentAuthorizationError, RegistryUnavailable):
        raise APIError(503, 'image_balance_unavailable') from None
    return ImageBalance(available=available)
