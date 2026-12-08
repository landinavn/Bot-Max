"""Use the MAX song prompts, TTAPI transport and job polling for Web workflows."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

import audio_service
from media_scratch import temporary_media
from media_service import _download
from personal_song import build_request
from web_api.security import APIError
from .provider_scope import generation_scope
from .service_orders import MUSICAL, SONGS, SongRejected
from .upload_storage import thread_call

MAX_AUDIO = 16 * 1024**2
DNS_NAME = re.compile(r'(?:[a-z][a-z0-9-]*\.)+[a-z][a-z0-9-]*')


class MaxSongProvider:
    def __init__(self, config, download_hosts):
        self.config = config
        self.download_hosts = frozenset(download_hosts)
        if (not self.download_hosts or any(not DNS_NAME.fullmatch(host) for host in self.download_hosts)
                or not config.private_media_storage_verified or config.private_media_read_only):
            raise ValueError('The song route requires verified private storage and exact audio HTTPS hosts')

    def _scope(self, row, stage):
        product = 'musical_card' if row['product'] in MUSICAL else 'song'
        return generation_scope(self.config, row['owner'], row['id'], f"web-song:{row['id']}:{stage}", product)

    async def review(self, row, authorize):
        notes, _, _ = build_request(row['details'], row['occasion'], SONGS.get(row['product'], 'gift'),
                                    row['style'] or None)
        with self._scope(row, 'lyrics'):
            if not await authorize():
                raise APIError(409, 'consent_required')
            return await audio_service.write_song_lyrics(notes, row['tags'], row['title'], config=self.config, authorize=authorize)

    async def submit(self, row, authorize):
        with self._scope(row, 'audio'):
            if not await authorize():
                raise APIError(409, 'consent_required')
            try:
                return await audio_service.generate_song(row['lyrics'], row['tags'], row['title'], config=self.config, authorize=authorize)
            except audio_service.SongFailed:
                raise SongRejected from None

    async def poll(self, row, authorize):
        if not await authorize():
            return None
        with self._scope(row, 'audio'):
            data = await audio_service.fetch_song(row['provider_job'], config=self.config, authorize=authorize)
            state = data.get('status')
            if state == 'FAILED':
                raise SongRejected
            if state != 'SUCCESS':
                return None
            url = audio_service.song_audio_url(data)
            parsed = urlsplit(url)
            if (parsed.scheme != 'https' or parsed.hostname not in self.download_hosts
                    or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment):
                raise APIError(409, 'unverified_provider_host')
            if not await authorize():
                return None
            with temporary_media(prefix='web-ttapi-audio-') as folder:
                target = Path(folder) / 'song.mp3'
                async with httpx.AsyncClient(timeout=35, trust_env=False, follow_redirects=False) as http:
                    await _download(http, url, target, MAX_AUDIO)
                return await thread_call(target.read_bytes)
