"""HeyGen v3: one explicit mutation; durable IDs are owned by ded_moroz."""
from safe_logging import get_logger
import logging
import re
from urllib.parse import quote

import httpx

from multstudio.assets import https_url


logger = get_logger(__name__)


class HeyGenError(RuntimeError):
    def __init__(self,message,*,status_code=None):
        super().__init__(message)
        self.status_code=status_code


class HeyGenAdapter:
    BASE = 'https://api.heygen.com'

    def __init__(self, key, transport=None, *, voice_id=None, model="heygen-voice-1"):
        self.key, self.transport = key, transport
        self.voice_id,self.model = voice_id,model

    async def request(self, method, path, *, payload=None, idempotency=None, timeout=60):
        if not self.key:
            raise ValueError('Задайте HEYGEN_API_KEY.')
        headers = {'X-Api-Key': self.key}
        if idempotency: headers['Idempotency-Key'] = idempotency
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False,
                                     transport=self.transport) as client:
            response = await client.request(method, self.BASE+path, headers=headers, json=payload)
        if response.status_code not in (200,201,202):
            if method.upper() == 'POST' and path == '/v3/models/audio/tts' and response.status_code == 400:
                logger.event('api_error', level=logging.ERROR, product='ded_moroz', http_status=response.status_code)
            # Keep the exception generic; provider diagnostics stay in the server log.
            raise HeyGenError(f'HeyGen HTTP {response.status_code}. Проверьте задание перед новым платным запросом.',status_code=response.status_code)
        result=response.json()
        data=result.get('data',result)
        if not isinstance(data,dict) or result.get('error'):
            raise HeyGenError('HeyGen вернул некорректный ответ.')
        return data

    @staticmethod
    def identifier(value):
        if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}',value):
            raise HeyGenError('HeyGen не вернул корректный ID.')
        return value

    def speech_payload(self,text):
        if not isinstance(text,str) or not text.strip() or len(text)>10000:
            raise ValueError('Введите текст озвучки от 1 до 10000 символов.')
        if not self.voice_id:raise ValueError('Задайте DED_MOROZ_HEYGEN_VOICE_ID.')
        return {'model':self.model,'voice_id':self.identifier(self.voice_id),
                'text':text,'language':'ru',
                'output_format':{'encoding':'mp3','sample_rate_hertz':44100,'bitrate_bps':192000}}

    async def generate_speech(self, text: str) -> str:
        from private_media import mutation_policy
        mutation_policy()
        """One synchronous speech POST; Instant voices use tags, not speed/pitch controls."""
        data=await self.request('POST','/v3/models/audio/tts',payload=self.speech_payload(text),timeout=180)
        url = data.get('audio_url')
        if not isinstance(url, str) or not url:
            raise HeyGenError('HeyGen не вернул ссылку на озвучку.')
        https_url(url)
        return url

    async def create_avatar(self, url, key):
        from legacy_media import vendor_input
        url = await vendor_input(url, 'heygen-avatar')
        https_url(url)
        data=await self.request('POST','/v3/avatars',payload={
            'type':'photo','name':'Ded Moroz','file':{'type':'url','url':url}},idempotency=key)
        look=data.get('avatar_item') or {}
        group=data.get('avatar_group') or {}
        return dict(look_id=self.identifier(look.get('id') or data.get('look_id') or data.get('avatar_id')),
                    group_id=group.get('id'))

    async def avatar_status(self, look_id):
        data=await self.request('GET','/v3/avatars/looks/'+quote(self.identifier(look_id),safe=''))
        return data.get('avatar_item',data)

    async def create_video(self, avatar_id, audio_url, key):
        from legacy_media import vendor_input
        audio_url = await vendor_input(audio_url, 'heygen-video')
        return await self._video_with_audio_url(avatar_id, audio_url, key)

    async def create_video_from_private_audio(self, avatar_id, store, reference, access, key, *, hosts,
                                              authorize, ttl=300):
        import asyncio
        from urllib.parse import urlsplit

        from commercial_recovery import require
        from emergency_hold import require_operations_open
        from private_media import Access, PrivateMedia, is_signed_url
        from service_recovery import enabled as selective_recovery

        require_operations_open()
        require('ded_moroz')
        if (selective_recovery() or type(store) is not PrivateMedia or type(access) is not Access
                or access.role != 'service' or access.owner is None or access.owner.namespace != 'account'
                or not access.private_required or not access.order_id
                or not 1 <= ttl <= 300 or not await authorize()):
            raise HeyGenError('Private audio transfer is unavailable.')
        metadata = await asyncio.to_thread(store.stat, reference, access)
        if metadata['content_type'] != 'audio/mpeg':
            raise HeyGenError('Only approved MP3 speech can be submitted.')
        signed = await asyncio.to_thread(store.presign, reference, access, ttl=ttl)
        parsed = urlsplit(signed.url)
        if (parsed.scheme != 'https' or parsed.hostname not in hosts or parsed.port not in (443, None)
                or parsed.username or parsed.password or parsed.fragment or not parsed.path
                or not 0 < signed.expires_at - int(store.clock()) <= ttl or not is_signed_url(signed.url)
                or not await authorize()):
            raise HeyGenError('Private audio transfer is unavailable.')
        return await self._video_with_audio_url(avatar_id, signed.url, key)

    async def _video_with_audio_url(self, avatar_id, audio_url, key):
        https_url(audio_url)
        data=await self.request('POST','/v3/videos',payload={
            'type':'avatar','avatar_id':self.identifier(avatar_id),'audio_url':audio_url,
            'aspect_ratio':'16:9','resolution':'1080p','engine':{'type':'avatar_iv'},
            'expressiveness':'medium'},idempotency=key)
        return self.identifier(data.get('video_id') or data.get('id'))

    async def video_status(self, video_id):
        data=await self.request('GET','/v3/videos/'+quote(self.identifier(video_id),safe=''))
        if data.get('status')=='completed':https_url(data.get('video_url',''))
        return data
