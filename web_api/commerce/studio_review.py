"""Owner approvals for the assisted studio workflow, tied to exact revisions."""

from hashlib import sha256
import json
import math
import re

from accounts.storage import connect
from media_lifecycle_runtime import fenced
from multstudio.rules import normalize
from multstudio.web_review_export import FORMAT as NATIVE_FORMAT, HEX_ID, manifest_digest
from private_media import MediaError
from web_api.security import APIError
from .store import one
from .upload_storage import read_checked, save_private, thread_call

STEPS = ('script', 'characters', 'scenes', 'preview', 'final')
SCHEMA = """CREATE TABLE IF NOT EXISTS web_studio_reviews(
    order_id TEXT NOT NULL REFERENCES web_fulfillment_orders(id), stage TEXT NOT NULL,
    revision INTEGER NOT NULL, digest TEXT NOT NULL, body TEXT, operator TEXT NOT NULL,
    created INTEGER NOT NULL, decision TEXT CHECK(decision IN ('approve','changes')),
    decided INTEGER, PRIMARY KEY(order_id,stage,revision)
) STRICT"""
SOURCE_SCHEMA = """CREATE TABLE IF NOT EXISTS web_studio_sources(
    order_id TEXT PRIMARY KEY REFERENCES web_fulfillment_orders(id),
    project TEXT NOT NULL, episode TEXT NOT NULL, UNIQUE(project,episode)
) STRICT"""
PROOF_SCHEMA = """CREATE TABLE IF NOT EXISTS web_studio_source_reviews(
    order_id TEXT NOT NULL, stage TEXT NOT NULL, revision INTEGER NOT NULL,
    native_revision INTEGER NOT NULL, native_context TEXT NOT NULL, manifest_checksum TEXT NOT NULL,
    PRIMARY KEY(order_id,stage,revision), FOREIGN KEY(order_id,stage,revision) REFERENCES web_studio_reviews
) STRICT"""


def freeze(stage, payload, *, imported=False):
    if stage not in STEPS or not isinstance(payload, dict):
        raise APIError(422, 'invalid_studio_stage')
    if stage == 'scenes':
        if set(payload) != {'scenes'} or not isinstance(payload['scenes'], list) or not 1 <= len(payload['scenes']) <= 24:
            raise APIError(422, 'invalid_studio_scenes')
        try:
            allowed = {'title', 'visual', 'characters', 'dialogue', 'camera_direction'}
            if imported:
                allowed.add('duration')
            if any(not isinstance(scene, dict) or set(scene) - allowed
                   for scene in payload['scenes']):
                raise ValueError('Unrecognized scene fields')
            if imported:
                for scene in payload['scenes']:
                    duration = scene.get('duration')
                    if duration is not None and (type(duration) not in (int,float) or not math.isfinite(duration) or not 0 < duration <= 180):
                        raise ValueError('Invalid native scene duration')
                    if (not all(isinstance(scene.get(key, ''), str) for key in ('title','visual','camera_direction'))
                            or not isinstance(scene.get('characters'), list) or not all(isinstance(name,str) for name in scene['characters'])
                            or not isinstance(scene.get('dialogue'), list) or not all(isinstance(line,dict) and set(line) == {'character_id','text'}
                                and all(isinstance(item,str) for item in line.values()) for line in scene['dialogue'])):
                        raise ValueError('Invalid native studio scene')
            else:
                payload = {'scenes': [normalize(scene) for scene in payload['scenes']]}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise APIError(422, 'invalid_studio_scenes') from None
    else:
        fields = {'description'}
        if stage == 'final' or (stage == 'preview' and 'checksum' in payload):
            fields.add('checksum')
        if stage == 'final' and payload.get('video') is True:
            fields.add('video')
        if set(payload) != fields or not isinstance(payload['description'], str) or not payload['description'].strip():
            raise APIError(422, 'invalid_studio_stage')
        if 'checksum' in fields and (not isinstance(payload['checksum'], str) or not re.fullmatch(r'[a-f0-9]{64}', payload['checksum'])):
            raise APIError(422, 'invalid_studio_stage')
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    if len(data.encode()) > (24_000 if imported else 3200):
        raise APIError(422, 'invalid_studio_stage')
    return data, sha256(data.encode()).hexdigest()


class StudioReview:
    def __init__(self, fulfillment):
        self.fulfillment = fulfillment
        self.store = fulfillment.store

    async def _owned(self, db, identifier, owner):
        query = 'SELECT * FROM web_fulfillment_orders WHERE id=? AND studio_review=1'
        row = await one(db, query + (' AND owner=?' if owner else ''), (identifier, owner) if owner else (identifier,))
        if row is None:
            raise APIError(404, 'not_found')
        return row

    async def items(self, owner, identifier):
        async with connect(self.store.path, 3, readonly=True) as db:
            order = await self._owned(db, identifier, owner)
            cursor = await db.execute('''SELECT stage, revision, digest, body, created, decision, decided
                 FROM web_studio_reviews WHERE order_id=? ORDER BY created,rowid''', (identifier,))
            records = [dict(record) for record in await cursor.fetchall()]
        await self.fulfillment._require(order)
        latest = {record['stage']:record['revision'] for record in records}
        items = []
        for record in records:
            body = json.loads(record['body']) if record['body'] else None
            ready = (order['stage'] == 'manual' and latest[record['stage']] == record['revision']
                     and await self._video(order, record, body) is not None)
            items.append({**record, 'body':body, 'video_ready':ready})
        return {'items':items}

    @staticmethod
    def _video_key(order, stage, revision):
        return f"web-studio-review:{order['id']}:{stage}:{revision}"

    @staticmethod
    def _video_expected(stage, body):
        return body and (stage == 'preview' and 'checksum' in body or stage == 'final' and body.get('video') is True)

    async def _video(self, order, record, body):
        if not self._video_expected(record['stage'], body):
            return None
        key = self._video_key(order, record['stage'], record['revision'])
        try:
            return await thread_call(self.fulfillment.media._asset, order['owner'], order['id'], dict(
                asset_id=sha256(key.encode()).hexdigest()[:32], kind='video', operation_id=key, result_hash=body['checksum']))
        except (MediaError, OSError, APIError):
            return None

    async def _latest(self, owner, identifier, stage, revision):
        async with connect(self.store.path, 3, readonly=True) as db:
            order = await self._owned(db, identifier, owner)
            record = await one(db, '''SELECT stage,revision,body,decision FROM web_studio_reviews
                WHERE order_id=? AND stage=? ORDER BY revision DESC LIMIT 1''', (identifier, stage))
        if order['stage'] != 'manual' or record is None or record['revision'] != revision or not record['body']:
            raise APIError(404, 'not_found')
        body = json.loads(record['body'])
        if not self._video_expected(stage, body):
            raise APIError(404, 'not_found')
        await self.fulfillment._require(order)
        return order, record, body

    @fenced
    async def attach_video(self, operator, identifier, stage, revision, data):
        order, record, body = await self._latest(None, identifier, stage, revision)
        if record['decision'] is not None or not 0 < len(data) <= 32 * 1024**2 or sha256(data).hexdigest() != body['checksum']:
            raise APIError(409, 'studio_revision_changed')
        key = self._video_key(order, stage, revision)
        await thread_call(save_private, self.fulfillment.media, sha256(key.encode()).hexdigest()[:32],
                          order['owner'], identifier, key, data, self.store.now(), retry=True, kind='video')
        async with self.store.write() as db:
            await self.fulfillment._audit(db, operator, identifier, 'studio_attach_video')

    async def video(self, owner, identifier, stage, revision):
        order, record, body = await self._latest(owner, identifier, stage, revision)
        asset = await self._video(order, record, body)
        if asset is None:
            raise APIError(404, 'not_found')
        return asset

    @fenced
    async def publish_video(self, operator, identifier, revision):
        order, record, body = await self._latest(None, identifier, 'final', revision)
        if record['decision'] != 'approve':
            raise APIError(409, 'studio_final_approval_required')
        asset = await self._video(order, record, body)
        if asset is None:
            raise APIError(404, 'not_found')

        def contents():
            with read_checked(asset.path, asset.version) as file:
                return file.read(asset.size)

        await self.fulfillment.manual_result(operator, identifier, 1, await thread_call(contents))

    @fenced
    async def propose(self, operator, identifier, stage, payload, *, source=None):
        data, digest = freeze(stage, payload, imported=source is not None)
        async with self.store.write() as db:
            order = await self._owned(db, identifier, None)
        await self.fulfillment._require(order)
        async with self.store.write() as db:
            order = await self._owned(db, identifier, None)
            if order['stage'] != 'manual':
                raise APIError(409, 'studio_review_unavailable')
            cursor = await db.execute('''SELECT stage,revision,digest,decision FROM web_studio_reviews
                 WHERE order_id=? ORDER BY revision''', (identifier,))
            latest = {item['stage']: item for item in await cursor.fetchall()}
            previous = latest.get(stage)
            if previous and previous['digest'] == digest:
                if source:
                    await self._source(db, identifier, stage, previous['revision'], source)
                return
            index = STEPS.index(stage)
            if ((previous and (previous['decision'] != 'changes' or previous['revision'] >= 10))
                    or any(name not in latest or latest[name]['decision'] != 'approve' for name in STEPS[:index])
                    or any(name in latest for name in STEPS[index + 1:])):
                raise APIError(409, 'studio_review_out_of_sequence')
            revision = previous['revision'] + 1 if previous else 1
            await db.execute('''INSERT INTO web_studio_reviews(order_id,stage,revision,digest,body,operator,created)
                 VALUES (?,?,?,?,?,?,?)''', (identifier, stage, revision, digest, data, operator, self.store.now()))
            if source:
                await self._source(db, identifier, stage, revision, source)

    async def _source(self, db, identifier, stage, revision, source):
        pair = {'project': source['project'], 'episode': source['episode']}
        known = await one(db, 'SELECT project,episode FROM web_studio_sources WHERE order_id=?', (identifier,))
        if known is None:
            other = await one(db, 'SELECT 1 FROM web_studio_sources WHERE project=? AND episode=?', tuple(pair.values()))
            if other:
                raise APIError(409, 'studio_source_already_linked')
            await db.execute('INSERT INTO web_studio_sources VALUES(?,?,?)', (identifier, *pair.values()))
        elif known != pair:
            raise APIError(409, 'studio_source_changed')
        binding = {key: source[key] for key in ('native_revision','native_context','checksum')}
        stored = await one(db, '''SELECT native_revision,native_context,manifest_checksum AS checksum
            FROM web_studio_source_reviews WHERE order_id=? AND stage=? AND revision=?''', (identifier,stage,revision))
        if stored is not None and stored != binding:
            raise APIError(409, 'studio_source_changed')
        if stored is None:
            await db.execute('INSERT INTO web_studio_source_reviews VALUES(?,?,?,?,?,?)',
                             (identifier, stage, revision, *binding.values()))

    async def import_max(self, operator, identifier, manifest):
        snapshot = {key:value for key,value in manifest.items() if key != 'checksum'}
        try:
            checksum = manifest_digest(snapshot)
        except (ValueError, TypeError, RecursionError):
            raise APIError(422, 'invalid_studio_source') from None
        if (manifest['format'] != NATIVE_FORMAT or not HEX_ID.fullmatch(manifest['project'])
                or not HEX_ID.fullmatch(manifest['episode']) or checksum != manifest['checksum']):
            raise APIError(422, 'invalid_studio_source')
        await self.propose(operator, identifier, manifest['stage'], manifest['content'], source=manifest)

    @fenced
    async def decide(self, owner, identifier, stage, revision, digest, decision):
        if stage not in STEPS or decision not in ('approve', 'changes'):
            raise APIError(422, 'invalid_studio_stage')
        row = await self.fulfillment.read(owner, identifier)
        await self.fulfillment._require(row)
        async with self.store.write() as db:
            order = await self._owned(db, identifier, owner)
            record = await one(db, '''SELECT stage,revision,digest,decision,body FROM web_studio_reviews
                 WHERE order_id=? AND stage=? ORDER BY revision DESC LIMIT 1''', (identifier, stage))
            if record and (record['revision'], record['digest'], record['decision']) == (revision, digest, decision):
                return
            if (order['stage'] != 'manual' or not record or record['revision'] != revision
                    or record['digest'] != digest or record['decision'] is not None):
                raise APIError(409, 'studio_revision_changed')
            body = json.loads(record['body']) if record['body'] else None
            if decision == 'approve' and self._video_expected(stage, body) and await self._video(order, record, body) is None:
                raise APIError(409, 'studio_video_required')
            await db.execute('''UPDATE web_studio_reviews SET decision=?,decided=?
                WHERE order_id=? AND stage=? AND revision=?''', (decision,self.store.now(),identifier,stage,revision))

    async def allow_publish(self, db, order, checksum):
        if order['studio_review']:
            current = await one(db, '''SELECT decision,body FROM web_studio_reviews
                 WHERE order_id=? AND stage='final' ORDER BY revision DESC LIMIT 1''', (order['id'],))
            if (current is None or current['decision'] != 'approve' or not current['body']
                    or json.loads(current['body'])['checksum'] != checksum):
                raise APIError(409, 'studio_final_approval_required')

    async def minimize(self, db, identifier):
        await db.execute('PRAGMA secure_delete=ON')
        await db.execute('UPDATE web_studio_reviews SET body=NULL WHERE order_id=?', (identifier,))
