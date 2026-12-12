"""Use the MAX holiday photo catalogue and image client from the paid Web queue."""

import asyncio

import image_service
from commercial_catalog import QUOTED_PRODUCTS
from handlers import PHOTO_NY_ALL_TEMPLATES
from photosession_plan import frame_style

from .fulfillment import CompletedMediaJob, RejectedMediaJob, choices, slot_key
from .max_images import _finish, _verified_bytes
from .provider_scope import generation_scope
from .upload_storage import thread_call


class MaxPhotoFulfillment:
    def __init__(self, config):
        if (not config.image_api_key or not config.image_model or not config.private_media_storage_verified
                or config.private_media_read_only):
            raise ValueError('Photo generation requires the MAX image client and verified private storage')
        self.config = config
        self.capacity = asyncio.Semaphore(1)

    def manual(self, product):
        return product in QUOTED_PRODUCTS

    def offer_enabled(self, offer):
        return offer.product == 'photosession' and int(offer.code) in image_service.NY_PHOTOSESSION_PROMPTS_BY_TARIFF

    def themes(self, product, *, offer=None):
        if product in QUOTED_PRODUCTS:
            return choices(product)
        if product != 'photosession':
            return {}
        templates = image_service.NY_PHOTOSESSION_PROMPTS_BY_TARIFF
        available = templates.get(int(offer), {}) if offer is not None else set().union(*templates.values())
        return {key:label for key,(label,template) in PHOTO_NY_ALL_TEMPLATES.items() if template in available}

    async def submit(self, row, slot, assets, *, authorize, earlier_frame):
        if row['product'] != 'photosession' or row['theme'] not in self.themes('photosession', offer=row['offer']):
            raise RejectedMediaJob('The selected photo offer is unavailable')
        _, template = PHOTO_NY_ALL_TEMPLATES[row['theme']]
        prompts = image_service.NY_PHOTOSESSION_PROMPTS_BY_TARIFF[int(row['offer'])][template]
        if not 1 <= slot <= len(prompts) or len(assets) != 1:
            raise RejectedMediaJob('Photo source or slot does not match the offer')
        references, options = frame_style(template, slot - 1)
        size = options.pop('image_size', '1024x1536')
        prompt = image_service.photosession_frame_prompt(prompts[slot-1], len(references), **options)

        async with self.capacity:
            prior = [await earlier_frame(index + 1) for index in references]
            materials = tuple([await thread_call(_verified_bytes, asset) for asset in (assets[0], *prior)])
            try:
                with generation_scope(self.config, row['owner'], row['id'], slot_key(row['id'], slot), 'photosession'):
                    images = await image_service._generate_image_bytes(None, 'Фотосессия', self.config,
                        prompt_override=prompt, identity_images=materials, image_size=size, authorize=authorize)
            except (image_service.ImageModerationError, image_service.UnsupportedPhotoFormatError) as error:
                raise RejectedMediaJob('Photo provider rejected the request') from error
            data = await thread_call(_finish, images[0], None, None, size=tuple(map(int, size.split('x'))))
            return CompletedMediaJob(data)

    async def poll(self, row, slot, task):
        raise ValueError('The photosession returns a complete image in its original request')
