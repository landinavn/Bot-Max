"""Use the MAX image generator with verified, local Web inputs."""

import asyncio
import hashlib
from io import BytesIO
import unicodedata

from PIL import Image

import image_service
from config import POSTCARD_TEMPLATES
from newyear_cards import CardGroup, MAX_REFERENCES, TEMPLATES, build_prompt as newyear_prompt, load_style_reference
from postcard_caption import render_artwork
from postcard_seasonal import CALENDAR_TEMPLATE, SEASONAL_SCENES, caption_prompt, seasonal_catalog, seasonal_portrait
from postcard_design import EVENTS, STYLES, SUBJECTS, TEMPLATE_GROUPS, build_prompt
from web_api.security import APIError
from .provider import ProviderFailure
from .provider_scope import generation_scope
from .render import VISION
from .upload_storage import NORMAL_LIMIT, read_checked, thread_call

OUTPUT_LIMIT = 2 * 1024**2
# The original art files approved by install_newyear_references.py.
REFERENCE_SHA256 = {
    'stage_stars': '1bad4cb9a1cb27380bcfeaf387ef9fb930124eb5e6e139a1842d4bd87d0e079d',
    'luxury_tree': '4db9b9a4193c4ece2a58575204030b5b2eeeb851a287fd296f1d5dc1236638ce',
    'grand_staircase': 'c6fae7470c49d6e090f95d3cb9780941b191e8ab92b1afbb6e47b82dd22c0d5d',
}
DIRECT_TEMPLATES = {'morning': ('mode_goodmorning',), 'mother': ('mode_mother', 'mode_mother_bday'),
                    'halloween': ('mode_halloween',), 'march': ('mode_8march',),
                    'teacher': ('mode_teacher',), 'coach': ('mode_coach',)}
TEMPLATE_OPTIONS = {**TEMPLATE_GROUPS, **{
    event: tuple((POSTCARD_TEMPLATES[key]['name'], key) for key in keys) for event, keys in DIRECT_TEMPLATES.items()
}}
WEB_EVENTS, TEMPLATE_OPTIONS = seasonal_catalog(EVENTS, TEMPLATE_OPTIONS)
ROLE_TEMPLATES = frozenset({'mode_teacher', 'mode_coach'})


def builder_catalog():
    return dict(events=WEB_EVENTS, styles=STYLES, subjects=SUBJECTS, templates=TEMPLATE_OPTIONS,
                max_people=MAX_REFERENCES, max_photos=MAX_REFERENCES)


def _template(event, template):
    return template in {name for _, name in TEMPLATE_OPTIONS.get(event, ())}


def _bounded(value, limit):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= limit
            or any(char != '\n' and unicodedata.category(char).startswith('C') for char in value)):
        raise APIError(422, 'invalid_card_design')
    return value.strip()


def card_design(event, *, has_photo, template=None, occasion=None, subject=None, style=None, details=None,
                subject_custom=None, theme_info=None):
    if not isinstance(event, str) or event not in WEB_EVENTS:
        raise APIError(422, 'invalid_card_design')
    if template is not None:
        if not isinstance(template, str) or not _template(event, template):
            raise APIError(422, 'invalid_card_design')
        if template in SEASONAL_SCENES:
            return SEASONAL_SCENES[template]
        if template.startswith('ny_'):
            return None
        if template in DIRECT_TEMPLATES.get(event, ()):
            info = _bounded(theme_info, image_service.MAX_THEME_INFO_LENGTH) if template in ROLE_TEMPLATES else None
            return image_service.postcard_prompt(template, theme_info=info)
        return build_prompt({'template': template, 'photo': has_photo})
    if not isinstance(subject, str) or subject not in SUBJECTS or not isinstance(style, str) or style not in STYLES:
        raise APIError(422, 'invalid_card_design')
    return build_prompt(dict(event_name=_bounded(occasion, 100) if event == 'custom' else WEB_EVENTS[event],
                             subject=subject, style=style, details=_bounded(details, 2000), photo=has_photo,
                             **({'subject_custom': _bounded(subject_custom, 120)}
                                if subject == 'custom' and subject_custom is not None else {})))


def design_title(design):
    template = design.get('template')
    return next((title for title, key in TEMPLATE_OPTIONS.get(design['event'], ()) if key == template),
                WEB_EVENTS[design['event']])


def _verified_bytes(asset):
    if asset.kind != 'image' or not 0 < asset.size <= NORMAL_LIMIT or not asset.sha256:
        raise APIError(409, 'material_unavailable')
    with read_checked(asset.path, asset.version) as file:
        data = file.read(NORMAL_LIMIT + 1)
    if len(data) != asset.size or hashlib.sha256(data).hexdigest() != asset.sha256:
        raise APIError(409, 'material_unavailable')
    return data


def _finish(png, text, mode, *, template=None, size=(1024, 1536)):
    if len(png) > 8 * 1024**2:
        raise ValueError('Provider image is too large')
    with Image.open(BytesIO(png), formats=['PNG']) as source:
        if source.size != size or getattr(source, 'n_frames', 1) != 1:
            raise ValueError('Unexpected provider image size')
        source.verify()
    if mode == 'newyear_card':
        png = image_service._crop_newyear_card(png)
    qualities = (100, 95, 92, 88, 78, 68) if mode == 'newyear_card' else (88, 78, 68)
    with Image.open(BytesIO(png), formats=['PNG']) as source:
        palette = template or mode
        image = render_artwork(source, text, palette) if text or palette == CALENDAR_TEMPLATE else source
        if mode == 'newyear_card':
            result = BytesIO()
            image.save(result, format='WEBP', lossless=True, method=4)
            if 0 < result.tell() <= OUTPUT_LIMIT:
                return result.getvalue()
        for quality in qualities:
            result = BytesIO()
            image.save(result, format='WEBP', quality=quality, method=4)
            if 0 < result.tell() <= OUTPUT_LIMIT:
                return result.getvalue()
    raise ValueError('Provider image cannot fit the result limit')


def _limit_failure(error):
    category = error.generation_category
    confirmed = category in {'provider_billing', 'provider_quota', 'provider_rate_confirmed'}
    code = category if category in {'provider_billing', 'provider_quota'} else 'provider_rate_limit'
    return ProviderFailure(code, definitive=confirmed)


class MaxImageProvider:
    def __init__(self, config):
        if not config.private_media_storage_verified or config.private_media_read_only:
            raise ValueError('Web image generation requires reviewed writable PrivateMedia')
        self.config = config
        self.cpu = asyncio.Semaphore(1)

    async def correct_editor(self, text, *, owner, order, operation, authorize):
        try:
            with generation_scope(self.config, owner, order, operation.key, 'postcards'):
                return await image_service.fix_text_with_ai(text, config=self.config, authorize=authorize)
        except image_service.GenerationLimitError as error:
            raise _limit_failure(error) from None
        except image_service.ImageModerationError:
            raise ProviderFailure('provider_moderation', definitive=True) from None

    async def generate_editor(self, theme, photo, text, *, owner, order, operation, authorize):
        if theme != 'winter':
            raise ProviderFailure('provider_configuration', definitive=True)
        return await self._editor_image(owner, order, operation, 'postcards', photo,
                                        caption_prompt(image_service.postcard_prompt('mode_ny'), text, 'mode_ny'),
                                        text, 'mode_ny', authorize)

    async def generate_vision(self, category, photo, text, *, owner, order, operation, authorize):
        if category not in VISION:
            raise ProviderFailure('provider_configuration', definitive=True)
        prompt = image_service.vision_board_prompt(VISION[category] + ': ' + text)
        return await self._editor_image(owner, order, operation, 'vision_board', photo, prompt, None, None, authorize)

    async def _editor_image(self, owner, order, operation, product, photo, prompt, text, mode, authorize):
        return await self._editor_call(self._generate, owner, order, operation.key, product,
                                       (photo,), prompt, text, mode, authorize)

    async def generate_builder(self, design, photos, text, *, owner, order, operation, authorize):
        options = {'people': 1, 'age': 'adult_or_mixed', **design}
        options.pop('photos', None)
        return await self._editor_call(self.card, owner, order, operation.key, sources=photos,
                                       greeting=text, authorize=authorize, **options)

    @staticmethod
    async def _editor_call(call, *args, **kwargs):
        try:
            return await call(*args, **kwargs)
        except image_service.ImageModerationError:
            raise ProviderFailure('provider_moderation', definitive=True) from None
        except image_service.UnsupportedPhotoFormatError:
            raise ProviderFailure('provider_rejected', definitive=True) from None
        except image_service.GenerationNotConfigured:
            raise ProviderFailure('provider_configuration', definitive=True) from None
        except image_service.GenerationLimitError as error:
            raise _limit_failure(error) from None
        except image_service.GenerationTimeoutError:
            raise ProviderFailure('provider_timeout') from None

    async def card(self, owner, order, operation, *, event, sources, people, age, greeting, authorize,
                   template=None, occasion=None, subject=None, style=None, details=None, subject_custom=None,
                   theme_info=None):
        group = CardGroup(people, age)
        if len(sources) > MAX_REFERENCES or len(sources) > people:
            raise APIError(422, 'invalid_card_design')
        if greeting is not None:
            image_service.validate_card_text(greeting)
        prompt = card_design(event, has_photo=bool(sources), template=template, occasion=occasion,
                             subject=subject, style=style, details=details, subject_custom=subject_custom, theme_info=theme_info)
        mode = template if template in DIRECT_TEMPLATES.get(event, ()) else 'postcard_builder'
        reference = None
        if prompt is None:
            if not sources:
                raise APIError(422, 'photo_required')
            name = template[3:]
            try:
                reference = await thread_call(load_style_reference, name)
            except FileNotFoundError:
                raise APIError(503, 'newyear_reference_unavailable') from None
            if reference is None or hashlib.sha256(reference).hexdigest() != REFERENCE_SHA256[name]:
                raise APIError(503, 'newyear_reference_unavailable')
            await thread_call(image_service._validate_newyear_style_reference, reference)
            prompt = caption_prompt(newyear_prompt(name, group, len(sources), has_style_reference=True),
                                    greeting, template, reference_zone=TEMPLATES[name].text_zone)
            mode = 'newyear_card'
        elif template in SEASONAL_SCENES:
            prompt = seasonal_portrait(template, group)
        elif sources and people > 1:
            prompt += f' Show exactly {people} distinct participants from the supplied references. {group.composition}'
        if mode != 'newyear_card':
            prompt = image_service.finish_builder_prompt(caption_prompt(prompt, greeting, template),
                                                         has_photo=bool(sources))
        return await self._generate(owner, order, operation, 'postcards', sources, prompt, greeting, mode,
                                    authorize, reference=reference, template=template)

    async def vision(self, owner, order, operation, *, source, wish, authorize):
        wish = _bounded(wish, 2000)
        return await self._generate(owner, order, operation, 'vision_board', (source,),
                                    image_service.vision_board_prompt(wish), None, None, authorize)

    async def _generate(self, owner, order, operation, product, sources, prompt, text, mode, authorize,
                        reference=None, template=None):
        async with self.cpu:
            if not await authorize():
                raise APIError(409, 'generation_not_authorized')
            source_bytes = tuple([await thread_call(_verified_bytes, item) for item in sources])
            with generation_scope(self.config, owner, order, operation, product):
                images = await image_service._generate_image_bytes(
                    None, 'Открытка', self.config, prompt_override=prompt, identity_images=source_bytes or None,
                    local_style_reference=reference, authorize=authorize,
                )
            return await thread_call(_finish, images[0], text, mode, template=template)
