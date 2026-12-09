"""One paid Ded Moroz order with distinct speech takes and explicit video approval."""

import json
from uuid import UUID, uuid5

from accounts.storage import connect
from ded_moroz_sales import MAX_SPEECH_SECONDS
from heygen_tts import HeyGenSpeechError, display_text
from media_lifecycle_runtime import fenced
from media_service import audio_duration
from private_media import MediaError
from web_api.security import APIError

from .max_ded_moroz import AUDIO_LIMIT, PRODUCTS, plan
from .store import one
from .upload_storage import save_private, thread_call


SCHEMA = ('''CREATE TABLE IF NOT EXISTS web_ded_moroz_takes (
    order_id TEXT NOT NULL REFERENCES web_fulfillment_orders(id), revision INTEGER NOT NULL CHECK(revision IN (1,2)),
    state TEXT NOT NULL CHECK(state IN ('speech_queued','speech_submitting','speech_ready','speech_rejected',
        'video_queued','video_submitting','video_polling','video_failed','held','published','archived')),
    body TEXT NOT NULL, asset TEXT NOT NULL UNIQUE, checksum TEXT, size INTEGER, duration REAL, video_task TEXT,
    approved INTEGER NOT NULL DEFAULT 0 CHECK(approved IN (0,1)),
    PRIMARY KEY(order_id,revision)
) STRICT''', '''CREATE UNIQUE INDEX IF NOT EXISTS web_ded_single_approved ON web_ded_moroz_takes(order_id)
    WHERE approved=1''')

def freeze(product, brief):
    try:
        approved = plan(product, brief)
    except (ValueError, KeyError, TypeError):
        raise APIError(422, 'invalid_ded_details') from None
    return json.dumps(approved, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _key(order, revision):
    return f'web-ded-moroz-audio:{order}:{revision}'


async def _takes(db, identifier):
    cursor = await db.execute('SELECT * FROM web_ded_moroz_takes WHERE order_id=? ORDER BY revision', (identifier,))
    return [dict(row) for row in await cursor.fetchall()]


class DedMorozReview:
    def __init__(self, fulfillment, provider):
        self.fulfillment, self.provider = fulfillment, provider
        self.store, self.media = fulfillment.store, fulfillment.media

    async def open(self, db, row):
        await self._insert(db, row['id'], 1, row['details'])

    @staticmethod
    async def _insert(db, order, revision, body):
        asset = uuid5(UUID(order), f'ded-speech:{revision}').hex
        await db.execute("INSERT INTO web_ded_moroz_takes(order_id,revision,state,body,asset) VALUES(?,?,'speech_queued',?,?)",
                         (order, revision, body, asset))

    async def _owned(self, owner, identifier):
        row = await self.fulfillment.read(owner, identifier)
        if row['product'] not in PRODUCTS:
            raise APIError(404, 'not_found')
        await self.fulfillment._require(row)
        return row

    async def read(self, owner, identifier):
        row = await self._owned(owner, identifier)
        async with connect(self.store.path, 3, readonly=True) as db:
            take_rows = await _takes(db, identifier)
        return {'max_seconds': MAX_SPEECH_SECONDS, 'stage': row['stage'],
                'script': display_text(json.loads(row['details'])['script']) if row['details'] and not take_rows else None,
                'takes': [{key: take[key] for key in ('revision','state','checksum','duration')} for take in take_rows],
                'can_revise': len(take_rows) == 1 and take_rows[0]['state'] in ('speech_ready','speech_rejected'),
                'can_approve': not any(take['approved'] or take['state'] == 'held' for take in take_rows)}

    @fenced
    async def revise(self, owner, identifier, previous, brief):
        row = await self._owned(owner, identifier)
        body = freeze(row['product'], brief)
        async with self.store.write() as db:
            row = await self.fulfillment._owned(db, owner, identifier)
            takes = await _takes(db, identifier)
            if len(takes) == 2 and previous == 1 and body == takes[1]['body']:
                return
            if (row['stage'] != 'processing' or previous != 1 or len(takes) != 1
                    or takes[0]['state'] not in ('speech_ready','speech_rejected') or takes[0]['body'] == body):
                raise APIError(409, 'ded_revision_unavailable')
            await self._insert(db, identifier, 2, body)

    @fenced
    async def approve(self, owner, identifier, revision, checksum):
        row = await self._owned(owner, identifier)
        async with self.store.write() as db:
            takes = await _takes(db, identifier)
            picked = next((take for take in takes if take['revision'] == revision), None)
            if picked and picked['approved'] and picked['checksum'] == checksum:
                return
            if (row['stage'] != 'processing' or not picked or picked['state'] != 'speech_ready'
                    or picked['checksum'] != checksum or not 0 < picked['duration'] <= MAX_SPEECH_SECONDS
                    or any(take['approved'] or take['state'] in ('held','speech_submitting') for take in takes)):
                raise APIError(409, 'ded_approval_unavailable')
            await db.execute("UPDATE web_ded_moroz_takes SET state='video_queued',approved=1 WHERE order_id=? AND revision=?",
                             (identifier, revision))

    async def audio(self, owner, identifier, revision):
        row = await self._owned(owner, identifier)
        async with connect(self.store.path, 3, readonly=True) as db:
            take = await one(db, 'SELECT * FROM web_ded_moroz_takes WHERE order_id=? AND revision=?', (identifier, revision))
        if not take or not take['checksum'] or take['state'] == 'published' or row['stage'] == 'ready':
            raise APIError(404, 'not_found')
        return await self._asset(row, take)

    async def _asset(self, row, take):
        facts = dict(asset_id=take['asset'], kind='audio', operation_id=_key(row['id'], take['revision']))
        if take['checksum'] is not None:
            facts.update(result_hash=take['checksum'], result_size=take['size'])
        return await thread_call(self.media._asset, row['owner'], row['id'], facts)

    async def _authorize(self, row, job, take, stage):
        if not await self.fulfillment.allowed(row):
            return False
        async with connect(self.store.path, 3, readonly=True) as db:
            return await one(db, '''SELECT 1 FROM web_ded_moroz_takes t JOIN web_fulfillment_slots s
                ON s.order_id=t.order_id JOIN entitlement_reservations r ON r.id=s.reservation
                WHERE t.order_id=? AND t.revision=? AND t.state=? AND s.slot=1 AND s.state='polling'
                  AND r.id=? AND r.account_id=? AND r.state='submitting' ''',
                (row['id'], take['revision'], stage, job['reservation'], row['owner'])) is not None

    async def _move(self, row, take, state):
        async with self.store.write() as db:
            changed = await db.execute('UPDATE web_ded_moroz_takes SET state=? WHERE order_id=? AND revision=? AND state=?',
                                       (state, row['id'], take['revision'], take['state']))
            return changed.rowcount == 1

    async def _speech_saved(self, row, take):
        try:
            asset = await self._asset(row, take)
        except (APIError, MediaError, OSError):
            return False
        duration = await audio_duration(asset.path)
        if duration <= 0 or duration > 1800:
            return False
        async with self.store.write() as db:
            await db.execute('''UPDATE web_ded_moroz_takes SET state='speech_ready',checksum=?,size=?,duration=?
                WHERE order_id=? AND revision=? AND state='speech_submitting' ''',
                (asset.sha256, asset.size, duration, row['id'], take['revision']))
        return True

    async def _speech(self, row, job, take):
        state = 'speech_submitting'
        if not await self._move(row, take, state):
            return
        claimed = {**take, 'state': state}
        try:
            data = await self.provider.speech(row, take['revision'], json.loads(take['body'])['script'],
                                              lambda: self._authorize(row, job, take, state))
            if not isinstance(data, bytes) or not 0 < len(data) <= AUDIO_LIMIT or not await self._authorize(row, job, take, state):
                raise APIError(409, 'invalid_service_result')
            await thread_call(save_private, self.media, take['asset'], row['owner'], row['id'],
                              _key(row['id'], take['revision']), data, self.store.now(), retry=True, kind='audio')
            if not await self._speech_saved(row, take):
                raise APIError(409, 'invalid_service_result')
        except HeyGenSpeechError as error:
            if error.safe_to_retry and error.code in {'authentication','balance','forbidden','voice_unavailable','rate_limit','authorization'}:
                await self._move(row, claimed, 'speech_rejected')
            else:
                await self._move(row, claimed, 'held')
                await self.fulfillment._hold(job)
        except Exception:
            await self._move(row, claimed, 'held')
            await self.fulfillment._hold(job)

    async def _start_video(self, row, job, take):
        state = 'video_submitting'
        if not await self._move(row, take, state):
            return
        try:
            audio = await self._asset(row, take)
            task = await self.provider.start_video(row, take['revision'], job['attempt'], audio,
                                                   lambda: self._authorize(row, job, take, state))
            async with self.store.write() as db:
                await db.execute("""UPDATE web_ded_moroz_takes SET state='video_polling',video_task=?
                    WHERE order_id=? AND revision=? AND state='video_submitting' """, (task, row['id'], take['revision']))
        except Exception:
            await self._move(row, {**take, 'state': state}, 'held')
            await self.fulfillment._hold(job)

    async def tick(self, row, job):
        async with connect(self.store.path, 3, readonly=True) as db:
            takes = await _takes(db, row['id'])
        current = next((take for take in takes if take['approved']), takes[-1] if takes else None)
        if current is None:
            raise APIError(409, 'reconciliation_required')
        state = current['state']
        if state == 'speech_queued':
            await self._speech(row, job, current)
        elif state == 'video_queued':
            await self._start_video(row, job, current)
        elif state == 'video_polling':
            if await self._authorize(row, job, current, state):
                from .fulfillment import RejectedMediaJob

                photo = await self.fulfillment._inputs(row, 1)
                try:
                    return await self.provider.poll_video(current['video_task'], json.loads(current['body']),
                                                          await self._asset(row, current), photo[0] if photo else None)
                except RejectedMediaJob:
                    await self._move(row, current, 'video_failed')
                    raise
        elif state == 'speech_submitting' and await self._speech_saved(row, current):
            return None
        elif state in ('speech_submitting','video_submitting','held'):
            await self._move(row, current, 'held')
            await self.fulfillment._hold(job)
        elif state == 'video_failed':
            from .fulfillment import RejectedMediaJob

            raise RejectedMediaJob('HeyGen rejected approved video')
        return None

    @staticmethod
    async def retry_video(db, identifier):
        result = await db.execute("""UPDATE web_ded_moroz_takes SET state='video_queued',video_task=NULL
            WHERE order_id=? AND state='video_failed' """, (identifier,))
        if result.rowcount != 1:
            raise APIError(409, 'reconciliation_required')

    @staticmethod
    async def minimize(db, identifier):
        await db.execute("""UPDATE web_ded_moroz_takes SET body='',video_task=NULL,
            state=CASE WHEN approved=1 THEN 'published' ELSE 'archived' END WHERE order_id=? """, (identifier,))
