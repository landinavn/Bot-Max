"""Product proposals and technical prerequisites for future adapters."""

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from .errors import InvalidPrivacyInput
from .models import Permission, Product


class Input(StrEnum):
    OWN_PHOTO = 'own_photo'
    THIRD_PARTY_PHOTO = 'third_party_photo'
    MULTIPLE_PEOPLE = 'multiple_people'
    CHILD_PHOTO = 'child_photo'
    CHILD_DETAILS = 'child_details'
    USER_TEXT = 'user_text'
    AUDIO = 'audio'


class Stage(StrEnum):
    BEFORE_COLLECTION = 'before_collection'
    BEFORE_INGEST = 'before_ingest'
    BEFORE_PROVIDER = 'before_provider'
    BEFORE_TEXT_PROVIDER = 'before_text_provider'
    BEFORE_PAID_GENERATION = 'before_paid_generation'
    BEFORE_PAID_OPERATION = 'before_paid_operation'
    BEFORE_NEW_RETRY = 'before_new_retry'


class TechnicalCheck(StrEnum):
    SUBJECT_AND_RESOURCE_OWNERSHIP = 'subject_and_resource_ownership'
    EXACT_DOCUMENT_AND_SCOPE = 'exact_document_and_scope'
    PROVIDER_AND_PRIVATE_MEDIA_POLICY = 'provider_and_private_media_policy'
    ORDER_ENTITLEMENT_AND_FRESH_CHECK = 'order_entitlement_and_fresh_check'


PHOTOS = frozenset({Input.OWN_PHOTO, Input.THIRD_PARTY_PHOTO, Input.MULTIPLE_PEOPLE, Input.CHILD_PHOTO})
TEXT = frozenset({Input.USER_TEXT})
CHILD = frozenset({Input.CHILD_DETAILS})
AUDIO = frozenset({Input.AUDIO})


@dataclass(frozen=True)
class ProductRule:
    possible_inputs: frozenset[Input]
    external_ai_possible: bool
    private_media_blocked: bool = False


PRODUCT_RULES = MappingProxyType({
    Product.POSTCARDS: ProductRule(PHOTOS | TEXT | CHILD, True),
    Product.VISION_BOARD: ProductRule(PHOTOS | TEXT | CHILD, True),
    Product.PHOTOSESSION: ProductRule(PHOTOS | TEXT | CHILD, True),
    Product.SONG: ProductRule(TEXT | CHILD, True),
    Product.MUSICAL_CARD: ProductRule(PHOTOS | TEXT | CHILD | AUDIO, True),
    Product.ANIMATION: ProductRule(PHOTOS | TEXT, True, True),
    Product.CARTOON: ProductRule(PHOTOS | TEXT | CHILD | AUDIO, True, True),
    Product.DED_MOROZ: ProductRule(PHOTOS | TEXT | CHILD | AUDIO, True, True),
    Product.MULTSTUDIO: ProductRule(PHOTOS | TEXT | CHILD | AUDIO, True, True),
    Product.CUSTOM_ORDER: ProductRule(PHOTOS | TEXT | CHILD | AUDIO, True),
})


@dataclass(frozen=True)
class Requirements:
    technical: frozenset[TechnicalCheck]
    proposed: frozenset[Permission]
    legally_approved: frozenset[Permission]
    private_media_blocked: bool


def required_permissions(
    product: Product, inputs: frozenset[Input], stage: Stage, *, external_ai: bool = False,
) -> Requirements:
    if (not isinstance(product, Product) or not isinstance(stage, Stage)
            or not isinstance(inputs, frozenset) or any(not isinstance(item, Input) for item in inputs)
            or type(external_ai) is not bool):
        raise InvalidPrivacyInput('Invalid product requirements request.')
    rule = PRODUCT_RULES[product]
    if not inputs <= rule.possible_inputs or (external_ai and not rule.external_ai_possible):
        raise InvalidPrivacyInput('Input is outside the product matrix.')
    technical = {TechnicalCheck.SUBJECT_AND_RESOURCE_OWNERSHIP, TechnicalCheck.EXACT_DOCUMENT_AND_SCOPE}
    proposed = set()
    if inputs or external_ai:
        proposed.add(Permission.PERSONAL_DATA)
    if inputs & PHOTOS:
        proposed.add(Permission.PHOTO)
    if inputs & {Input.THIRD_PARTY_PHOTO, Input.MULTIPLE_PEOPLE}:
        proposed.add(Permission.THIRD_PARTY_PHOTO)
    if inputs & {Input.CHILD_PHOTO, Input.CHILD_DETAILS}:
        proposed.add(Permission.CHILD_REPRESENTATIVE)
    if external_ai or stage is not Stage.BEFORE_COLLECTION:
        technical.add(TechnicalCheck.PROVIDER_AND_PRIVATE_MEDIA_POLICY)
    if stage in (Stage.BEFORE_PAID_GENERATION, Stage.BEFORE_PAID_OPERATION):
        technical.add(TechnicalCheck.ORDER_ENTITLEMENT_AND_FRESH_CHECK)
        proposed.add(Permission.TERMS)
    return Requirements(frozenset(technical), frozenset(proposed), frozenset(), rule.private_media_blocked)
