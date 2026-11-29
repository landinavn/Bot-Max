"""A single local worker over durable SQLite commands and the existing ledger."""

import asyncio
from contextlib import asynccontextmanager
import fcntl
import os

from accounts.storage import connect
from entitlements.repository import one
from privacy.errors import PrivacyError
from safe_logging import get_logger
from web_api.security import APIError

from .editor import binding, editor_row, source_entry
from .upload_storage import regular

POLL_SECONDS = 0.35


class PostcardWorker:
    def __init__(self, editor, directory):
        self.editor = editor
        self.lock_path = directory / 'postcard-worker.lock'
        self.wake = asyncio.Event()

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
        await editor.media.asset(owner, source_entry(row))
        frozen = binding(row, requirements)
        async with editor.store.write() as db:
            row = await editor_row(db, owner, identifier)
            editor.active(row)
            if frozen != binding(row, await editor.require(row)):
                raise APIError(409, 'draft_changed')
            await db.execute("""INSERT INTO web_postcard_jobs VALUES (?,?,?,?,'queued',NULL)
                ON CONFLICT(draft_id) DO UPDATE SET state='queued',error=NULL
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

    async def tick(self):
        editor = self.editor
        async with editor.store.write() as db:
            job = await one(db, """SELECT * FROM web_postcard_jobs WHERE state IN ('queued','running')
                ORDER BY state='running' DESC,queued,draft_id LIMIT 1""")
            if job is None:
                return False
            await db.execute("UPDATE web_postcard_jobs SET state='running' WHERE draft_id=?", (job['draft_id'],))
        owner, identifier = job['owner'], job['draft_id']
        row = await editor.read(owner, identifier)
        asset = None

        async def allowed():
            fresh = await editor.read(owner, identifier)
            permissions = await editor.requirements(fresh)
            if (permissions is None or fresh['cancelled'] or editor.store.now() >= fresh['expires']
                    or binding(fresh, permissions) != job['binding'] or asset is None):
                return False
            try:
                return await editor.media.asset(owner, source_entry(fresh)) == asset
            except (APIError, PrivacyError):
                return False

        try:
            asset = await editor.media.asset(owner, source_entry(row))
        except (APIError, PrivacyError):
            # The shared dispatcher still inspects started lanes. A missing input
            # cannot turn a previous irreversible dispatch into a fresh attempt.
            pass

        error = None
        try:
            await editor.postcards.run(owner, identifier, allowed, allow_new=True, input_asset=asset)
        except APIError as exc:
            if exc.code in ('insufficient_image_credits', 'generation_busy'):
                if exc.code == 'generation_busy':
                    await asyncio.sleep(POLL_SECONDS)
                    return True
                error = exc.code
            else:
                raise
        async with editor.store.write() as db:
            await db.execute("UPDATE web_postcard_jobs SET state='done',error=? WHERE draft_id=?",
                             (error, identifier))
        return True
