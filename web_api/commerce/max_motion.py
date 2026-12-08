"""Private, explicitly approved Kling source transfer for paid Web animation."""

from io import BytesIO
from pathlib import Path
import re
from urllib.parse import urlsplit

import httpx
from PIL import Image

from media_scratch import temporary_media
from media_service import _download
from private_media import PrivateMedia, is_signed_url
from video_service import (PHOTO_ANIMATION_PROMPT, REQUEST_TIMEOUT, VideoTaskFailed, _kling_payload,
                           _submit_video, poll_video_once)
from web_api.security import APIError

from .fulfillment import RejectedMediaJob, choices, slot_key
from .max_images import _verified_bytes
from .provider_scope import generation_scope
from .upload_storage import thread_call

VIDEO_LIMIT = 32 * 1024**2
SOURCE_TTL = 300
DNS_NAME = re.compile(r'(?:[a-z][a-z0-9-]*\.)+[a-z][a-z0-9-]*')
TASK = re.compile(r'[A-Za-z0-9_-]{1,150}')


def _hosts(values):
    hosts = frozenset(values)
    if not hosts or any(not isinstance(host, str) or not DNS_NAME.fullmatch(host) for host in hosts):
        raise ValueError('Specify exact approved HTTPS hosts')
    return hosts


def _check_url(value, hosts, *, signed=False):
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == 'https' and parsed.hostname in hosts and parsed.port in (None, 443)
                 and not parsed.username and not parsed.password and not parsed.fragment and bool(parsed.path))
    except (TypeError, ValueError):
        valid = False
    if not valid or (signed and not is_signed_url(value)):
        raise APIError(409, 'unverified_provider_host')


def _jpeg(asset):
    with Image.open(BytesIO(_verified_bytes(asset)), formats=['WEBP']) as source:
        target = BytesIO()
        source.convert('RGB').save(target, 'JPEG', quality=92, optimize=True)
        return target.getvalue()


class MaxMotionFulfillment:
    def __init__(self, config, *, source_hosts, download_hosts, approved, storage=None):
        if (approved is not True or not config.piapi_key or not config.private_media_storage_verified
                or config.private_media_read_only or not config.private_media_enabled):
            raise ValueError('Kling requires approved private source transfer')
        self.config = config
        self.source_hosts, self.download_hosts = _hosts(source_hosts), _hosts(download_hosts)
        self.storage = storage if storage is not None else PrivateMedia(config)
        if type(self.storage) is not PrivateMedia or self.storage.config is not config:
            raise ValueError('Use the configured private media authority')

    def offer_enabled(self, offer):
        return offer.product == 'animation'

    def themes(self, product, *, offer=None):
        return choices(product) if product == 'animation' else {}

    async def submit(self, row, slot, assets, *, authorize, earlier_frame):
        if row['product'] != 'animation' or row['theme'] != 'photo_animation' or len(assets) != 1:
            raise RejectedMediaJob('Invalid animation inputs')
        key = slot_key(row['id'], slot) + ':kling-input'
        with generation_scope(self.config, row['owner'], row['id'], key, 'animation'):
            if not await authorize():
                raise APIError(409, 'consent_required')
            from private_media import current_access

            access = current_access()
            data = await thread_call(_jpeg, assets[0])
            ref = await thread_call(self.storage.put, data, 'image/jpeg', access,
                                    operation_id=key, owner_access='order')
            ticket = await thread_call(self.storage.presign, ref, access, ttl=SOURCE_TTL)
            _check_url(ticket.url, self.source_hosts, signed=True)
            if not 0 < ticket.expires_at - int(self.storage.clock()) <= SOURCE_TTL:
                raise APIError(409, 'provider_source_expired')
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=False, trust_env=False) as client:
                if not await authorize():
                    raise APIError(409, 'consent_required')
                task = await _submit_video(client, self.config.piapi_key, _kling_payload(ticket.url, PHOTO_ANIMATION_PROMPT),
                                           redact=True)
        if not TASK.fullmatch(task):
            raise APIError(503, 'provider_response_unknown')
        return task

    async def poll(self, row, slot, task):
        if row['product'] != 'animation' or not TASK.fullmatch(task):
            raise APIError(409, 'invalid_service_result')
        key = slot_key(row['id'], slot) + ':kling-output'
        with generation_scope(self.config, row['owner'], row['id'], key, 'animation'):
            try:
                async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=False, trust_env=False) as client:
                    url = await poll_video_once(client, self.config.piapi_key, task, redact=True)
            except VideoTaskFailed:
                raise RejectedMediaJob('Kling marked the task as failed') from None
            if url is None:
                return None
            _check_url(url, self.download_hosts)
            with temporary_media(prefix='web-kling-video-') as folder:
                target = Path(folder) / 'result.mp4'
                # The CDN request uses a separate client and receives no PiAPI key.
                async with httpx.AsyncClient(timeout=35, follow_redirects=False, trust_env=False) as client:
                    await _download(client, url, target, VIDEO_LIMIT)
                data = await thread_call(target.read_bytes)
            if len(data) < 24 or data[4:8] != b'ftyp':
                raise APIError(409, 'invalid_service_result')
            return data


class MaxFulfillmentProvider:
    """Route only products backed by the adapters explicitly enabled for this cabinet."""

    def __init__(self, photos, motion):
        self.photos, self.motion = photos, motion

    def _provider(self, product):
        return self.motion if product == 'animation' else self.photos

    def manual(self, product):
        return self.photos.manual(product)

    def offer_enabled(self, offer):
        provider = self._provider(offer.product)
        return provider is not None and provider.offer_enabled(offer)

    def themes(self, product, *, offer=None):
        provider = self._provider(product)
        return provider.themes(product, offer=offer) if provider is not None else {}

    async def submit(self, row, slot, assets, *, authorize, earlier_frame):
        provider = self._provider(row['product'])
        if provider is None:
            raise RejectedMediaJob('Product adapter disabled')
        return await provider.submit(row, slot, assets, authorize=authorize, earlier_frame=earlier_frame)

    async def poll(self, row, slot, task):
        provider = self._provider(row['product'])
        if provider is None:
            raise APIError(409, 'adapter_unavailable')
        return await provider.poll(row, slot, task)
