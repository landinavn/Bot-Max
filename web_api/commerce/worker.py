"""A single local worker over durable SQLite commands and the existing ledger."""

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager, AsyncExitStack
import fcntl
import os

from accounts.storage import connect
from entitlements.repository import one
from media_lifecycle_runtime import fenced
from privacy.errors import PrivacyError
from safe_logging import get_logger
from web_api.security import APIError

from . import card_materials
from .editor import binding, editor_row, source_entry
from .upload_storage import regular

POLL_SECONDS = 0.35
RECOVERY_ATTEMPTS = 3


class PostcardWorker:
    def __init__(self, editor, directory):
        self.editor = editor
        self.lock_path = directory / 'postcard-worker.lock'
        self.wake = asyncio.Event()

    @fenced
    async def submit(self, owner, identifier):
        editor = self.editor
        row = await editor.read(owner, identifier)
        editor.require_route(row['product'], row['theme'])
        if editor.image_routes is not None and not editor.commerce.worker_available:
            raise APIError(503, 'generation_unavailable')
        # An exact repeated command is observational. Recovery uses the durable job.
        async with connect(editor.store.path, 3, readonly=True) as db:
            previous = await one(db, 'SELECT error FROM web_postcard_jobs WHERE draft_id=? AND owner=?',
                                 (identifier, owner))
        if previous is not None and previous['error'] != 'insufficient_image_credits':
            return row
        editor.active(row)
        if not card_materials.complete(row):
            raise APIError(409, 'draft_incomplete')
        requirements = await editor.require_all(row)
        for source in card_materials.source_rows(row):
            async with editor.open_source(source):
                pass
        frozen = binding(row, requirements)
        async with editor.store.write() as db:
            row = await editor.with_payment(db, await editor_row(db, owner, identifier))
            editor.active(row)
            if frozen != binding(row, requirements):
                raise APIError(409, 'draft_changed')
            await db.execute("""INSERT INTO web_postcard_jobs (draft_id,owner,binding,queued,state,error) VALUES (?,?,?,?,'queued',NULL)
                ON CONFLICT(draft_id) DO UPDATE SET state='queued',error=NULL,failures=0,retry_after=0
                WHERE web_postcard_jobs.error='insufficient_image_credits'
                 AND web_postcard_jobs.owner=excluded.owner AND web_postcard_jobs.binding=excluded.binding""",
                (identifier, owner, frozen, editor.store.now()))
        self.wake.set()
        return row

    @asynccontextmanager
    async def running(self):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        task = None
        try:
            if not regular(os.fstat(fd)):
                raise ValueError('Invalid TEST worker lock.')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.editor.images.remove_orphaned_temporary_files()
            if self.editor.private_media is not None:
                self.editor.private_media.clear_interrupted_buffers()
            task = asyncio.create_task(self.loop())
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            os.close(fd)

    async def loop(self):
        while True:
            self.wake.clear()
            try:
                if await self.tick():
                    continue
            except Exception:
                # Only a constant diagnostic. Retry durable state after a bounded pause.
                get_logger(__name__).event('request_failed', stage='web_postcard_worker')
                await asyncio.sleep(POLL_SECONDS)
            try:
                await asyncio.wait_for(self.wake.wait(), POLL_SECONDS)
            except TimeoutError:
                pass

    @fenced
    async def tick(self):
        editor = self.editor
        now = editor.store.now()
        async with editor.store.write() as db:
            job = await one(db, """SELECT * FROM web_postcard_jobs
                WHERE state IN ('queued','running') AND retry_after<=?
                ORDER BY failures, queued, draft_id LIMIT 1""", (now,))
            if job is None:
                return False
            await db.execute("UPDATE web_postcard_jobs SET state='running' WHERE draft_id=?", (job['draft_id'],))
        try:
            await self._attempt(job)
        except APIError as error:
            if error.code != 'generation_busy':
                await self._retry_local(job, error)
            else:
                async with editor.store.write() as db:
                    await db.execute('UPDATE web_postcard_jobs SET retry_after=? WHERE draft_id=?',
                                     (now + 1, job['draft_id']))
        except Exception as error:
            await self._retry_local(job, error)
        return True

    async def _retry_local(self, job, error):
        editor = self.editor
        failures = job['failures'] + 1
        stage = ('web_postcard_unique_constraint' if
                 isinstance(error, sqlite3.IntegrityError) and
                 getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
                 else 'web_postcard_worker_retry')
        get_logger(__name__).event('queue_failed', level=logging.WARNING, stage=stage, error=error)
        async with editor.store.write() as db:
            if failures < RECOVERY_ATTEMPTS:
                await db.execute("""UPDATE web_postcard_jobs SET failures=?,retry_after=? WHERE draft_id=? AND state='running'""",
                                 (failures, editor.store.now() + 2 ** (failures - 1), job['draft_id']))
            else:
                await db.execute("""UPDATE web_postcard_jobs SET failures=?,state='done',error='reconciliation_required'
                    WHERE draft_id=? AND state='running'""", (failures, job['draft_id']))
                await db.execute("""UPDATE web_postcards SET state='unknown' WHERE id=? AND owner=? AND state!='ready'""",
                                 (job['draft_id'], job['owner']))

    async def _attempt(self, job, *, allow_new=True):
        editor = self.editor
        owner, identifier = job['owner'], job['draft_id']
        row = await editor.read(owner, identifier)
        sources = []

        async def allowed():
            fresh = await editor.read(owner, identifier)
            try:
                if editor.image_routes is not None and (
                        not editor.allows_route(fresh['product'], fresh['theme'])
                        or not await editor.commerce.allows_account(owner)
                        or not await editor.privacy.active_terms()):
                    return False
                if fresh['cancelled'] or editor.expired(fresh) or not sources:
                    return False
                rows = card_materials.source_rows(fresh)
                requirements = await editor.require_all(fresh)
                if binding(fresh, requirements) != job['binding'] or len(rows) != len(sources):
                    return False
                for source, (asset, stored) in zip(rows, sources, strict=True):
                    if not await editor.check_source(source, asset, stored):
                        return False
                return True
            except (APIError, PrivacyError) as error:
                get_logger(__name__).event('request_failed', stage='web_postcard_permission_check', error=error)
                return False

        error = None
        async with AsyncExitStack() as resources:
            try:
                if row.get('card_materials'):
                    entries = [source_entry(source) for source in card_materials.source_rows(row)]
                    sources = await resources.enter_async_context(editor.private_media.open_sources(owner, entries))
                else:
                    sources = [await resources.enter_async_context(editor.open_source(row, worker=True))]
            except (APIError, PrivacyError) as error:
                get_logger(__name__).event('request_failed', stage='web_postcard_material_check', error=error)
                # A missing input does not remove a started operation's dispatch fence.
                pass
            try:
                assets = tuple(asset for asset, _ in sources)
                result = await editor.postcards.run(owner, identifier, allowed, allow_new=allow_new,
                    input_asset=(assets if row.get('card_design') else assets[0] if assets else None))
            except APIError as exc:
                if exc.code == 'generation_busy':
                    raise
                if exc.code != 'insufficient_image_credits':
                    raise
                error, result = exc.code, None
        async with editor.store.write() as db:
            if result and result['state'] == 'ready':
                await db.execute("UPDATE web_postcard_jobs SET state='done',error=NULL WHERE draft_id=?", (identifier,))
            else:
                await db.execute("UPDATE web_postcard_jobs SET state='done',error=COALESCE(?,error) WHERE draft_id=?",
                                 (error, identifier))
        return result or row

    @fenced
    async def reconcile(self, owner, identifier):
        row = await self.editor.read(owner, identifier)
        async with connect(self.editor.store.path, 3, readonly=True) as db:
            job = await one(db, """SELECT * FROM web_postcard_jobs
                WHERE draft_id=? AND owner=? AND state='done'""", (identifier, owner))
        if job and row['state'] == 'unknown':
            if await self._close_unstarted(job, row):
                return await self.editor.read(owner, identifier)
            return await self._attempt(job, allow_new=False)
        return row

    async def _close_unstarted(self, job, row):
        editor = self.editor
        owner, identifier = row['owner'], row['id']
        eligibility = editor.postcards.unlimited_owner
        if (job['error'] != 'reconciliation_required' or row['reservation_id'] is not None
                or row['result_hash'] or row['result_size'] or not row['private_provider']
                or not editor.store.working or eligibility is None or not await eligibility(owner)):
            return False
        # A failed local write can leave a wallet reservation without a local marker.
        # Leave that order for the regular recovery path.
        if await editor.finance.find(owner, f'web-postcard:{identifier}:generation'):
            return False
        if not await editor.privacy.cancel_unstarted(row):
            return False
        async with editor.store.write() as db:
            changed = await db.execute('''UPDATE web_postcards SET state='blocked'
                WHERE id=? AND owner=? AND state='unknown' AND reservation_id IS NULL
                AND result_hash IS NULL AND (result_size IS NULL OR result_size=0)
                AND EXISTS (SELECT 1 FROM web_postcard_jobs WHERE draft_id=? AND owner=?
                    AND state='done' AND error='reconciliation_required')''',
                (identifier, owner, identifier, owner))
            if changed.rowcount != 1:
                return False
            await db.execute('''UPDATE web_postcard_jobs SET error='dispatch_not_started'
                WHERE draft_id=? AND owner=?''', (identifier, owner))
        get_logger(__name__).event('completed', stage='web_postcard_closed_before_dispatch')
        return True
