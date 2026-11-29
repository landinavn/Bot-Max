"""Owner-scoped editor, with one consent scope per accepted photograph."""

from hashlib import sha256
import unicodedata
from uuid import UUID, uuid4

from accounts.storage import connect
from entitlements.repository import one
from privacy.dispatch import digest
from privacy.errors import PrivacyAccessDenied
from privacy.requirements import Stage
from privacy.service import _scope_revision
from web_api.account_data.media import SyntheticMedia
from web_api.security import APIError

from .postcards import MAX_DRAFTS
from .render import THEMES
from .store import index_order, owned
from .upload_storage import IncomingImages, save_private, thread_call

DRAFT_LIFETIME = 24 * 60 * 60
POLICY_VERSION = 'TEST-postcard-editor-1'
WISH_LIMIT = 300
WISH_LINES = 12


def normalized_wish(value):
    value = unicodedata.normalize('NFC', value.replace('\r\n', '\n'))
    if (len(value) > WISH_LIMIT or value.count('\n') >= WISH_LINES
            or any(c != '\n' and unicodedata.category(c)[0] == 'C' for c in value)
            or not value.strip()):
        raise APIError(422, 'invalid_wish')
    return value.strip()


def source_entry(row):
    material = row['material_id']
    return {'asset_id': UUID(material).hex, 'public_id': material, 'order_id': row['id'],
            'state': 'ready', 'kind': 'image', 'operation_id': 'web-input:' + material,
            'result_hash': row['photo_sha256'], 'result_size': row['photo_size']}


def binding(row, requirements):
    return digest(row['owner'], row['id'], 'web-postcard:' + row['id'] + ':generation',
                  row['material_id'], row['photo_sha256'], sha256(row['wish'].encode()).hexdigest(),
                  row['theme'], POLICY_VERSION, requirements)


async def editor_row(db, owner, identifier):
    row = await owned(db, 'postcard', owner, identifier)
    if not row['editor']:
        raise APIError(404, 'not_found')
    return row


class Editor:
    def __init__(self, commerce, directory):
        self.store = commerce.store
        self.finance = commerce.data.ledger
        self.postcards = commerce.postcards
        self.privacy = commerce.consent
        self.images = IncomingImages(directory / 'upload-quarantine', directory / 'upload-private',
                                     self.postcards.renderer.cpu)
        media = commerce.data.media
        self.media = SyntheticMedia(self.images.source, media.registry.path, media.lifecycle)

    async def read(self, owner, identifier):
        async with connect(self.store.path, 3, readonly=True) as db:
            return await editor_row(db, owner, identifier)

    async def status(self, row):
        async with connect(self.store.path, 3, readonly=True) as db:
            job = await one(db, 'SELECT state,error FROM web_postcard_jobs WHERE draft_id=? AND owner=?',
                            (row['id'], row['owner']))
        state = row['state']
        if row['cancelled']:
            state = 'cancelled'
        elif job and job['state'] in ('queued', 'running'):
            state = job['state']
        elif state == 'draft' and self.store.now() >= row['expires']:
            state = 'expired'
        return {
            'id': row['id'], 'theme': row['theme'], 'expires_at': row['expires'], 'state': state,
            'slot': row['material_id'] if row['subject'] else None,
            'photo_ready': bool(row['photo_sha256']), 'wish_ready': bool(row['wish']),
            'locked': bool(job), 'work_id': row['work_id'] if row['state'] == 'ready' else None,
            'error': job['error'] if job else None,
        }

    async def create(self, owner, command, theme):
        async with self.store.write() as db:
            prior = await one(db, 'SELECT * FROM web_postcards WHERE owner=? AND command=?', (owner, command))
            if prior:
                if not prior['editor'] or prior['theme'] != theme:
                    raise APIError(409, 'idempotency_conflict')
                return prior
            count = await one(db, 'SELECT COUNT(*) AS count FROM web_postcards')
            if count['count'] >= MAX_DRAFTS:
                raise APIError(429, 'fixture_capacity')
            identifier, material, work, asset = str(uuid4()), str(uuid4()), str(uuid4()), uuid4().hex
            now = self.store.now()
            await db.execute("""INSERT INTO web_postcards
                (id,owner,command,theme,photo,wish,material_id,work_id,asset_id,created,state,editor,expires)
                VALUES (?,?,?,?,'','',?,?,?,?,'draft',1,?)""",
                (identifier, owner, command, theme, material, work, asset, now, now + DRAFT_LIFETIME))
            await index_order(db, owner, identifier, 'web_postcards', 'Новогодняя открытка · ' + THEMES[theme], now)
            return await editor_row(db, owner, identifier)

    def active(self, row):
        if row['cancelled'] or self.store.now() >= row['expires']:
            raise APIError(409, 'draft_unavailable')

    async def editable(self, db, owner, identifier):
        row = await editor_row(db, owner, identifier)
        self.active(row)
        if await one(db, 'SELECT 1 FROM web_postcard_jobs WHERE draft_id=?', (identifier,)):
            raise APIError(409, 'draft_locked')
        return row

    async def photo_scope(self, owner, identifier, expected_slot):
        async with self.store.write() as db:
            row = await self.editable(db, owner, identifier)
            if expected_slot is None and not row['subject']:
                await db.execute("UPDATE web_postcards SET subject='own_adult' WHERE id=?", (identifier,))
            elif expected_slot is not None and expected_slot == row['material_id'] and row['photo_sha256']:
                # A fresh slot has no grant and never adopts the previous attachment.
                await db.execute("""UPDATE web_postcards SET material_id=?,photo_sha256=NULL,photo_size=NULL,wish=''
                    WHERE id=?""", (str(uuid4()), identifier))
            elif expected_slot is not None:
                raise APIError(409, 'photo_slot_changed')
            return await editor_row(db, owner, identifier)

    def check_slot(self, row, slot):
        self.active(row)
        if not row['subject'] or row['material_id'] != slot:
            raise APIError(409, 'photo_slot_changed')

    async def requirements(self, row):
        """Fresh snapshot of the permissions and exact synthetic documents."""
        actor, scope = self.privacy.binding(row)
        try:
            if not row['subject'] or row['cancelled'] or not await self.media.lifecycle.processing_allowed(
                    actor, row['material_id']):
                return None
        except PrivacyAccessDenied:
            return None

        def check():
            gate = self.privacy.gate
            with gate.repository._transaction() as db:
                if not gate.allows_in_transaction(db, self.privacy.context(row, Stage.BEFORE_PAID_OPERATION)):
                    return None
                return tuple((doc.reference.document_id, doc.reference.version, doc.reference.sha256,
                              _scope_revision(db, actor, permission, scope))
                             for permission in sorted(dict(gate.approval.rules)[Stage.BEFORE_PAID_OPERATION])
                             if (doc := self.privacy.service._documents._current(db, permission, 'ru')) is not None)

        return await self.privacy.backend.run(check)

    async def require(self, row):
        if (requirements := await self.requirements(row)) is None:
            raise APIError(409, 'photo_permission_required')
        return requirements

    async def upload(self, owner, identifier, slot, request, length, mime, recheck):
        async with connect(self.store.path, 3, readonly=True) as db:
            row = await self.editable(db, owner, identifier)
        self.check_slot(row, slot)
        if row['photo_sha256']:
            raise APIError(409, 'photo_slot_used')
        initial = await self.require(row)
        if self.images.slot.locked():
            raise APIError(429, 'upload_busy')
        async with self.images.slot:
            await thread_call(self.images.require_space)
            raw = await self.images.receive(request, length, mime)
            if not await recheck():
                raise APIError(401, 'unauthenticated')
            async with self.store.write() as db:
                row = await self.editable(db, owner, identifier)
                self.check_slot(row, slot)
                if row['photo_sha256'] or initial != await self.require(row):
                    raise APIError(409, 'photo_slot_changed')
                asset = source_entry(row)
                sha, length = await thread_call(
                    self._save_source, asset, row, raw)
                if not await recheck():
                    raise APIError(401, 'unauthenticated')
                if initial != await self.require(row):
                    raise APIError(409, 'photo_slot_changed')
                await db.execute('UPDATE web_postcards SET photo_sha256=?,photo_size=? WHERE id=?',
                                 (sha, length, identifier))
                return await editor_row(db, owner, identifier)

    def _save_source(self, asset, row, raw):
        return save_private(self.media, asset['asset_id'], row['owner'], row['id'],
                            asset['operation_id'], raw, self.store.now(), retry=True)

    async def preview(self, owner, identifier, slot):
        row = await self.read(owner, identifier)
        self.check_slot(row, slot)
        await self.require(row)
        if not row['photo_sha256']:
            raise APIError(404, 'not_found')
        return await self.media.asset(owner, source_entry(row))

    async def wish(self, owner, identifier, slot, value):
        async with self.store.write() as db:
            row = await self.editable(db, owner, identifier)
            self.check_slot(row, slot)
            await self.require(row)
            if not row['photo_sha256']:
                raise APIError(409, 'draft_incomplete')
            await db.execute('UPDATE web_postcards SET wish=? WHERE id=?', (normalized_wish(value), identifier))
            return await editor_row(db, owner, identifier)

    async def read_wish(self, owner, identifier, slot):
        row = await self.read(owner, identifier)
        self.check_slot(row, slot)
        await self.require(row)
        return row['wish']

    async def cancel(self, owner, identifier):
        async with self.store.write() as db:
            row = await editor_row(db, owner, identifier)
            if row['cancelled']:
                return row
            job = await one(db, 'SELECT * FROM web_postcard_jobs WHERE draft_id=?', (identifier,))
            if job and job['state'] != 'queued':
                raise APIError(409, 'draft_locked')
            await db.execute("UPDATE web_postcard_jobs SET state='cancelled' WHERE draft_id=?", (identifier,))
            await db.execute("UPDATE web_postcards SET cancelled=1,wish='' WHERE id=?", (identifier,))
            return await editor_row(db, owner, identifier)
