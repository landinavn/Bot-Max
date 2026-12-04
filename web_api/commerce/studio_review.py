"""Owner approvals for the assisted studio workflow, tied to exact revisions."""

from hashlib import sha256
import json
import re

from accounts.storage import connect
from media_lifecycle_runtime import fenced
from multstudio.rules import normalize
from web_api.security import APIError
from .store import one

STEPS = ('script', 'characters', 'scenes', 'preview', 'final')
SCHEMA = """CREATE TABLE IF NOT EXISTS web_studio_reviews(
    order_id TEXT NOT NULL REFERENCES web_fulfillment_orders(id), stage TEXT NOT NULL,
    revision INTEGER NOT NULL, digest TEXT NOT NULL, body TEXT, operator TEXT NOT NULL,
    created INTEGER NOT NULL, decision TEXT CHECK(decision IN ('approve','changes')),
    decided INTEGER, PRIMARY KEY(order_id,stage,revision)
) STRICT"""


def freeze(stage, payload):
    if stage not in STEPS or not isinstance(payload, dict):
        raise APIError(422, 'invalid_studio_stage')
    if stage == 'scenes':
        if set(payload) != {'scenes'} or not isinstance(payload['scenes'], list) or not 1 <= len(payload['scenes']) <= 24:
            raise APIError(422, 'invalid_studio_scenes')
        try:
            if any(not isinstance(scene, dict) or set(scene) - {'title', 'visual', 'characters', 'dialogue', 'camera_direction'}
                   for scene in payload['scenes']):
                raise ValueError('Unrecognized scene fields')
            payload = {'scenes': [normalize(scene) for scene in payload['scenes']]}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise APIError(422, 'invalid_studio_scenes') from None
    else:
        fields = {'description', 'checksum'} if stage == 'final' else {'description'}
        if set(payload) != fields or not isinstance(payload['description'], str) or not payload['description'].strip():
            raise APIError(422, 'invalid_studio_stage')
        if stage == 'final' and (not isinstance(payload['checksum'], str) or not re.fullmatch(r'[a-f0-9]{64}', payload['checksum'])):
            raise APIError(422, 'invalid_studio_stage')
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    if len(data.encode()) > 3200:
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
        return {'items': [{**record, 'body': json.loads(record['body']) if record['body'] else None}
                          for record in records]}

    @fenced
    async def propose(self, operator, identifier, stage, payload):
        data, digest = freeze(stage, payload)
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
                return
            index = STEPS.index(stage)
            if ((previous and (previous['decision'] != 'changes' or previous['revision'] >= 10))
                    or any(name not in latest or latest[name]['decision'] != 'approve' for name in STEPS[:index])
                    or any(name in latest for name in STEPS[index + 1:])):
                raise APIError(409, 'studio_review_out_of_sequence')
            await db.execute('''INSERT INTO web_studio_reviews(order_id,stage,revision,digest,body,operator,created)
                 VALUES (?,?,?,?,?,?,?)''', (identifier, stage, previous['revision'] + 1 if previous else 1,
                                             digest, data, operator, self.store.now()))

    @fenced
    async def decide(self, owner, identifier, stage, revision, digest, decision):
        if stage not in STEPS or decision not in ('approve', 'changes'):
            raise APIError(422, 'invalid_studio_stage')
        row = await self.fulfillment.read(owner, identifier)
        await self.fulfillment._require(row)
        async with self.store.write() as db:
            order = await self._owned(db, identifier, owner)
            record = await one(db, '''SELECT revision,digest,decision FROM web_studio_reviews
                 WHERE order_id=? AND stage=? ORDER BY revision DESC LIMIT 1''', (identifier, stage))
            if record and (record['revision'], record['digest'], record['decision']) == (revision, digest, decision):
                return
            if (order['stage'] != 'manual' or not record or record['revision'] != revision
                    or record['digest'] != digest or record['decision'] is not None):
                raise APIError(409, 'studio_revision_changed')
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
