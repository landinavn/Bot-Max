"""Recoverable two-stage TEST generation with the shared EntitlementService."""
import asyncio
import hashlib
import json
import logging
from uuid import uuid4

from accounts.storage import connect
from entitlements.errors import InsufficientRights
from entitlements.models import VerifiedOutcome
from entitlements.repository import one
from private_media import MediaError
from privacy.dispatch import State
from privacy.errors import PrivacyAccessDenied
from privacy.requirements import Stage
from safe_logging import get_logger
from web_api.security import APIError
from . import card_materials
from .render import PHOTOS, THEMES, VISION, WISHES
from .provider import EditorProvider, ProviderFailure
from .store import index_order, owned, timestamp
from .upload_storage import save_private, thread_call

_IRREVERSIBLE = frozenset({State.STARTED, State.SUBMITTED, State.UNCERTAIN, State.COMPLETED})
OWNER_GENERATION = 'web-owner-generation'
logger = get_logger(__name__)


def owner_marker(row):
    return OWNER_GENERATION + ':' + row['id']


def uses_owner_generation(row):
    # The first deployed owner order may still carry the original marker.
    return row['reservation_id'] in (OWNER_GENERATION, owner_marker(row))
MAX_DRAFTS = 42
MAX_RESULT = 2 * 1024 * 1024


class Postcards:
    def __init__(self, store, ledger, privacy, media, renderer):
        self.store, self.ledger, self.privacy, self.media, self.renderer = store, ledger, privacy, media, renderer
        self._runner = asyncio.Lock()
        self.editor_provider: EditorProvider | None = None
        self.private_media = None
        self.unlimited_owner = None
        self.provider_alert = None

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
            await self.store.admit_media_retention(db, identifier, owner, now, 'postcards')
            await index_order(db, owner, identifier, 'web_postcards', 'Новогодняя открытка · ' + THEMES[theme], now)
            return await owned(db, 'postcard', owner, identifier)

    async def latest(self, owner, *, editor=False, product='postcard'):
        async with connect(self.store.path, 3, readonly=True) as db:
            row = await one(db, 'SELECT * FROM web_postcards WHERE owner=? AND editor=? AND product=? ORDER BY created DESC,rowid DESC LIMIT 1', (owner, editor, product))
            return await card_materials.load(db, row) if row else None

    async def _set(self, row, state, *, reservation=None):
        async with self.store.write() as db:
            await db.execute("""UPDATE web_postcards SET state=?,reservation_id=COALESCE(?,reservation_id)
                WHERE owner=? AND id=? AND state!='ready'""", (state, reservation, row['owner'], row['id']))
            return await owned(db, 'postcard', row['owner'], row['id'])

    def _key(self, row, stage):
        return f"web-postcard:{row['id']}:{stage}"

    async def _reserve(self, row):
        if (row['reservation_id'] is None or uses_owner_generation(row)) and self.unlimited_owner is not None:
            if await self.unlimited_owner(row['owner']):
                marker = row['reservation_id'] or owner_marker(row)
                saved = await self._set(row, 'running', reservation=marker)
                logger.event('diagnostic', stage='web_owner_marker_saved')
                return saved
            if uses_owner_generation(row):
                return await self._set(row, 'blocked')
        try:
            reservation = await self.ledger.reserve(row['owner'], 'image_credit', row['product'], 1,
                generation_ref=self._key(row, 'generation'), idempotency_key=self._key(row, 'reserve'))
        except InsufficientRights:
            raise APIError(409, 'insufficient_image_credits') from None
        if reservation.state in ('released', 'committed'):
            return await self._set(row, 'blocked' if reservation.state == 'released' else 'unknown',
                                   reservation=reservation.id)
        return await self._set(row, 'running', reservation=reservation.id)

    async def owner_image_receipt(self, db, row):
        if not uses_owner_generation(row):
            return None
        if not (self.store.working and row['editor'] and row['private_provider'] and row['state'] == 'ready'
                and not row['cancelled'] and row['result_hash'] and row['result_size']):
            return False
        bound = await card_materials.load(db, row)
        return await self.privacy.completed_image(bound)

    async def _change_credit(self, row, operation, stage, outcome=None):
        if uses_owner_generation(row):
            return
        arguments = {'idempotency_key': self._key(row, stage)}
        if outcome is not None:
            arguments['verification'] = outcome
        return await getattr(self.ledger, operation)(row['owner'], row['reservation_id'], **arguments)

    async def _allowed(self, row, stage, recheck):
        if not await recheck():
            return False
        if uses_owner_generation(row) and (
                self.unlimited_owner is None or not await self.unlimited_owner(row['owner'])):
            logger.event('request_failed', level=logging.WARNING, stage='web_owner_permission_changed')
            return False
        actor, _ = self.privacy.binding(row)
        try:
            if not await self.media.lifecycle.processing_allowed(actor, row['material_id']):
                return False
        except PrivacyAccessDenied:
            return False
        return await self.privacy.backend.run(lambda: self._sources_allowed(row, stage))

    def _sources_allowed(self, row, stage):
        with self.privacy.gate_for(row).repository._transaction() as db:
            return self.privacy.permits_sources(db, row, stage)

    async def _states(self, text, image):
        def read():
            return self.privacy.journal.state(text), self.privacy.journal.state(image)
        return await self.privacy.backend.run(read)

    async def _hold(self, row):
        if row['reservation_id'] and not uses_owner_generation(row):
            current = await self.ledger.get_reservation(row['owner'], row['reservation_id'])
            if current.state == 'released':
                return await self._set(row, 'blocked')
            if current.state == 'submitting':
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
        return lambda db: (self.privacy.permits_sources(db, row, stage)
                           and self.privacy.permits_sources(db, row, Stage.BEFORE_PAID_OPERATION))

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
                'kind': 'image', 'order_id': row['id'], 'operation_id': self._key(row, 'image')}

    def _save_file(self, row, data):
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_RESULT:
            raise ValueError('Unexpected TEST output.')
        if row['private_provider']:
            self.private_media.put(row['owner'], row['id'], self._key(row, 'image'), data, product=row['product'])
        else:
            save_private(self.media, row['asset_id'], row['owner'], row['id'],
                         self._key(row, 'image'), data, self.store.now())

    async def _saved(self, row):
        # Before the work is published, the inventory contains its bound input; the file is
        # checked here against the independent registry. Lifecycle is checked via that input.
        if row['private_provider']:
            return await self.private_media.saved_result(row['owner'], row['id'], self._key(row, 'image'))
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

        if not uses_owner_generation(row):
            reservation = await self.ledger.get_reservation(row['owner'], row['reservation_id'])
            if reservation.state == 'released':
                return await self._set(row, 'blocked')
        if not await self._allowed(row, Stage.BEFORE_PAID_OPERATION, recheck):
            return await self._hold(row)
        await self._change_credit(row, 'commit', 'commit', VerifiedOutcome('success', asset.sha256))
        if not await self.privacy.backend.run(lambda: journal.record_saved(image, asset.sha256, completed=True)):
            return await self._set(row, 'unknown')

        if not await self._allowed(row, Stage.BEFORE_PAID_OPERATION, recheck):
            return await self._hold(row)

        def publish():
            from media_lifecycle_web import PUBLISH_NOTICE, notice_values

            actor, _ = self.privacy.binding(row)
            if (not self._sources_allowed(row, Stage.BEFORE_PAID_OPERATION) or not all(
                    self.media.lifecycle.processing_allowed_in_executor(actor, source['material_id'])
                    for source in card_materials.source_rows(row))):
                return None
            with self.store.write_in_privacy_executor() as db:
                now = self.store.now()
                identifier = asset.identifier if row['private_provider'] else row['asset_id']
                db.execute("""UPDATE web_postcards SET state='ready',ready_at=COALESCE(ready_at,?),asset_id=?
                    WHERE owner=? AND id=?""", (now, identifier, row['owner'], row['id']))
                from .editor import editor_title

                category = 'vision-board' if row['product'] == 'vision_board' else 'postcards'
                title = editor_title(row)
                db.execute("""INSERT INTO account_data_works VALUES (?,?,?,?,?,?,'ready','image',?,?)
                    ON CONFLICT(public_id) DO NOTHING""",
                    (row['work_id'], row['owner'], row['id'], now, category, title,
                     timestamp(now), identifier))
                db.execute(PUBLISH_NOTICE, notice_values(now, row['id'], row['owner']))
                return dict(db.execute('SELECT * FROM web_postcards WHERE owner=? AND id=?',
                                       (row['owner'], row['id'])).fetchone())

        published = await self.store.after_privacy(self.privacy.backend, publish)
        if published and uses_owner_generation(row):
            logger.event('completed', stage='web_owner_result_published')
        return published if published else await self._hold(row)

    async def _authorize_dispatch(self, row, operation, stage, recheck, reservation_state):
        lane = 'text' if stage is Stage.BEFORE_TEXT_PROVIDER else 'image'
        if not row['private_provider'] or operation != self.privacy.operation(row, lane):
            return False
        if not uses_owner_generation(row):
            current = await self.ledger.get_reservation(row['owner'], row['reservation_id'])
            if current.state != reservation_state:
                return False
        if not await self.privacy.backend.run(lambda: self.privacy.journal.state(operation) is State.STARTED):
            return False
        allowed = await self._allowed(row, stage, recheck)
        if uses_owner_generation(row):
            logger.event('diagnostic' if allowed else 'request_failed',
                         stage='web_owner_text_dispatch_gate' if lane == 'text' else 'web_owner_image_dispatch_gate')
        return allowed

    async def _release_rejected(self, row):
        if uses_owner_generation(row):
            return await self._set(row, 'blocked')
        current = await self.ledger.get_reservation(row['owner'], row['reservation_id'])
        if current.state != 'released':
            await self._change_credit(row, 'release', 'confirmed-rejection',
                                      VerifiedOutcome('failed', self._key(row, 'confirmed-provider-rejection')))
        return await self._set(row, 'blocked')

    async def _provider_failure(self, row, claim, error):
        rejected = isinstance(error, ProviderFailure) and error.definitive
        settled = rejected and await self.privacy.backend.run(
            lambda: self.privacy.journal.record_rejection(claim, evidence=error.code))
        if not settled:
            await self.privacy.backend.run(lambda: self.privacy.journal.finish(claim, State.UNCERTAIN))
        if uses_owner_generation(row):
            logger.event('request_failed', level=logging.WARNING,
                         stage='web_owner_provider_rejected' if settled else 'web_owner_result_needs_review',
                         error=error)
        if isinstance(error, ProviderFailure):
            async with self.store.write() as db:
                await db.execute('UPDATE web_postcard_jobs SET error=? WHERE draft_id=? AND owner=?',
                                 (error.code, row['id'], row['owner']))
        result = await self._release_rejected(row) if settled else await self._hold(row)
        if self.provider_alert is not None and isinstance(error, ProviderFailure):
            await self.provider_alert(error.code)
        return result

    async def run(self, owner, identifier, recheck, *, allow_new, input_asset=None):
        # Local execution is limited to a single renderer. Durable barriers and idempotent
        # commands also fence a duplicated/restarted process; the slot is not a replay guard.
        row = await self.store.read('postcard', owner, identifier)
        if self._runner.locked():
            if row['state'] == 'running' and not row['editor']:
                return row
            if row['state'] != 'ready':
                raise APIError(429, 'generation_busy')
        async with self._runner:
            return await self._run(owner, identifier, recheck, allow_new=allow_new, input_asset=input_asset)

    async def _run(self, owner, identifier, recheck, *, allow_new, input_asset):
        row = await self.store.read('postcard', owner, identifier)
        if self.store.working and not (row['editor'] and row['private_provider']):
            raise APIError(409, 'material_unavailable')
        if row['state'] == 'ready':
            return row
        if row['reservation_id'] is None and not (
                self.unlimited_owner is not None and await self.unlimited_owner(owner)):
            from entitlements.image_ipc import ImageClient
            from shared_image_wallet import SharedImageWallet

            if isinstance(self.ledger, (SharedImageWallet, ImageClient)):
                saved = await self.ledger.find(owner, self._key(row, 'generation'))
            else:
                async with connect(self.store.path, 3, readonly=True) as db:
                    saved_row = await one(db, 'SELECT id FROM entitlement_reservations WHERE account_id=? AND generation_ref=?',
                                          (owner, self._key(row, 'generation')))
                saved = saved_row['id'] if saved_row else None
            if saved:
                row = await self._set(row, 'running', reservation=saved)
        privacy = self.privacy
        if row['reservation_id']:
            if row['state'] == 'blocked':
                return row
            if self.store.working and not uses_owner_generation(row):
                reservation = await self.ledger.get_reservation(owner, row['reservation_id'])
                if reservation.state == 'released':
                    return await self._set(row, 'blocked')
        text, image = (privacy.operation(row, lane) for lane in ('text', 'image'))
        text_state, image_state = await self._states(text, image)
        if row['reservation_id'] and (text_state is State.CANCELLED or image_state is State.CANCELLED):
            if image_state not in _IRREVERSIBLE:
                return await self._release_rejected(row)
        if image_state in _IRREVERSIBLE:
            asset = await self._saved(row)
            return await self._settle(row, image, asset, recheck) if asset else await self._hold(row)
        if row['corrected'] is None and text_state in _IRREVERSIBLE:
            return await self._hold(row)
        if row['corrected'] is not None and not await self._record_text(row, text, row['corrected']):
            return await self._hold(row)
        if not allow_new:
            return row
        if not await self._allowed(row, Stage.BEFORE_PAID_OPERATION, recheck):
            return await self._blocked(row, text, image)
        row = await self._reserve(row)
        if row['state'] != 'running':
            return row

        if row['corrected'] is None:
            claim = await self._begin(row, text, Stage.BEFORE_TEXT_PROVIDER, recheck)
            if claim is None:
                return await self._blocked(row, text, image)
            if not await self._allowed(row, Stage.BEFORE_PAID_OPERATION, recheck):
                return await self._hold(row)
            try:
                if row['product'] == 'vision_board' or row.get('blank_caption'):
                    corrected = row['wish']
                elif not row['editor']:
                    corrected = await self.renderer.correct(row['wish'])
                elif row['private_provider']:
                    corrected = await self.editor_provider.correct_editor(
                        row['wish'], owner=owner, order=identifier, operation=text,
                        authorize=lambda: self._authorize_dispatch(row, text, Stage.BEFORE_TEXT_PROVIDER, recheck, 'reserved'))
                else:
                    corrected = await self.renderer.correct_editor(row['wish'])
            except Exception as error:
                return await self._provider_failure(row, claim, error)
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
            if row['product'] == 'vision_board':
                if row['private_provider']:
                    result = await self.editor_provider.generate_vision(row['theme'], input_asset, corrected,
                        owner=owner, order=identifier, operation=image,
                        authorize=lambda: self._authorize_dispatch(row, image, Stage.BEFORE_PROVIDER, recheck, 'submitting'))
                else:
                    result = await self.renderer.generate_vision(row['theme'], input_asset, corrected)
            elif not row['editor']:
                result = await self.renderer.generate(row['theme'], row['photo'], corrected)
            elif row.get('card_design'):
                result = await self.editor_provider.generate_builder(
                    json.loads(row['card_design']), input_asset, corrected or None,
                    owner=owner, order=identifier, operation=image,
                    authorize=lambda: self._authorize_dispatch(row, image, Stage.BEFORE_PROVIDER, recheck, 'submitting'))
            elif row['private_provider']:
                result = await self.editor_provider.generate_editor(
                    row['theme'], input_asset, corrected, owner=owner, order=identifier, operation=image,
                    authorize=lambda: self._authorize_dispatch(row, image, Stage.BEFORE_PROVIDER, recheck, 'submitting'))
            else:
                result = await self.renderer.generate_editor(row['theme'], input_asset, corrected)
            # A response received after a revoke is not published. Persist only under
            # the stated authority. The dispatch marker still freezes its reservation.
            if row['private_provider'] and not await self._allowed(row, Stage.BEFORE_PROVIDER, recheck):
                return await self._provider_failure(row, claim, ProviderFailure('provider_blocked'))
            await thread_call(self._save_file, row, result)
            if uses_owner_generation(row):
                logger.event('result_saved', stage='web_owner_private_result_saved')
        except MediaError as error:
            # A PUT can have committed without returning its response. Recover
            # against the same operation and verify the bytes before settlement.
            if row['private_provider'] and (asset := await self._saved(row)):
                return await self._settle(row, image, asset, recheck)
            return await self._provider_failure(row, claim, error)
        except Exception as error:
            return await self._provider_failure(row, claim, error)
        asset = await self._saved(row)
        return await self._settle(row, image, asset, recheck) if asset else await self._hold(row)
