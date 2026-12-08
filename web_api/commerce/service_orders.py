"""Durable service drafts and resumable audio generation for the cabinet."""

import asyncio
from contextlib import asynccontextmanager
import fcntl
import os
from hashlib import sha256
from pathlib import Path
import re
from uuid import uuid4

from audio_service import validate_song_arguments
import black_friday as friday
from commercial_catalog import service_offers
from entitlements import VerifiedOutcome
from entitlements.errors import InsufficientRights
from media_lifecycle_runtime import fenced
from media_lifecycle_web import EXPIRED_UNPAID_SERVICE, PUBLISH_NOTICE, UNPAID_SERVICE_WINDOW, notice_values
from media_retention_policy import LEGACY_WEB_AUDIO_WINDOW
from media_scratch import temporary_media
from media_service import render_musical_files
from personal_song import build_request, validate_lyrics
from private_media import MediaError
from privacy.models import Actor, Permission, Scope
from song_review import VOICES
from web_api.security import APIError
from web_payment_checkout import CheckoutConflict, MUSIC_OFFERS

from .store import one, index_order, timestamp
from .upload_storage import read_checked, regular, save_private, thread_call


SONGS = {'song_short': 'fun', 'song_full': 'gift'}
MUSICAL = {'musical_direct': 'direct', 'musical_upsell': 'upsell'}
SCHEMA = """CREATE TABLE IF NOT EXISTS web_service_drafts (
    id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL REFERENCES accounts(id),
    command TEXT NOT NULL, product TEXT NOT NULL, offer TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN ('review','checkout','queued','submitting','polling','held','ready','failed')),
    details TEXT NOT NULL, occasion TEXT NOT NULL, style TEXT NOT NULL, voice TEXT NOT NULL,
    lyrics TEXT, tags TEXT, title TEXT, reservation TEXT, provider_job TEXT,
    work TEXT NOT NULL, asset TEXT NOT NULL, result_hash TEXT, result_size INTEGER,
    created INTEGER NOT NULL, updated INTEGER NOT NULL, ready_at INTEGER,
    UNIQUE(owner,command)
) STRICT"""
READY_FOR_DOWNLOAD = LEGACY_WEB_AUDIO_WINDOW
LYRIC_REQUESTS = """CREATE TABLE IF NOT EXISTS web_service_lyric_requests (
    draft_id TEXT PRIMARY KEY NOT NULL REFERENCES web_service_drafts(id) ON DELETE CASCADE
) STRICT"""


class SongRejected(RuntimeError):
    """The provider confirmed terminal failure without a usable result."""


class ServiceOrders:
    def __init__(self, commerce, provider, *, audio_window=READY_FOR_DOWNLOAD):
        if type(audio_window) is not int or audio_window <= 0:
            raise ValueError('A positive audio access window is required')
        self.commerce, self.provider = commerce, provider
        self.store, self.ledger = commerce.store, commerce.data.ledger
        self.audio_window = audio_window
        self.editor = None

    async def install(self):
        async with self.store.write() as db:
            await db.execute(SCHEMA)
            await db.execute(LYRIC_REQUESTS)
            columns = {row['name'] for row in await (await db.execute("PRAGMA table_info(web_service_drafts)")).fetchall()}
            for field in ('source_work', 'source_draft', 'audio_work'):
                if field not in columns:
                    await db.execute(f'ALTER TABLE web_service_drafts ADD COLUMN {field} TEXT')
            for field in ('source_bound_at', 'audio_bound_at', 'discarded_at'):
                if field not in columns:
                    await db.execute(f'ALTER TABLE web_service_drafts ADD COLUMN {field} INTEGER')
            await db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS web_service_one_upsell ON web_service_drafts(owner,source_work)
                              WHERE product='musical_upsell'""")

    async def _read(self, db, owner, identifier):
        row = await one(db, 'SELECT * FROM web_service_drafts WHERE id=? AND owner=?', (identifier, owner))
        if not row:
            raise APIError(404, 'not_found')
        return row

    async def _order(self, db, owner, identifier):
        row = await one(db, 'SELECT order_num FROM web_checkout_drafts WHERE owner=? AND draft_id=?', (owner, identifier))
        return row['order_num'] if row else None

    async def _expired(self, db, row):
        if row['discarded_at'] is not None:
            return True
        return bool(await one(db, EXPIRED_UNPAID_SERVICE + ' AND d.owner=? AND d.id=?',
                              (self.store.now() - UNPAID_SERVICE_WINDOW, row['owner'], row['id'])))

    async def _mutable(self, db, owner, identifier):
        row = await self._read(db, owner, identifier)
        if await self._expired(db, row):
            raise APIError(409, 'draft_unavailable')
        return row

    async def allowed(self, owner):
        privacy = self.commerce.consent
        return await privacy.backend.run(lambda: all(
            privacy.service.has_permission(Actor.from_web(owner), permission, Scope())
            for permission in (Permission.PERSONAL_DATA, Permission.TERMS)
        ))

    async def _require(self, owner):
        if not await self.allowed(owner):
            raise APIError(409, 'consent_required')

    def offers(self):
        return service_offers(self.store.now(), prefix=self.commerce.payment.web.offer_prefix)

    def public_offers(self):
        prices = [dict(product=item.product, code=item.code, amount_kopecks=item.amount_kopecks, name=item.name)
                  for item in self.offers().values() if item.product in SONGS]
        for mode, offer in MUSIC_OFFERS.items():
            amount = friday.discount(offer.amount_kopecks) if friday.active(self.store.now()) else offer.amount_kopecks
            prices.append(dict(product=offer.product, code=mode, amount_kopecks=amount, name=offer.name))
        return prices

    @fenced
    async def create(self, owner, command, product, offer, details, occasion, style, voice, lyrics=None,
                     *, source_work=None):
        await self._require(owner)
        mode = MUSICAL.get(product)
        valid_offer = mode == offer if mode else product in SONGS and (product, offer) in self.offers()
        if not valid_offer or voice not in VOICES or (source_work is not None) != (mode == 'upsell'):
            raise APIError(422, 'invalid_service_offer')
        source_available = False
        if source_work is not None:
            owned = await self.commerce.data.work(owner, source_work)
            if owned.type != 'postcards' or owned.kind != 'image':
                raise APIError(422, 'invalid_service_source')
            source_available = owned.content_available
        try:
            _, tags, title = build_request(details, occasion, SONGS.get(product, 'gift'), style or None)
            tags += ', ' + VOICES[voice][1]
            validate_song_arguments(lyrics or 'draft', tags, title)
        except ValueError:
            raise APIError(422, 'invalid_song') from None
        now, identifier, work, asset = self.store.now(), str(uuid4()), str(uuid4()), uuid4().hex
        async with self.store.write() as db:
            previous = await one(db, 'SELECT * FROM web_service_drafts WHERE owner=? AND command=?', (owner, command))
            if previous:
                if await self._expired(db, previous):
                    return previous['id']
                if tuple(previous[key] for key in ('product', 'offer', 'occasion', 'style', 'voice', 'source_work')) != (
                    product, offer, occasion, style, voice, source_work
                ) or previous['details'] not in ('', details):
                    raise APIError(409, 'idempotency_conflict')
                return previous['id']
            if source_work is not None:
                saved = await one(db, "SELECT * FROM web_service_drafts WHERE owner=? AND source_work=? AND product='musical_upsell'",
                                  (owner, source_work))
                if saved:
                    if not await self._expired(db, saved):
                        return saved['id']
                    await db.execute('''UPDATE web_service_drafts SET discarded_at=?,details='',occasion='',style='',
                        lyrics=NULL,tags=NULL,title=NULL,source_work=NULL,source_draft=NULL,audio_work=NULL,
                        source_bound_at=NULL,audio_bound_at=NULL WHERE owner=? AND id=?''', (now, owner, saved['id']))
            await db.execute("""INSERT INTO web_service_drafts
                (id,owner,command,product,offer,stage,details,occasion,style,voice,lyrics,tags,title,work,asset,created,updated)
                VALUES (?,?,?,?,?,'review',?,?,?,?,?,?,?,?,?,?,?)""",
                             (identifier, owner, command, product, offer, details, occasion, style, voice,
                              lyrics, tags, title, work, asset, now, now))
            await self.store.admit_media_retention(db, identifier, owner, now, 'musical_card' if mode else 'song')
            if source_work is not None:
                await db.execute('UPDATE web_service_drafts SET source_work=?,source_bound_at=? WHERE id=?',
                                 (source_work, now if source_available else None, identifier))
            name = MUSIC_OFFERS[mode].name if mode else self.offers()[(product, offer)].name
            await index_order(db, owner, identifier, 'web_service_drafts', name, now,
                              product='musical-postcards' if mode else 'songs')
        return identifier

    @fenced
    async def draft_lyrics(self, owner, identifier):
        if self.store.working and not self.commerce.provider_approved:
            raise APIError(409, 'generation_not_authorized')
        await self._require(owner)
        async with self.store.write() as db:
            row = await self._mutable(db, owner, identifier)
            order = await self._order(db, owner, identifier)
            if row['stage'] != 'review':
                raise APIError(409, 'draft_locked')
            if row['lyrics']:
                return
        if row['product'] == 'musical_direct' and (
            not order or await self.commerce.payment.order_state(owner, order) != 'settled'
        ):
            raise APIError(409, 'payment_required')
        async with self.store.write() as db:
            row = await self._mutable(db, owner, identifier)
            if row['stage'] != 'review' or row['lyrics']:
                return
            claim = await db.execute('INSERT OR IGNORE INTO web_service_lyric_requests VALUES (?)', (identifier,))
            if claim.rowcount != 1:
                raise APIError(409, 'lyrics_reconciliation_required')
        lyrics = await self.provider.review(row, lambda: self.allowed(owner))
        validate_lyrics(lyrics, SONGS.get(row['product'], 'gift'))
        if not await self.allowed(owner):
            raise APIError(409, 'consent_required')
        async with self.store.write() as db:
            row = await self._mutable(db, owner, identifier)
            await db.execute("UPDATE web_service_drafts SET lyrics=?,updated=? WHERE id=? AND stage='review' AND lyrics IS NULL",
                             (lyrics, self.store.now(), identifier))

    async def approve(self, owner, identifier, lyrics):
        await self._require(owner)
        async with self.store.write() as db:
            row = await self._mutable(db, owner, identifier)
            try:
                validate_song_arguments(lyrics, row['tags'], row['title'])
                validate_lyrics(lyrics, SONGS.get(row['product'], 'gift'))
            except ValueError:
                raise APIError(422, 'invalid_song') from None
            if row['stage'] != 'review':
                if row['lyrics'] == lyrics:
                    return
                raise APIError(409, 'draft_locked')
            await db.execute("""UPDATE web_service_drafts SET lyrics=?,stage='checkout',updated=?
                                WHERE id=? AND owner=?""", (lyrics, self.store.now(), identifier, owner))

    @fenced
    async def approve_saved_audio(self, owner, identifier, audio_work):
        async with self.store.write() as db:
            row = await self._mutable(db, owner, identifier)
        await self._require(owner)
        if row['product'] not in MUSICAL or row['stage'] not in ('review', 'checkout') or row['audio_work'] != audio_work:
            raise APIError(409, 'material_unavailable')
        async with self._paid_input(row, 'audio_work') as (asset, _):
            if asset.kind != 'audio':
                raise APIError(409, 'material_unavailable')
        await self._require(owner)
        async with self.store.write() as db:
            current = await self._mutable(db, owner, identifier)
            if current['audio_work'] != audio_work or current['stage'] not in ('review', 'checkout'):
                raise APIError(409, 'draft_changed')
            if current['stage'] == 'review':
                await db.execute("""UPDATE web_service_drafts SET stage='checkout',updated=?
                    WHERE owner=? AND id=?""", (self.store.now(), owner, identifier))

    @fenced
    async def attach(self, owner, identifier, source, audio):
        async with self.store.write() as db:
            row = await self._mutable(db, owner, identifier)
            order = await self._order(db, owner, identifier)
        await self._require(owner)
        if row['product'] not in MUSICAL or row['stage'] not in ('review', 'checkout'):
            raise APIError(409, 'draft_locked')
        if row['product'] == 'musical_direct' and (
            order is None or await self.commerce.payment.order_state(owner, order) != 'settled'
        ):
            raise APIError(409, 'payment_required')
        if source:
            photo = await self.editor.read(owner, source)
            await self.editor.require(photo)
            async with self.editor.open_source(photo):
                pass
        if audio:
            owned = await self.commerce.data.work(owner, audio)
            if owned.kind != 'audio' or not owned.content_available:
                raise APIError(409, 'material_unavailable')
        async with self.store.write() as db:
            result = await db.execute("""UPDATE web_service_drafts
                SET source_draft=COALESCE(?,source_draft),audio_work=COALESCE(?,audio_work),
                    audio_bound_at=COALESCE(?,audio_bound_at),updated=?
                WHERE id=? AND owner=? AND stage IN ('review','checkout')""",
                                      (source, audio, self.store.now() if audio else None, self.store.now(), identifier, owner))
            if result.rowcount != 1:
                raise APIError(409, 'draft_locked')

    @fenced
    async def checkout(self, owner, identifier, command):
        await self._require(owner)
        async with self.store.write() as db:
            row = await self._mutable(db, owner, identifier)
            order = await self._order(db, owner, identifier)
        payment = self.commerce.payment
        await payment.verify()
        try:
            if order:
                return await payment.web.return_status(owner, order)
            if row['product'] in MUSICAL:
                return await payment.web.create_music(owner, mode=MUSICAL[row['product']], command=command, draft=identifier)
            return await payment.web.create_service(owner, product=row['product'], code=row['offer'],
                                                  command=command, draft=identifier)
        except CheckoutConflict:
            raise APIError(409, 'checkout_unavailable') from None

    async def status(self, owner, identifier):
        async with self.store.write() as db:
            row = await self._read(db, owner, identifier)
            expired = await self._expired(db, row)
            order = await self._order(db, owner, identifier)
            delivery = await one(db, 'SELECT available_until FROM web_media_delivery WHERE owner=? AND order_id=?',
                                 (owner, identifier))
        pay = self.commerce.payment
        view = await pay.read(owner, order[4:]) if order else None
        checkout = None
        if view:
            state = await pay.display(view)
            checkout = {'id': order[4:], 'state': state, 'amount_kopecks': view.intent.order.amount_kopecks,
                        'payment_flow': 'prodamus_mock' if pay.synthetic else 'prodamus',
                        'payment_url': view.payment_link if state == 'pending' else None,
                        'simulator': pay.link_token(view) if state in ('pending', 'paid') and view.state == 'link_ready' else None}
        source_ready = not expired and bool(row['source_draft'] or row['source_work'])
        if source_ready and row['product'] in MUSICAL and row['stage'] in ('review', 'checkout'):
            try:
                async with self._image_asset(row):
                    pass
            except APIError as error:
                if error.code not in ('not_found', 'material_unavailable'):
                    raise
                source_ready = False
        return {'id': row['id'], 'product': row['product'], 'stage': 'expired' if expired else row['stage'],
                'lyrics': None if expired else row['lyrics'],
                'checkout': checkout, 'source_ready': source_ready,
                'source_work': row['source_work'],
                'audio_reused': bool(row['audio_work']), 'audio_work': row['audio_work'], 'work_id': row['work'] if row['stage'] == 'ready' else None,
                'available_until': delivery['available_until'] if delivery is not None else
                row['ready_at'] + self.audio_window if row['ready_at'] is not None else None}

    async def latest(self, owner):
        async with self.store.write() as db:
            row = await one(db, 'SELECT id FROM web_service_drafts WHERE owner=? ORDER BY created DESC,id DESC LIMIT 1', (owner,))
        return await self.status(owner, row['id']) if row else None

    async def from_payment(self, owner, identifier):
        async with self.store.write() as db:
            row = await one(db, """SELECT d.id FROM web_checkout_drafts c JOIN web_service_drafts d
                ON c.owner=d.owner AND c.draft_id=d.id WHERE c.owner=? AND c.order_num=?""",
                            (owner, 'web-' + identifier))
        if not row:
            raise APIError(404, 'not_found')
        return await self.status(owner, row['id'])

    @fenced
    async def start(self, owner, identifier):
        async with self.store.write() as db:
            row = await self._mutable(db, owner, identifier)
            order = await self._order(db, owner, identifier)
        await self._require(owner)
        if not order or await self.commerce.payment.order_state(owner, order) != 'settled':
            raise APIError(409, 'payment_required')
        if row['stage'] != 'checkout':
            return
        sources = tuple(row[name] for name in ('source_draft', 'source_work', 'audio_work'))
        if row['product'] in MUSICAL:
            if not any(sources[:2]):
                raise APIError(409, 'photo_required')
            async with self._image_asset(row):
                pass
        if row['audio_work']:
            async with self._paid_input(row, 'audio_work'):
                pass
        key = f'web-service:{identifier}'
        try:
            async with self.store.write() as db:
                row = await self._read(db, owner, identifier)
                if row['stage'] != 'checkout':
                    return
                if sources != tuple(row[name] for name in ('source_draft', 'source_work', 'audio_work')):
                    raise APIError(409, 'draft_changed')
                musical = row['product'] in MUSICAL
                if musical and not (row['source_work'] or row['source_draft']):
                    raise APIError(409, 'photo_required')
                if row['reservation']:
                    if row['provider_job'] or row['audio_work']:
                        await db.execute("UPDATE web_service_drafts SET stage='polling',updated=? WHERE id=?",
                                         (self.store.now() - 3, identifier))
                    return
                payload = dict(kind='musical_order' if musical else 'audio_order', product=row['product'],
                               quantity=1, order_ref=order,
                               generation_ref=key)
                reservation = await self.ledger._reserve_in(db, owner, payload, key + ':reserve')
                await db.execute("UPDATE web_service_drafts SET stage='queued',reservation=?,updated=? WHERE id=?",
                                 (reservation.id, self.store.now(), identifier))
        except InsufficientRights:
            raise APIError(409, 'payment_required') from None

    @fenced
    async def tick(self):
        async with self.store.write() as db:
            # Progress one attempt at a time. A crash with no provider ID requires reconciliation.
            row = await one(db, """SELECT * FROM web_service_drafts
                        WHERE stage='queued' OR (stage='polling' AND updated<=?)
                        ORDER BY updated,id LIMIT 1""", (self.store.now() - 3,))
            if row is None:
                return False
            owner, identifier = row['owner'], row['id']
            key = f'web-service:{identifier}'
            await db.execute("UPDATE web_service_drafts SET updated=? WHERE id=?", (self.store.now(), identifier))
            if row['stage'] == 'queued':
                await self.ledger._transition_in(db, owner, row['reservation'], 'submitting', key + ':submit')
                await db.execute("UPDATE web_service_drafts SET stage='submitting' WHERE id=?", (identifier,))
        if not await self.allowed(owner):
            await self._hold(row)
            return True
        if row['stage'] == 'queued' and row['audio_work']:
            async with self.store.write() as db:
                await db.execute("UPDATE web_service_drafts SET stage='polling',updated=? WHERE id=? AND stage='submitting'",
                                 (self.store.now() - 3, identifier))
            return True
        if row['stage'] == 'queued':
            try:
                job = await self.provider.submit(row, lambda: self.allowed(owner))
                if not isinstance(job, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,150}', job):
                    raise ValueError('Invalid provider job')
            except SongRejected:
                await self._reject(row, 'submitting')
                return True
            except Exception:
                await self._hold(row)
                return True
            async with self.store.write() as db:
                await db.execute("UPDATE web_service_drafts SET stage='polling',provider_job=?,updated=? WHERE id=? AND stage='submitting'",
                                 (job, self.store.now() - 3, identifier))
            return True
        kind = 'video' if row['product'] in MUSICAL else 'audio'
        saved = await self._verified_output(row, row['asset'], kind, key)
        if saved is not None:
            if await self.allowed(owner):
                await self._finish(row, saved.sha256, saved.size)
            return True
        try:
            if row['audio_work']:
                async with self._paid_input(row, 'audio_work') as (asset, _):
                    data = await thread_call(self._read_bytes, asset)
            else:
                data = await self._provider_audio(row)
        except SongRejected:
            await self._reject(row, 'polling')
            return True
        if data is not None and await self.allowed(owner):
            if row['product'] in MUSICAL:
                try:
                    data = await self._render_music(row, data)
                except APIError as exc:
                    if exc.code != 'material_unavailable':
                        raise
                    async with self.store.write() as db:
                        await db.execute("UPDATE web_service_drafts SET stage='checkout',source_draft=NULL WHERE id=? AND stage='polling'",
                                         (identifier,))
                    return True
            if await self.allowed(owner):
                await self._publish(row, data)
            else:
                await self._hold(row)
        return True

    async def _hold(self, row):
        async with self.store.write() as db:
            await self.ledger._transition_in(db, row['owner'], row['reservation'], 'uncertain', f"web-service:{row['id']}:hold")
            await db.execute("UPDATE web_service_drafts SET stage='held' WHERE id=?", (row['id'],))

    @staticmethod
    def _read_bytes(asset):
        with read_checked(asset.path, asset.version) as file:
            return file.read(24 * 1024 * 1024 + 1)

    async def _reject(self, row, stage):
        key = f"web-service:{row['id']}"
        async with self.store.write() as db:
            changed = await db.execute("""UPDATE web_service_drafts SET stage='failed'
                WHERE id=? AND owner=? AND stage=? AND reservation=?""", (row['id'],row['owner'],stage,row['reservation']))
            if changed.rowcount:
                await self.ledger._transition_in(db, row['owner'], row['reservation'], 'released', key + ':fail',
                                                 VerifiedOutcome('failed', key))

    async def _provider_audio(self, row):
        owner, identifier = row['owner'], row['id']
        authorize = lambda: self.allowed(owner)
        if row['product'] not in MUSICAL:
            return await self.provider.poll(row, authorize)
        # A paid card can await a replacement photo after the provider's original
        # download URL expires. Reuse an owner-scoped copy in the existing registry.
        key = f'web-service:{identifier}:provider-audio'
        asset_id = sha256(key.encode()).hexdigest()[:32]
        media = self.commerce.data.media
        asset = await self._verified_output(row, asset_id, 'audio', key)
        if asset is None:
            data = await self.provider.poll(row, authorize)
            if data is None or not await authorize():
                return None
            if not isinstance(data, bytes) or not 0 < len(data) <= 24 * 1024 * 1024:
                raise ValueError('Invalid provider audio')
            await thread_call(save_private, media, asset_id, owner, identifier,
                              key, data, self.store.now(), retry=True, kind='audio')
            return data
        return await thread_call(self._read_bytes, asset) if await authorize() else None

    async def _verified_output(self, row, asset, kind, key):
        try:
            return await thread_call(self.commerce.data.media._asset, row['owner'], row['id'],
                                     {'asset_id': asset, 'kind': kind, 'operation_id': key})
        except (APIError, MediaError, OSError):
            return None

    async def _render_music(self, row, data):
        with temporary_media(prefix='web-music-') as directory:
            image, audio, target = (Path(directory) / name for name in ('image.webp', 'song.mp3', 'output.mp4'))
            async with self._image_asset(row) as asset:
                img = await thread_call(self._read_bytes, asset)
            if len(data) > 24 * 1024 * 1024 or len(img) > 24 * 1024 * 1024:
                raise ValueError('Music media exceeds the supported size')
            await thread_call(image.write_bytes, img)
            await thread_call(audio.write_bytes, data)
            await render_musical_files(image, audio, target)
            if target.stat().st_size > 32 * 1024 * 1024:
                raise ValueError('Music output exceeds the supported size')
            return await thread_call(target.read_bytes)

    @asynccontextmanager
    async def _paid_input(self, row, field):
        owner, identifier, work = row['owner'], row['id'], row[field]
        bound_field = {'audio_work': 'audio_bound_at', 'source_work': 'source_bound_at'}[field]
        async with self.store.write() as db:
            current = await self._read(db, owner, identifier)
            intent = await one(db, 'SELECT 1 FROM web_media_delivery WHERE owner=? AND order_id=?', (owner, identifier))
            order = await self._order(db, owner, identifier)
        bound = current[bound_field]
        retained = (intent is not None and current['product'] in MUSICAL and current[field] == work
                    and type(bound) is int and current['created'] <= bound <= self.store.now()
                    and current['stage'] in {'review','checkout','queued','submitting','polling','held'}
                    and order is not None and await self.allowed(owner)
                    and await self.commerce.payment.order_state(owner, order) == 'settled')
        async with self.commerce.data.open_content(owner, work, retained_dependency=retained) as pair:
            yield pair

    @asynccontextmanager
    async def _image_asset(self, row):
        if row['source_draft']:
            try:
                photo = await self.editor.read(row['owner'], row['source_draft'])
                await self.editor.require(photo)
                async with self.editor.open_source(photo) as (asset, _):
                    yield asset
            except APIError:
                raise APIError(409, 'material_unavailable') from None
        elif row['source_work']:
            async with self._paid_input(row, 'source_work') as (asset, _):
                yield asset
        else:
            raise APIError(409, 'material_unavailable')

    async def _publish(self, row, data):
        musical = row['product'] in MUSICAL
        kind = 'video' if musical else 'audio'
        if not isinstance(data, bytes) or not 0 < len(data) <= (32 if musical else 24) * 1024 * 1024:
            raise ValueError('Invalid song result')
        owner, identifier = row['owner'], row['id']
        checksum, size = await thread_call(save_private, self.commerce.data.media, row['asset'], owner, identifier,
                                           f'web-service:{identifier}', data, self.store.now(), kind=kind, retry=True)
        if not await self.allowed(owner):
            await self._hold(row)
            return
        await self._finish(row, checksum, size)

    async def _finish(self, row, checksum, size):
        musical = row['product'] in MUSICAL
        kind = 'video' if musical else 'audio'
        owner, identifier = row['owner'], row['id']
        key, now = f'web-service:{identifier}', self.store.now()
        async with self.store.write() as db:
            current = await self._read(db, owner, identifier)
            if current['stage'] == 'ready':
                return
            if current['stage'] != 'polling' or current['reservation'] != row['reservation']:
                raise APIError(409, 'reconciliation_required')
            await self.ledger._transition_in(db, owner, row['reservation'], 'committed', key + ':commit',
                                             VerifiedOutcome('success', checksum))
            await db.execute("""UPDATE web_service_drafts SET stage='ready',result_hash=?,result_size=?,ready_at=?,
                                details='',lyrics=NULL,tags=NULL,title=NULL,provider_job=NULL WHERE id=?""",
                             (checksum, size, now, identifier))
            await db.execute("""INSERT INTO account_data_works VALUES (?,?,?,?,?,?,'ready',?,?,?)""",
                             (row['work'], owner, identifier, now, 'musical-postcards' if musical else 'songs',
                              'Музыкальная открытка' if musical else 'Готовая песня', kind, timestamp(now), row['asset']))
            await db.execute(PUBLISH_NOTICE, notice_values(now, identifier, owner))

    @asynccontextmanager
    async def running(self):
        path = self.store.path.with_name('service-worker.lock')
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        task = None

        async def loop():
            while True:
                try:
                    while True:
                        audio = await self.tick()
                        media = self.commerce.fulfillment
                        if not ((media is not None and await media.tick()) or audio):
                            break
                except (APIError, RuntimeError, OSError):
                    pass
                await asyncio.sleep(.8)

        try:
            if not regular(os.fstat(fd)):
                raise ValueError('Invalid service worker lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            async with self.store.write() as db:
                rows = await db.execute("SELECT id,owner,reservation FROM web_service_drafts WHERE stage='submitting'")
                for row in await rows.fetchall():
                    key = f"web-service:{row['id']}:hold"
                    await self.ledger._transition_in(db, row['owner'], row['reservation'], 'uncertain', key)
                    await db.execute("UPDATE web_service_drafts SET stage='held' WHERE id=?", (row['id'],))
            if self.commerce.fulfillment is not None:
                await self.commerce.fulfillment.recover()
            task = asyncio.create_task(loop())
            yield
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            os.close(fd)


class SyntheticSongProvider:
    def __init__(self, fixture):
        self.fixture = fixture

    async def review(self, row, authorize):
        if not await authorize():
            raise APIError(409, 'consent_required')
        format = SONGS.get(row['product'], 'gift')
        verse = "Сегодня свет\nИ ветер тих"
        chorus = "Звучит напев\nДля тёплых слов\nИ каждый день\nХранит тепло"
        if format == 'fun':
            return f"[Verse 1]\n{verse}\n[Chorus]\n{chorus}"
        verse += "\nГорит восход\nВдоль новых троп\nЦветёт заря\nНа краешке"
        chorus += "\nМерцает ночь\nИ мы поём"
        bridge = "Бежит река\nНесёт рассказ\nСреди огней\nОдна звезда"
        return (f"[Verse 1]\n{verse}\n[Chorus]\n{chorus}\n[Verse 2]\n{verse}\n"
                f"[Chorus]\n{chorus}\n[Bridge]\n{bridge}\n[Chorus]\n{chorus}")

    async def submit(self, row, authorize):
        if not await authorize():
            raise APIError(409, 'consent_required')
        return sha256('\0'.join(row[field] for field in ('lyrics', 'tags', 'title')).encode()).hexdigest()

    async def poll(self, row, authorize):
        if not await authorize():
            return None
        return await thread_call(self.fixture.read_bytes)
