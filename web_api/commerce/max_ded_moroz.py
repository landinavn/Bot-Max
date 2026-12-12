"""MAX's Ded Moroz voice and video adapters using only approved private Web inputs."""

from pathlib import Path
import shutil
from uuid import UUID

import httpx

from commercial_recovery import product_scope
from ded_moroz import tagged_text
from ded_moroz_family import VARIANT, labels, title_options, value
from ded_moroz_sales import MAX_SPEECH_SECONDS, MAX_VIDEO_SECONDS
from heygen import HeyGenAdapter
from heygen_tts import HeyGenTTSAdapter
from media_scratch import temporary_media
from media_service import _download, audio_duration
from multstudio.assets import Assets
from private_media import Access, Owner, PrivateMedia
from video_service import render_ded_moroz
from web_api.security import APIError

from .provider_scope import approved_hosts, check_provider_url
from .upload_storage import read_checked, thread_call

PRODUCTS = frozenset({'ded_single', 'ded_family'})
AUDIO_LIMIT = 30 * 1024**2
VIDEO_LIMIT = 32 * 1024**2


def plan(product, brief):
    children = brief['children']
    if product == 'ded_single' and len(children) == 1:
        child = children[0]
        details = dict(name=child['name'], fact1=child['facts'], fact2=brief['ded_achievement'],
                       fact3=brief['ded_quality'], task=brief['ded_task'])
    elif product == 'ded_family' and 2 <= len(children) <= 6:
        details = {'variant': VARIANT, 'children_count': len(children), 'common': brief['ded_common']}
        for index, child in enumerate(children, 1):
            fields = {'name': child['name'], 'age': str(child['age']), 'gender': child['gender'],
                      'fact': child['facts'], 'wish': child['wish']}
            details.update({f'child_{index}_{key}': entry for key, entry in fields.items()})
        details = {**{key: value(key, details[key], details) for key in labels(details)},
                   'variant': VARIANT, 'children_count': len(children)}
    else:
        raise ValueError('Invalid recipients')
    return {'details': details, 'script': tagged_text(details)}


def read_asset(asset, limit):
    if not 0 < asset.size <= limit:
        raise APIError(409, 'material_unavailable')
    from hashlib import sha256

    with read_checked(asset.path, asset.version) as source:
        data = source.read(limit + 1)
    if len(data) != asset.size or sha256(data).hexdigest() != asset.sha256:
        raise APIError(409, 'material_unavailable')
    return data


class SpeechAssets(Assets):
    def __init__(self, path, config, hosts):
        super().__init__(path, config)
        self.hosts = hosts

    async def download(self, url, suffix, limit=AUDIO_LIMIT, *, job_id=None, name=None, accept=None):
        check_provider_url(url, self.hosts)
        return await super().download(url, suffix, min(limit, AUDIO_LIMIT), job_id=job_id, name=name, accept=accept)


class MaxDedMorozProvider:
    def __init__(self, config, settings, *, source_hosts, audio_hosts, video_hosts, storage=None, client=None):
        if not (settings.heygen_key and settings.avatar_id and config.private_media_storage_verified
                and config.private_media_enabled and not config.private_media_read_only):
            raise ValueError('Review the HeyGen workspace, avatar and private storage before enabling Ded Moroz')
        if (not isinstance(settings.examples, Path) or not settings.examples.is_absolute()
                or settings.examples.resolve() != settings.examples or not all(path.is_file() for path in settings.files())
                or not all(shutil.which(executable) for executable in ('ffmpeg','ffprobe'))):
            raise ValueError('Prepare the approved Ded Moroz example tracks and FFmpeg before accepting orders')
        self.config, self.settings = config, settings
        self.source_hosts, self.audio_hosts, self.video_hosts = map(approved_hosts, (source_hosts, audio_hosts, video_hosts))
        self.storage = storage if storage is not None else PrivateMedia(config)
        if type(self.storage) is not PrivateMedia or self.storage.config is not config:
            raise ValueError('Use the configured private media authority')
        self.client = client if client is not None else HeyGenAdapter(settings.heygen_key)
        self.client.identifier(settings.avatar_id)
        HeyGenTTSAdapter.identifier(settings.voice_id)
        HeyGenTTSAdapter.model_name(settings.tts_model)
        HeyGenTTSAdapter.delivery_settings(settings.speech_speed, settings.echo_delay_ms, settings.echo_decay,
                                          settings.pitch_semitones)

    async def speech(self, row, take, script, authorize):
        if not await authorize():
            raise APIError(409, 'consent_required')
        settings = self.settings
        with temporary_media(prefix='web-ded-speech-') as folder, product_scope('ded_moroz'):
            assets = SpeechAssets(folder, self.config, self.audio_hosts)
            tts = HeyGenTTSAdapter(settings.heygen_key, settings.voice_id, assets, model=settings.tts_model,
                speed=settings.speech_speed, echo_delay_ms=settings.echo_delay_ms, echo_decay=settings.echo_decay,
                pitch_semitones=settings.pitch_semitones, transport=self.client.transport)
            saved = await tts.generate_speech(script, job_id=UUID(row['id']).hex, version=take, authorize=authorize)
            path = assets.path(saved)
            if not 0 < path.stat().st_size <= AUDIO_LIMIT:
                raise APIError(409, 'invalid_service_result')
            return await thread_call(path.read_bytes)

    async def start_video(self, row, take, attempt, asset, authorize):
        if not await authorize():
            raise APIError(409, 'consent_required')
        if await audio_duration(asset.path) > MAX_SPEECH_SECONDS:
            raise APIError(409, 'ded_speech_too_long')
        owner = Owner('account', row['owner'])
        access = Access(owner, role='service', order_id=row['id'], entitlements=frozenset({row['id']}),
                        private_required=True)
        key = f"web-ded-moroz:{row['id']}:voice:{take}"
        if not await authorize():
            raise APIError(409, 'consent_required')
        reference = await thread_call(self.storage.put, await thread_call(read_asset, asset, AUDIO_LIMIT),
                                      'audio/mpeg', access, operation_id=key, owner_access='order')
        return await self.client.create_video_from_private_audio(self.settings.avatar_id, self.storage,
            reference, access, key + f':{attempt}', hosts=self.source_hosts, authorize=authorize)

    async def poll_video(self, task, approved, audio, photo):
        status = await self.client.video_status(task)
        if status.get('status') == 'failed':
            from .fulfillment import RejectedMediaJob

            raise RejectedMediaJob('HeyGen rejected approved video')
        if status.get('status') != 'completed':
            return None
        url = status.get('video_url')
        check_provider_url(url, self.video_hosts)
        with temporary_media(prefix='web-ded-render-') as folder:
            root = Path(folder)
            raw, final, speech = root / 'heygen.mp4', root / 'greeting.mp4', root / 'speech.mp3'
            await thread_call(speech.write_bytes, await thread_call(read_asset, audio, AUDIO_LIMIT))
            details = approved['details']
            name, options = title_options(details) if details.get('variant') == VARIANT else (details['name'], {})
            image = None
            if photo is not None:
                image = root / 'child.webp'
                await thread_call(image.write_bytes, await thread_call(read_asset, photo, 2 * 1024**2))
            async with httpx.AsyncClient(timeout=45, follow_redirects=False, trust_env=False) as client:
                await _download(client, url, raw, 128 * 1024**2)
            await render_ded_moroz(raw, image, speech, self.settings.examples, final, name, **options)
            if final.stat().st_size > VIDEO_LIMIT:
                from ded_moroz_customer import compact_video

                compact = root / 'compact.mp4'
                await compact_video(final, compact)
                final = compact
            if not 0 < final.stat().st_size <= VIDEO_LIMIT or await audio_duration(final) > MAX_VIDEO_SECONDS:
                raise APIError(409, 'invalid_service_result')
            return await thread_call(final.read_bytes)
