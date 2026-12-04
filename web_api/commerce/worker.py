"""A single local worker over durable SQLite commands and the existing ledger."""

import asyncio
from contextlib import asynccontextmanager, AsyncExitStack
import fcntl
import os

from accounts.storage import connect
from entitlements.repository import one
from media_lifecycle_runtime import fenced
from privacy.errors import PrivacyError
from safe_logging import get_logger
from web_api.security import APIError

from .editor import binding, editor_row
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
        # An exact repeated command is observational. Recovery uses the durable job.
        async with connect(editor.store.path, 3, readonly=True) as db:
            previous = await one(db, 'SELECT error FROM web_postcard_jobs WHERE draft_id=? AND owner=?',
                                 (identifier, owner))
        if previous is not None and previous['error'] != 'insufficient_image_credits':
            return row
        editor.active(row)
        if not row['wish'] or not row['photo_sha256']:
            raise APIError(409, 'draft_incomplete')
        requirements = await editor.require(row)
        async with editor.open_source(row):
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
                await self._retry_local(job)
            else:
                async with editor.store.write() as db:
                    await db.execute('UPDATE web_postcard_jobs SET retry_after=? WHERE draft_id=?',
                                     (now + 1, job['draft_id']))
        except Exception:
            await self._retry_local(job)
        return True

    async def _retry_local(self, job):
        editor = self.editor
        failures = job['failures'] + 1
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
        asset, stored = None, None

        async def allowed():
            fresh = await editor.read(owner, identifier)
            permissions = await editor.requirements(fresh)
            if (permissions is None or fresh['cancelled'] or editor.expired(fresh)
                    or binding(fresh, permissions) != job['binding'] or asset is None):
                return False
            try:
                return await editor.check_source(fresh, asset, stored)
            except (APIError, PrivacyError):
                return False

        error = None
        async with AsyncExitStack() as resources:
            try:
                asset, stored = await resources.enter_async_context(editor.open_source(row, worker=True))
            except (APIError, PrivacyError):
                # A missing input does not remove a started operation's dispatch fence.
                pass
            try:
                result = await editor.postcards.run(owner, identifier, allowed, allow_new=allow_new, input_asset=asset)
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
            return await self._attempt(job, allow_new=False)
        return row
