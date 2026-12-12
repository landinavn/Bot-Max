"""Server-side offers derived from the same tariff tables used by MAX."""

from dataclasses import dataclass

import black_friday as friday
import database


@dataclass(frozen=True)
class ServiceOffer:
    product: str
    code: str
    kind: str
    credits: int
    amount_kopecks: int
    name: str
    version: str
    currency: str = 'RUB'

    @property
    def products(self):
        return (self.product,)

    @property
    def sku(self):
        return f'{self.version}-{self.product}-{self.code}'


SERVICE_RIGHTS = {
    'photosession': 'photo_frame', 'song_short': 'audio_order', 'song_full': 'audio_order',
    'animation': 'animation', 'mother': 'cartoon_order', 'mother_bday': 'cartoon_order',
    'cartoon_short': 'cartoon_order', 'cartoon_long': 'cartoon_order',
    'ded_single': 'ded_moroz_order', 'ded_family': 'ded_moroz_order',
    'multstudio': 'assisted_order', 'custom_order': 'assisted_order',
}

FULFILLMENT_PRODUCTS = {
    'photosession': 'photosession', 'animation': 'animation',
    'mother': 'cartoon', 'mother_bday': 'cartoon', 'cartoon_short': 'cartoon', 'cartoon_long': 'cartoon',
    'ded_single': 'ded_moroz', 'ded_family': 'ded_moroz',
    'multstudio': 'multstudio', 'custom_order': 'custom_order',
}
QUOTED_PRODUCTS = {'multstudio': 'Мультстудия', 'custom_order': 'Индивидуальный заказ'}
FULFILLMENT_CATEGORIES = {'photosession': 'photosessions', 'animation': 'animation', 'cartoon': 'cartoons',
                          'ded_moroz': 'ded-moroz', 'multstudio': 'multstudio', 'custom_order': 'custom-order'}


def _base_offers(now):
    from ded_moroz_sales import FAMILY_PRODUCT, PRODUCT, family_price_at, price_at

    for code, (amount, name) in database.PHOTO_TARIFFS.items():
        yield 'photosession', str(code), database.PHOTO_PACKAGE_SIZES[code], amount, name
    for code, product in (('fun', 'song_short'), ('gift', 'song_full')):
        amount, name = database.AUDIO_TARIFFS[code]
        yield product, code, 1, amount, name
    for code, (amount, count, name) in database.ANIMATION_TARIFFS.items():
        if code != 'intro':
            yield 'animation', code, count, amount, name
    for code, (amount, name) in database.CARTOON_TARIFFS.items():
        product = code if code in ('mother', 'mother_bday') else f'cartoon_{code}'
        yield product, code, 1, amount, name
    for product, amount, name in (
        ('ded_single', price_at(now), PRODUCT),
        ('ded_family', family_price_at(now), FAMILY_PRODUCT),
    ):
        if amount is not None:
            yield product, product, 1, amount, name


def service_offers(now, *, prefix):
    return {
        (product, code): ServiceOffer(
            product, code, SERVICE_RIGHTS[product], count,
            friday.discount(amount) if friday.active(now) else amount, name, f'{prefix}-service-1',
        )
        for product, code, count, amount, name in _base_offers(now)
    }
