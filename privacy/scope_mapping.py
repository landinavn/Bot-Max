"""Derive privacy-only scope IDs from authorized database rows, never request data."""

from enum import StrEnum
from hmac import digest
import json
import re
from uuid import UUID

from .errors import InvalidPrivacyInput
from .models import Product, Scope, ScopeKind, Subject


class OrderSource(StrEnum):
    PAYMENT = 'payment_orders'
    PHOTO = 'photo_orders'
    AUDIO = 'audio_orders'
    MUSICAL = 'musical_orders'
    CARTOON = 'cartoon_orders'
    ANIMATION = 'animation_orders'
    DED_MOROZ = 'ded_moroz_orders'
    DED_MOROZ_PAYMENT = 'ded_moroz_payments'
    STUDIO_JOB = 'cartoon_jobs'
    WEB_POSTCARD = 'web_postcards'
    WEB_VISION_BOARD = 'web_vision_board'
    WEB_FULFILLMENT = 'web_fulfillment_orders'


class MaterialSource(StrEnum):
    PRIVATE_MEDIA = 'media_objects'
    STUDIO_ASSET = 'cartoon_assets'


_HEX = r'[0-9a-f]{32}'
_NUMBER = r'[1-9][0-9]{0,19}'
_PROMO = rf'{_NUMBER}_{_NUMBER}_[A-Za-z0-9_-]{{8}}'
_RULES = {
    OrderSource.PAYMENT: (None, rf'max-{_NUMBER}-{_HEX}'),
    OrderSource.PHOTO: (Product.PHOTOSESSION, rf'photo_{_NUMBER}_{_NUMBER}|promo_photo_{_PROMO}'),
    OrderSource.AUDIO: (Product.SONG, rf'audio-{_NUMBER}-{_HEX}'),
    OrderSource.MUSICAL: (Product.MUSICAL_CARD, rf'music_{_NUMBER}_{_HEX}|promo_music_card_{_PROMO}'),
    OrderSource.CARTOON: (
        Product.CARTOON,
        rf'cartoon_{_NUMBER}_[a-z0-9_]{{1,48}}_(?:{_NUMBER}|{_HEX})|promo_cartoon_{_PROMO}',
    ),
    OrderSource.ANIMATION: (
        Product.ANIMATION, rf'animate_{_NUMBER}_[A-Za-z0-9_-]{{16}}|animate_bonus_{_NUMBER}_{_HEX}',
    ),
    OrderSource.DED_MOROZ: (Product.DED_MOROZ, _HEX),
    OrderSource.DED_MOROZ_PAYMENT: (Product.DED_MOROZ, rf'dm_{_HEX}'),
    OrderSource.STUDIO_JOB: (Product.MULTSTUDIO, _HEX),
    OrderSource.WEB_POSTCARD: (Product.POSTCARDS, _HEX),
    OrderSource.WEB_VISION_BOARD: (Product.VISION_BOARD, _HEX),
    OrderSource.WEB_FULFILLMENT: (None, _HEX),
}


class ScopeMapper:
    """Pure mapping. Its caller must first authorize owner, order and material membership."""

    def __init__(self, key: bytes):
        if not isinstance(key, bytes) or len(key) < 32:
            raise InvalidPrivacyInput('Privacy scope mapping requires a dedicated key.')
        self._key = key

    def order(self, subject: Subject, product: Product, source: OrderSource, stored_id: str) -> Scope:
        if not isinstance(subject, Subject) or not isinstance(source, OrderSource) or not isinstance(product, Product):
            raise InvalidPrivacyInput('Invalid authorized order reference.')
        expected, pattern = _RULES[source]
        if ((expected is not None and product is not expected)
                or not isinstance(stored_id, str) or len(stored_id) > 128 or not re.fullmatch(pattern, stored_id)):
            raise InvalidPrivacyInput('Unsupported stored order identifier.')
        identifier = self._identifier('order', subject.namespace, subject.identifier, product, source, stored_id)
        return Scope(ScopeKind.ORDER, product, identifier)

    def material(self, subject: Subject, order: Scope, source: MaterialSource, stored_id: str) -> Scope:
        if (not isinstance(subject, Subject) or not isinstance(order, Scope) or order.kind is not ScopeKind.ORDER
                or not isinstance(source, MaterialSource)
                or (source is MaterialSource.STUDIO_ASSET and order.product is not Product.MULTSTUDIO)
                or not isinstance(stored_id, str) or not re.fullmatch(_HEX, stored_id)):
            raise InvalidPrivacyInput('Invalid authorized material reference.')
        identifier = self._identifier('material', subject.namespace, subject.identifier, order.product,
                                      order.order_id, source, stored_id)
        return Scope(ScopeKind.MATERIAL, order.product, order.order_id, identifier)

    def _identifier(self, *fields: str) -> str:
        encoded = json.dumps(('privacy-scope-v1', *fields), separators=(',', ':')).encode('ascii')
        value = int.from_bytes(digest(self._key, encoded, 'sha256')[:16])
        # RFC 9562 custom UUID version 8 and standard variant.
        value = (value & ~(0xf << 76) & ~(0x3 << 62)) | (8 << 76) | (2 << 62)
        return str(UUID(int=value))
