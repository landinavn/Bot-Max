"""The fixed TEST offer. No MAX promo, duration, or price lookup is performed."""

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Package:
    code: str
    credits: int
    amount_kopecks: int
    currency: str = 'RUB'
    version: str = 'TEST-postcards-1'


PACKAGES = MappingProxyType({item.code: item for item in (
    Package('one', 1, 9900), Package('three', 3, 19900),
    Package('five', 5, 29900), Package('fifteen', 15, 79900),
)})
PRODUCTS = ('postcard', 'vision_board')
