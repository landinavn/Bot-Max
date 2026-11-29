"""Recoverable two-stage TEST generation with the shared EntitlementService."""
import asyncio
import hashlib
import os
from tempfile import NamedTemporaryFile
from uuid import uuid4

from accounts.storage import connect
from entitlements.errors import InsufficientRights
from entitlements.models import VerifiedOutcome
from entitlements.repository import one
from media_registry import registry_connection
from private_media import MediaError
from privacy.dispatch import State
from privacy.errors import PrivacyAccessDenied
from privacy.requirements import Stage
from web_api.account_data.media import MIME
from web_api.security import APIError
from .render import PHOTOS, THEMES, WISHES
from .store import index_order, owned, timestamp

_IRREVERSIBLE = frozenset({State.STARTED, State.SUBMITTED, State.UNCERTAIN, State.COMPLETED})
MAX_DRAFTS = 42
MAX_RESULT = 2 * 1024 * 1024


class Postcards:
    def __init__(self, store, ledger, privacy, media, renderer):
        self.store, self.ledger, self.privacy, self.media, self.renderer = store, ledger, privacy, media, renderer
        self._runner = asyncio.Lock()

    async def create(self, owner, command, theme, photo, wish):
        async with self.store.write() as db:
            prior = await one(db, 'SELECT * FROM web_postcards WHERE owner=? AND command=?', (owner, command))
            if prior:
                if (prior['theme'], prior['photo'], prior['wish']) != (theme, photo, wish):
                    raise APIError(409, 'idempotency_conflict')
                return prior
            count = await one(db, 'SELECT COUNT(*) AS count FROM web_postcards')
            if count['count'] >= MAX_DRAFTS:
                raise APIError(429, 'fixture_capacity')
            identifier, material, work, asset = str(uuid4()), str(uuid4()), str(uuid4()), uuid4().hex
            now = self.store.now()
            await db.execute("""INSERT INTO web_postcards
                (id,owner,command,theme,photo,wish,material_id,work_id,asset_id,created,state)
                VALUES (?,?,?,?,?,?,?,?,?,?,'draft')""",
                (identifier, owner, command, theme, photo, wish, material, work, asset, now))
            await index_order(db, owner, identifier, 'web_postcards', 'Новогодняя открытка · ' + THEMES[theme], now)
            return await owned(db, 'postcard', owner, identifier)

    async def latest(self, owner):
        async with connect(self.store.path, 3, readonly=True) as db:
            return await one(db, 'SELECT * FROM web_postcards WHERE owner=? ORDER BY created DESC,rowid DESC LIMIT 1', (owner,))

    async def _set(self, row, state, *, reservation=None):
        async with self.store.write() as db:
            await db.execute("""UPDATE web_postcards SET state=?,reservation_id=COALESCE(?,reservation_id)
                WHERE owner=? AND id=? AND state!='ready'""", (state, reservation, row['owner'], row['id']))
            return await owned(db, 'postcard', row['owner'], row['id'])

    def _key(self, row, stage):
        return f"web-postcard:{row['id']}:{stage}"

    async def _reserve(self, row):
        try:
            reservation = await self.ledger.reserve(row['owner'], 'image_credit', 'postcard', 1,
                generation_ref=self._key(row, 'generation'), idempotency_key=self._key(row, 'reserve'))
        except InsufficientRights:
            raise APIError(409, 'insufficient_image_credits') from None
        if reservation.state in ('released', 'committed'):
            return await self._set(row, 'blocked' if reservation.state == 'released' else 'unknown',
                                   reservation=reservation.id)
        return await self._set(row, 'running', reservation=reservation.id)

    async def _change_credit(self, row, operation, stage, outcome=None):
        arguments = {'idempotency_key': self._key(row, stage)}
        if outcome is not None:
            arguments['verification'] = outcome
        return await getattr(self.ledger, operation)(row['owner'], row['reservation_id'], **arguments)

    async def _allowed(self, row, stage, recheck):
        if not await recheck():
            return False
        actor, _ = self.privacy.binding(row)
        try:
            if not await self.media.lifecycle.processing_allowed(actor, row['material_id']):
                return False
        except PrivacyAccessDenied:
            return False
        return await self.privacy.backend.run(lambda: self.privacy.gate.allows(self.privacy.context(row, stage)))

    async def _states(self, text, image):
        def read():
            return self.privacy.journal.state(text), self.privacy.journal.state(image)
        return await self.privacy.backend.run(read)

    async def _hold(self, row):
        if row['reservation_id']:
            current = await self.ledger.get_reservation(row['owner'], row['reservation_id'])
            if current.state not in ('committed', 'released'):
                await self._change_credit(row, 'mark_uncertain', 'uncertain')
        return await self._set(row, 'unknown')

    async def _blocked(self, row, text, image):
        if not row['reservation_id']:
            # The caller may give explicit consent and retry this never-submitted draft.
            return await self._set(row, 'blocked')

        def fence():
            return ((self.privacy.journal.state(text) is State.COMPLETED or self.privacy.journal.cancel(text))
                    and self.privacy.journal.cancel(image))

        if not await self.privacy.backend.run(fence):
            return await self._hold(row)
        await self._change_credit(row, 'release', 'release', VerifiedOutcome('not_submitted', self._key(row, 'no-image-dispatch')))
        return await self._set(row, 'blocked')

    def _permits(self, row, stage):
        gate = self.privacy.gate
        return lambda db: (gate.allows_in_transaction(db, self.privacy.context(row, stage))
                           and gate.allows_in_transaction(db, self.privacy.context(row, Stage.BEFORE_PAID_OPERATION)))

    async def _begin(self, row, operation, stage, recheck):
        if not await self._allowed(row, stage, recheck):
            return None
        permits = self._permits(row, stage)

        def start():
            claim = self.privacy.journal.claim(operation, permits)
            return claim if claim and self.privacy.journal.begin(claim, permits) else None

        return await self.privacy.backend.run(start)

    async def _record_text(self, row, operation, text):
        async with self.store.write() as db:
            await db.execute('UPDATE web_postcards SET corrected=? WHERE id=? AND owner=? AND corrected IS NULL',
                             (text, row['id'], row['owner']))
        proof = hashlib.sha256(text.encode()).hexdigest()
        return await self.privacy.backend.run(
            lambda: self.privacy.journal.record_saved(operation, proof, completed=True))

    def _result_entry(self, row):
        return {'asset_id': row['asset_id'], 'public_id': row['work_id'], 'state': 'ready',
                'kind': 'image', 'operation_id': self._key(row, 'image')}

    def _save_file(self, row, data):
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_RESULT:
            raise ValueError('Unexpected TEST output.')
        identifier = row['asset_id']
        path = self.media.directory / identifier
        data_hash = hashlib.sha256(data).hexdigest()
        with NamedTemporaryFile(dir=self.media.directory, prefix='.result-', delete=True) as temp:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            os.chmod(temp.name, 0o400)
            os.link(temp.name, path)
        folder = os.open(self.media.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
        with registry_connection(self.media.registry.path, write=True) as db:
            db.execute('INSERT INTO media_objects VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                identifier, 'TEST-private', identifier, 'account', row['owner'], row['id'],
                self._key(row, 'image'), data_hash, len(data), MIME['image'], 'ready', self.store.now(), 'order',
            ))

    async def _saved(self, row):
        # Before the work is published, the inventory contains its bound input; the file is
        # checked here against the independent registry. Lifecycle is checked via that input.
        try:
            return await asyncio.to_thread(self.media._asset, row['owner'], row['id'], self._result_entry(row))
        except (APIError, MediaError, OSError):
            return None

    async def _settle(self, row, image, asset, recheck):
        journal = self.privacy.journal
        if not row['reservation_id'] or not await self.privacy.backend.run(
                lambda: journal.record_saved(image, asset.sha256)):
            return await self._hold(row)

        async with self.store.write() as db:
            await db.execute('''UPDATE web_postcards SET result_hash=?,result_size=?
                WHERE id=? AND owner=? AND result_hash IS NULL''',
                (asset.sha256, asset.size, row['id'], row['owner']))
            row = await owned(db, 'postcard', row['owner'], row['id'])
            if (row['result_hash'], row['result_size']) != (asset.sha256, asset.size):
                raise APIError(409, 'result_conflict')

        reservation = await self.ledger.get_reservation(row['owner'], row['reservation_id'])
        if reservation.state == 'released':
            return await self._set(row, 'unknown')
        if reservation.state != 'committed' and not await self._allowed(row, Stage.BEFORE_PAID_OPERATION, recheck):
            return await self._hold(row)
        await self._change_credit(row, 'commit', 'commit', VerifiedOutcome('success', asset.sha256))
        if not await self.privacy.backend.run(lambda: journal.record_saved(image, asset.sha256, completed=True)):
            return await self._set(row, 'unknown')

        async with self.store.write() as db:
            now = self.store.now()
            await db.execute("""UPDATE web_postcards SET state='ready',ready_at=COALESCE(ready_at,?)
                WHERE owner=? AND id=?""", (now, row['owner'], row['id']))
            await db.execute("""INSERT INTO account_data_works VALUES (?,?,?,?,? ,?,'ready','image',?,?)
                ON CONFLICT(public_id) DO NOTHING""",
                (row['work_id'], row['owner'], row['id'], now, 'postcards', 'Новогодняя открытка · ' + THEMES[row['theme']],
                 timestamp(now), row['asset_id']))
            return await owned(db, 'postcard', row['owner'], row['id'])

    async def run(self, owner, identifier, recheck, *, allow_new):
        # Local execution is limited to a single renderer. Durable barriers and idempotent
        # commands also fence a duplicated/restarted process; the slot is not a replay guard.
        row = await self.store.read('postcard', owner, identifier)
        if self._runner.locked():
            if row['state'] == 'running':
                return row
            if row['state'] != 'ready':
                raise APIError(429, 'generation_busy')
        async with self._runner:
            return await self._run(owner, identifier, recheck, allow_new=allow_new)

    async def _run(self, owner, identifier, recheck, *, allow_new):
        row = await self.store.read('postcard', owner, identifier)
        if row['state'] == 'ready':
            return row
        if row['reservation_id'] is None:
            async with connect(self.store.path, 3, readonly=True) as db:
                saved = await one(db, 'SELECT id FROM entitlement_reservations WHERE account_id=? AND generation_ref=?',
                                  (owner, self._key(row, 'generation')))
            if saved is not None:
                row = await self._set(row, 'running', reservation=saved['id'])
        privacy = self.privacy
        if row['state'] == 'blocked' and row['reservation_id']:
            return row
        text, image = (privacy.operation(row, lane) for lane in ('text', 'image'))
        text_state, image_state = await self._states(text, image)
        if image_state in _IRREVERSIBLE:
            asset = await self._saved(row)
            return await self._settle(row, image, asset, recheck) if asset else await self._hold(row)
        if not row['corrected'] and text_state in _IRREVERSIBLE:
            return await self._hold(row)
        if row['corrected'] and not await self._record_text(row, text, row['corrected']):
            return await self._hold(row)
        if not allow_new:
            return row
        if not await self._allowed(row, Stage.BEFORE_PAID_OPERATION, recheck):
            return await self._blocked(row, text, image)
        row = await self._reserve(row)
        if row['state'] != 'running':
            return row

        if not row['corrected']:
            claim = await self._begin(row, text, Stage.BEFORE_TEXT_PROVIDER, recheck)
            if claim is None:
                return await self._blocked(row, text, image)
            if not await self._allowed(row, Stage.BEFORE_PAID_OPERATION, recheck):
                return await self._hold(row)
            try:
                corrected = await self.renderer.correct(row['wish'])
            except Exception:
                await privacy.backend.run(lambda: privacy.journal.finish(claim, State.UNCERTAIN))
                return await self._hold(row)
            if not await self._record_text(row, text, corrected):
                return await self._hold(row)
        else:
            corrected = row['corrected']

        claim = await self._begin(row, image, Stage.BEFORE_PROVIDER, recheck)
        if claim is None:
            return await self._blocked(row, text, image)
        await self._change_credit(row, 'mark_submitting', 'submitting')
        if not await self._allowed(row, Stage.BEFORE_PAID_OPERATION, recheck):
            return await self._hold(row)
        try:
            result = await self.renderer.generate(row['theme'], row['photo'], corrected)
            await asyncio.to_thread(self._save_file, row, result)
        except Exception:
            await privacy.backend.run(lambda: privacy.journal.finish(claim, State.UNCERTAIN))
            return await self._hold(row)
        asset = await self._saved(row)
        return await self._settle(row, image, asset, recheck) if asset else await self._hold(row)
