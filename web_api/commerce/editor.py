"""Owner-scoped editor, with one consent scope per accepted photograph."""

from contextlib import asynccontextmanager
from hashlib import sha256
import json
import unicodedata
from uuid import UUID, uuid4

from accounts.storage import connect
from entitlements.repository import one, rows
from media_lifecycle_runtime import fenced
from payment_receipts.guard import digest as receipt_digest
from privacy.dispatch import digest
from privacy.errors import PrivacyAccessDenied
from privacy.requirements import Stage
from privacy.service import _scope_revision
from web_api.account_data.media import SyntheticMedia, WorkingMedia
from web_api.security import APIError

from . import card_materials
from .postcards import MAX_DRAFTS
from .render import THEMES, VISION
from .store import index_order, owned
from .upload_storage import IncomingImages, save_private, thread_call
from private_media import MediaError

DRAFT_LIFETIME = 24 * 60 * 60
POLICY_VERSION = 'TEST-postcard-editor-1'
WISH_LIMIT = 300
WISH_LINES = 12
PAID_IMAGE = '''SELECT e.external_id FROM web_checkout_drafts c
    JOIN entitlement_grants g ON g.package_ref=c.order_num AND g.account_id=c.owner
    JOIN entitlement_events e ON e.id=g.event_id AND e.account_id=c.owner
    WHERE c.owner=? AND c.draft_id=? AND g.kind='image_credit' AND g.bucket='paid'
      AND e.source IN ('payment.prodamus','synthetic')'''
PAID_RECEIPT = 'SELECT 1 FROM payment_target_events WHERE receipt_key=?'


def normalized_wish(value):
    value = unicodedata.normalize('NFC', value.replace('\r\n', '\n'))
    if (len(value) > WISH_LIMIT or value.count('\n') >= WISH_LINES
            or any(c != '\n' and unicodedata.category(c)[0] == 'C' for c in value)
            or not value.strip()):
        raise APIError(422, 'invalid_wish')
    return value.strip()


def source_entry(row):
    material = row['material_id']
    return {'asset_id': None if row['private_provider'] else UUID(material).hex, 'public_id': material, 'order_id': row['id'],
            'state': 'ready', 'kind': 'image', 'operation_id': 'web-input:' + material,
            'result_hash': row['photo_sha256'], 'result_size': row['photo_size']}


def binding(row, requirements):
    return digest(row['owner'], row['id'], 'web-postcard:' + row['id'] + ':generation',
                  row['material_id'], row['photo_sha256'], sha256(row['wish'].encode()).hexdigest(),
                  row['theme'], POLICY_VERSION, requirements,
                  *((row['card_design'], bool(row['blank_caption']), card_materials.fingerprints(row))
                    if row.get('card_design') else ()))


def editor_title(row):
    if row.get('card_design'):
        from .max_images import design_title

        return 'Открытка · ' + design_title(json.loads(row['card_design']))
    if row['theme'] == 'builder':
        return 'Открытка'
    if row['product'] == 'vision_board':
        return 'Карта желаний · ' + VISION[row['theme']]
    return 'Новогодняя открытка · ' + THEMES[row['theme']]


async def editor_row(db, owner, identifier):
    row = await owned(db, 'postcard', owner, identifier)
    if not row['editor']:
        raise APIError(404, 'not_found')
    return row


class Editor:
    def __init__(self, commerce, directory, *, private_media=None):
        self.store = commerce.store
        self.commerce = commerce
        self.image_routes = getattr(commerce, 'image_routes', None)
        self.finance = commerce.finance
        self.postcards = commerce.postcards
        self.privacy = commerce.consent
        cpu = self.postcards.renderer.cpu if not self.store.working else self.postcards.editor_provider.cpu
        self.images = IncomingImages(directory / 'upload-quarantine', directory / 'upload-private', cpu)
        media = commerce.data.media
        backend = WorkingMedia if self.store.working else SyntheticMedia
        self.media = backend(self.images.source, media.registry.path, media.lifecycle)
        self.private_media = private_media

    async def read(self, owner, identifier):
        async with connect(self.store.path, 3, readonly=True) as db:
            await db.execute('BEGIN')
            row = await editor_row(db, owner, identifier)
            return await self.with_payment(db, row)

    async def with_payment(self, db, row):
        if self.store.now() < row['expires']:
            return row
        grant = await one(db, PAID_IMAGE, (row['owner'], row['id']))
        if grant and await one(db, PAID_RECEIPT, (receipt_digest(('web', grant['external_id'])),)):
            return {**row, 'verified_checkout': True}
        return row

    def with_payment_local(self, db, row):
        if self.store.now() < row['expires']:
            return row
        grant = db.execute(PAID_IMAGE, (row['owner'], row['id'])).fetchone()
        if grant and db.execute(PAID_RECEIPT, (receipt_digest(('web', grant['external_id'])),)).fetchone():
            return {**row, 'verified_checkout': True}
        return row

    def expired(self, row):
        return self.store.now() >= row['expires'] and not (row.get('verified_checkout') or row['reservation_id'])

    async def status(self, row):
        async with connect(self.store.path, 3, readonly=True) as db:
            job = await one(db, 'SELECT state,error FROM web_postcard_jobs WHERE draft_id=? AND owner=?',
                            (row['id'], row['owner']))
        state = row['state']
        if row['cancelled']:
            state = 'cancelled'
        elif job and job['state'] in ('queued', 'running'):
            state = job['state']
        elif state == 'draft' and self.expired(row) and self.expired(await self.read(row['owner'], row['id'])):
            state = 'expired'
        return {
            'id': row['id'], 'theme': row['theme'], 'product': row['product'], 'expires_at': row['expires'], 'state': state,
            'title': editor_title(row),
            'slot': row['material_id'] if row['subject'] else None,
            'photos': [{'id': item['slot'], 'subject': item['kind'], 'ready': bool(item['checksum'])}
                       for item in row.get('card_materials', ())],
            'photo_ready': bool(row['photo_sha256']), 'wish_ready': bool(row['wish'] or row['blank_caption']),
            'blank_caption': bool(row['blank_caption']),
            'locked': bool(job), 'work_id': row['work_id'] if row['state'] == 'ready' else None,
            'error': job['error'] if job else None,
        }

    def allows_route(self, product, theme):
        route = 'vision_board' if product == 'vision_board' else ('builder' if theme == 'builder' else 'postcard')
        return self.image_routes is None or route in self.image_routes

    def require_route(self, product, theme):
        if not self.allows_route(product, theme):
            raise APIError(404, 'not_found')

    async def create(self, owner, command, theme, product='postcard', design=None):
        self.require_route(product, theme)
        photo_kinds = ()
        themes = VISION if product == 'vision_board' else (
            {'winter': THEMES['winter']} if self.private_media else THEMES)
        if theme == 'builder' and product == 'postcard' and self.store.working and design is not None:
            from .max_images import ROLE_TEMPLATES, card_design
            from privacy.models import Actor, Permission, Scope
            from newyear_cards import CardGroup, MAX_REFERENCES

            specs = {key: value for key, value in design.items() if key not in ('people', 'age', 'photos')}
            group = CardGroup(design.get('people', 1), design.get('age', 'adult_or_mixed'))
            photo_kinds = tuple(design.get('photos', ('own_adult',)))
            if (not 1 <= len(photo_kinds) <= min(MAX_REFERENCES, group.people_count)
                    or any(kind not in card_materials.SUBJECTS for kind in photo_kinds)
                    or group.age_group != 'adult_or_mixed' and any(kind in ('own_adult', 'third_party', 'group_adults') for kind in photo_kinds)
                    or group.people_count == 1 and any(kind.startswith('group_') for kind in photo_kinds)):
                raise APIError(422, 'invalid_card_design')
            card_design(has_photo=True, **specs)
            template = specs.get('template')
            if (not template or template in ROLE_TEMPLATES) and not await self.privacy.backend.run(lambda: self.privacy.service.has_permission(
                    Actor.from_web(owner), Permission.PERSONAL_DATA, Scope())):
                raise APIError(409, 'design_consent_required')
            if template:
                kept = ('event', 'template', 'theme_info') if template in ROLE_TEMPLATES else ('event', 'template')
                specs = {key: specs[key] for key in kept}
            design = dict(specs, people=group.people_count, age=group.age_group, photos=photo_kinds)
            design = json.dumps(design, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        elif design is not None or theme not in themes:
            raise APIError(422, 'invalid_request')
        async with self.store.write() as db:
            prior = await one(db, 'SELECT * FROM web_postcards WHERE owner=? AND command=?', (owner, command))
            if prior:
                if (not prior['editor'] or prior['theme'] != theme or prior['product'] != product
                        or prior['card_design'] != design):
                    raise APIError(409, 'idempotency_conflict')
                return await card_materials.load(db, prior)
            if self.store.working:
                count = await one(db, """SELECT COUNT(*) AS count FROM web_postcards
                    WHERE owner=? AND cancelled=0 AND state='draft' AND expires>?""", (owner, self.store.now()))
            else:
                count = await one(db, 'SELECT COUNT(*) AS count FROM web_postcards')
            if count['count'] >= MAX_DRAFTS:
                raise APIError(429, 'draft_capacity' if self.store.working else 'fixture_capacity')
            identifier, material, work, asset = str(uuid4()), str(uuid4()), str(uuid4()), uuid4().hex
            now = self.store.now()
            await db.execute("""INSERT INTO web_postcards
                (id,owner,command,theme,photo,wish,material_id,work_id,asset_id,created,state,editor,expires,private_provider,product,card_design)
                VALUES (?,?,?,?,'','',?,?,?,?,'draft',1,?,?,?,?)""",
                (identifier, owner, command, theme, material, work, asset, now, now + DRAFT_LIFETIME,
                 int(self.private_media is not None), product, design))
            if photo_kinds:
                await db.execute("UPDATE web_postcards SET subject='own_adult' WHERE id=?", (identifier,))
                await db.executemany('''INSERT INTO web_postcard_materials(slot,draft_id,created,position,kind)
                    VALUES(?,?,?,?,?)''', ((material if position == 1 else str(uuid4()), identifier, now, position, kind)
                                           for position, kind in enumerate(photo_kinds, 1)))
            await self.store.admit_media_retention(db, identifier, owner, now, 'vision_board' if product == 'vision_board' else 'postcards')
            category = 'vision-board' if product == 'vision_board' else 'postcards'
            row = await editor_row(db, owner, identifier)
            await index_order(db, owner, identifier, 'web_postcards', editor_title(row), now, product=category)
            return row

    def active(self, row):
        if row['cancelled'] or self.expired(row):
            raise APIError(409, 'draft_unavailable')

    async def editable(self, db, owner, identifier):
        row = await self.with_payment(db, await editor_row(db, owner, identifier))
        self.require_route(row['product'], row['theme'])
        self.active(row)
        if await one(db, 'SELECT 1 FROM web_postcard_jobs WHERE draft_id=?', (identifier,)):
            raise APIError(409, 'draft_locked')
        return row

    def editable_local(self, db, owner, identifier):
        row = db.execute('SELECT * FROM web_postcards WHERE id=? AND owner=? AND editor=1',
                         (identifier, owner)).fetchone()
        if not row:
            raise APIError(404, 'not_found')
        row = self.with_payment_local(db, dict(row))
        self.require_route(row['product'], row['theme'])
        self.active(row)
        if db.execute('SELECT 1 FROM web_postcard_jobs WHERE draft_id=?', (identifier,)).fetchone():
            raise APIError(409, 'draft_locked')
        return self.album_local(db, row)

    @staticmethod
    def album_local(db, row):
        if row.get('card_design'):
            row['card_materials'] = [dict(item) for item in db.execute(card_materials.ACTIVE, (row['id'],))]
        return row

    @fenced
    async def photo_scope(self, owner, identifier, expected_slot):
        def rotate():
            with self.store.write_in_privacy_executor() as db:
                row = self.editable_local(db, owner, identifier)
                if row.get('card_materials'):
                    if expected_slot is None:
                        return row
                    item = next((item for item in row['card_materials'] if item['slot'] == expected_slot), None)
                    if item is None or not item['checksum']:
                        raise APIError(409, 'photo_slot_changed')
                    slot = str(uuid4())
                    db.execute('UPDATE web_postcard_materials SET position=NULL WHERE slot=?', (expected_slot,))
                    db.execute('''INSERT INTO web_postcard_materials(slot,draft_id,created,position,kind)
                        VALUES(?,?,?,?,?)''', (slot, identifier, self.store.now(), item['position'], item['kind']))
                    if item['position'] == 1:
                        db.execute('UPDATE web_postcards SET material_id=?,photo_sha256=NULL,photo_size=NULL WHERE id=?',
                                   (slot, identifier))
                    return self.album_local(db, dict(db.execute('SELECT * FROM web_postcards WHERE id=?', (identifier,)).fetchone()))
                if expected_slot is None and not row['subject']:
                    db.execute("UPDATE web_postcards SET subject='own_adult' WHERE id=?", (identifier,))
                    slot = row['material_id']
                elif expected_slot is not None and expected_slot == row['material_id'] and row['photo_sha256']:
                    slot = str(uuid4())
                    db.execute("""UPDATE web_postcards SET material_id=?,photo_sha256=NULL,photo_size=NULL,wish=''
                        WHERE id=?""", (slot, identifier))
                elif expected_slot is not None:
                    raise APIError(409, 'photo_slot_changed')
                else:
                    return row
                db.execute('INSERT INTO web_postcard_materials(slot,draft_id,created) VALUES (?,?,?)', (slot, identifier, self.store.now()))
                return dict(db.execute('SELECT * FROM web_postcards WHERE id=?', (identifier,)).fetchone())
        return await self.store.after_privacy(self.privacy.backend, rotate)

    def scope_for_decision(self, owner, identifier, slot, withdrawal):
        from contextlib import closing
        import sqlite3

        with closing(sqlite3.connect(self.store.path.as_uri()+'?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            row = db.execute("""SELECT p.*,m.kind AS slot_kind FROM web_postcards p JOIN web_postcard_materials m ON p.id=m.draft_id
                WHERE p.owner=? AND p.id=? AND p.editor=1 AND p.subject IS NOT NULL AND m.slot=?""",
                (owner, identifier, slot)).fetchone()
            if not row:
                raise APIError(404, 'not_found')
            row = self.with_payment_local(db, dict(row))
            row = self.album_local(db, row)
        active_slots = {source['material_id'] for source in card_materials.source_rows(row)}
        if not withdrawal:
            self.check_slot(row, slot)
        return {**row, 'withdrawal_only': slot not in active_slots or bool(row['cancelled']) or
                self.expired(row), 'material_id': slot, 'subject': row['slot_kind']}

    async def withdrawal_slots(self, owner, identifier):
        row = await self.read(owner, identifier)
        async with connect(self.store.path, 3, readonly=True) as db:
            history = await rows(db, 'SELECT slot FROM web_postcard_materials WHERE draft_id=? ORDER BY created,rowid', (identifier,))
        if row['subject'] and not row['cancelled'] and not self.expired(row):
            active = {source['material_id'] for source in card_materials.source_rows(row)} if row['state'] != 'ready' else set()
            return [item['slot'] for item in history if item['slot'] not in active]
        return [item['slot'] for item in history]

    def check_slot(self, row, slot):
        self.active(row)
        return card_materials.select(row, slot)

    async def requirements(self, row):
        """Fresh snapshot of the permissions and exact synthetic documents."""
        actor, scope = self.privacy.binding(row)
        try:
            if not row['subject'] or row['cancelled'] or not await self.media.lifecycle.processing_allowed(
                    actor, row['material_id']):
                return None
        except PrivacyAccessDenied:
            return None

        return await self.privacy.backend.run(lambda: self.permission_snapshot(row))

    def permission_snapshot(self, row):
        actor, scope = self.privacy.binding(row)
        gate = self.privacy.gate_for(row)
        with gate.repository._transaction() as db:
            if not self.privacy.allows_in_transaction(db, row, Stage.BEFORE_PAID_OPERATION):
                return None
            return tuple((doc.reference.document_id, doc.reference.version, doc.reference.sha256,
                          _scope_revision(db, actor, permission, scope))
                         for permission in sorted(self.privacy.required(row))
                         if (doc := self.privacy.service._documents._current(db, permission, 'ru')) is not None)

    async def require(self, row):
        if (requirements := await self.requirements(row)) is None:
            raise APIError(409, 'photo_permission_required')
        return requirements

    async def require_all(self, row):
        if not row.get('card_materials'):
            return await self.require(row)
        return tuple([await self.require(source) for source in card_materials.source_rows(row)])

    @fenced
    async def upload(self, owner, identifier, slot, request, length, mime, recheck):
        async with connect(self.store.path, 3, readonly=True) as db:
            row = await self.editable(db, owner, identifier)
        row = self.check_slot(row, slot)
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
            fresh = self.check_slot(await self.read(owner, identifier), slot)
            if fresh['photo_sha256'] or initial != await self.require(fresh):
                raise APIError(409, 'photo_slot_changed')
            try:
                sha, length = await thread_call(self._save_source, source_entry(fresh), fresh, raw)
            except MediaError:
                raise APIError(503, 'material_unavailable') from None
            if fresh['private_provider']:
                proof = await self.private_media.saved_result(owner, identifier, source_entry(fresh)['operation_id'])
                if proof is None or (proof.sha256, proof.size) != (sha, length):
                    raise APIError(503, 'material_unavailable')
            if not await recheck():
                raise APIError(401, 'unauthenticated')
            if initial != await self.require(fresh):
                raise APIError(409, 'photo_slot_changed')

            def attach(db):
                if fresh.get('card_materials'):
                    updated = db.execute('UPDATE web_postcard_materials SET checksum=?,size=? WHERE slot=? AND checksum IS NULL',
                                         (sha, length, slot)).rowcount
                    if fresh['card_materials'][0]['slot'] != slot or not updated:
                        return updated
                return db.execute('UPDATE web_postcards SET photo_sha256=?,photo_size=? WHERE id=? AND photo_sha256 IS NULL',
                                  (sha, length, identifier)).rowcount

            return await self._mutate_slot(owner, identifier, slot, initial, attach)

    async def _mutate_slot(self, owner, identifier, slot, expected, update):
        row = self.check_slot(await self.read(owner, identifier), slot)

        def change():
            # The fixture's Privacy executor serializes consent decisions with this
            # final local CAS. Storage and lifecycle reads finish before the write lock.
            actor, _ = self.privacy.binding(row)
            if (self.permission_snapshot(row) != expected or not
                    self.media.lifecycle.processing_allowed_in_executor(actor, row['material_id'])):
                raise APIError(409, 'photo_slot_changed')
            with self.store.write_in_privacy_executor() as db:
                latest = self.editable_local(db, owner, identifier)
                self.check_slot(latest, slot)
                if not update(db):
                    raise APIError(409, 'photo_slot_changed')
                return self.album_local(db, dict(db.execute('SELECT * FROM web_postcards WHERE id=?', (identifier,)).fetchone()))

        return await self.store.after_privacy(self.privacy.backend, change)

    def _save_source(self, asset, row, raw):
        if row['private_provider']:
            return self.private_media.put(row['owner'], row['id'], asset['operation_id'], raw, product=row['product'])
        return save_private(self.media, asset['asset_id'], row['owner'], row['id'],
                            asset['operation_id'], raw, self.store.now(), retry=True)

    async def preview_row(self, owner, identifier, slot):
        row = self.check_slot(await self.read(owner, identifier), slot)
        await self.require(row)
        if not row['photo_sha256']:
            raise APIError(404, 'not_found')
        return row

    @asynccontextmanager
    async def open_source(self, row, *, worker=False):
        entry = source_entry(row)
        if row['private_provider']:
            async with self.private_media.open_asset(row['owner'], entry, worker=worker) as pair:
                yield pair
        else:
            yield await self.media.asset(row['owner'], entry), None

    async def check_source(self, row, asset, stored, *, hash_bytes=True):
        entry = source_entry(row)
        if row['private_provider']:
            if hash_bytes:
                return await self.private_media.check_source(row['owner'], entry, asset, stored)
            return await self.private_media.still_allowed(row['owner'], entry, stored)
        return await self.media.asset(row['owner'], entry) == asset

    async def wish(self, owner, identifier, slot, value):
        row = await self.read(owner, identifier)
        if row['material_id'] != slot:
            raise APIError(409, 'photo_slot_changed')
        row = self.check_slot(row, slot)
        expected = await self.require(row)
        if not row['photo_sha256']:
            raise APIError(409, 'draft_incomplete')
        blank = bool(row.get('card_design') and not value.strip())
        wish = '' if blank else normalized_wish(value)
        if row['private_provider'] and not blank:
            from image_service import validate_card_text
            try:
                validate_card_text(wish)
            except ValueError:
                raise APIError(422, 'invalid_wish') from None
        return await self._mutate_slot(owner, identifier, slot, expected, lambda db:
            db.execute('UPDATE web_postcards SET wish=?,blank_caption=? WHERE id=? AND photo_sha256 IS NOT NULL',
                       (wish, int(blank), identifier)).rowcount)

    async def read_wish(self, owner, identifier, slot):
        row = await self.read(owner, identifier)
        if row['material_id'] != slot:
            raise APIError(409, 'photo_slot_changed')
        row = self.check_slot(row, slot)
        await self.require(row)
        return row['wish'] if row['wish'] or row['blank_caption'] else None

    @fenced
    async def cancel(self, owner, identifier):
        async with self.store.write() as db:
            row = await editor_row(db, owner, identifier)
            if row['cancelled']:
                return row
            job = await one(db, 'SELECT * FROM web_postcard_jobs WHERE draft_id=?', (identifier,))
            if job and job['state'] != 'queued':
                raise APIError(409, 'draft_locked')
            await db.execute("UPDATE web_postcard_jobs SET state='cancelled' WHERE draft_id=?", (identifier,))
            await db.execute("UPDATE web_postcards SET cancelled=1,wish='',blank_caption=0,card_design=NULL WHERE id=?", (identifier,))
            return await editor_row(db, owner, identifier)
