"""Consent, attempt and debit for the restricted postcard path, without media or text payloads."""

from hashlib import sha256

import aiosqlite

from entitlements.errors import InsufficientRights
from entitlements.image_ipc import max_client, max_commit, max_reserve, max_submit

SCHEMA = """CREATE TABLE IF NOT EXISTS postcard_recovery_runs (
    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, template TEXT NOT NULL,
    consent_version TEXT NOT NULL, consent_url TEXT NOT NULL,
    accepted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, revoked_at TEXT,
    state TEXT NOT NULL DEFAULT 'accepted' CHECK(state IN ('accepted','submitting','ready','review')),
    result_ref TEXT,
    CHECK((result_ref IS NOT NULL) = (state IN ('ready','review')))
)"""
ACTIVE = "state IN ('submitting','review')"


async def accept(operation, user_id, template, version, url):
    import database
    async with aiosqlite.connect(database.DATABASE_PATH, timeout=30) as db:
        await db.execute('INSERT OR IGNORE INTO postcard_recovery_runs(id,user_id,template,consent_version,consent_url) VALUES(?,?,?,?,?)',
                         (operation, user_id, template, version, url))
        await db.commit()


async def revoke(user_id):
    import database
    async with aiosqlite.connect(database.DATABASE_PATH, timeout=30) as db:
        await db.execute('UPDATE postcard_recovery_runs SET revoked_at=CURRENT_TIMESTAMP WHERE user_id=? AND revoked_at IS NULL', (user_id,))
        await db.commit()


async def claim(operation, user_id, template, version, url, *, admin=False):
    import database
    async with aiosqlite.connect(database.DATABASE_PATH, timeout=30) as db:
        await db.execute('BEGIN IMMEDIATE')
        async with db.execute(f'SELECT 1 FROM postcard_recovery_runs WHERE user_id=? AND {ACTIVE}', (user_id,)) as cursor:
            if await cursor.fetchone():
                return False
        authority = max_client()
        if not admin and authority is None:
            async with db.execute('SELECT balance+promo_image_balance FROM users WHERE user_id=?', (user_id,)) as cursor:
                row = await cursor.fetchone()
                if not row or row[0] < 1:
                    return False
        changed = await db.execute("""UPDATE postcard_recovery_runs SET state='submitting'
            WHERE id=? AND user_id=? AND template=? AND consent_version=? AND consent_url=?
              AND state='accepted' AND revoked_at IS NULL""", (operation, user_id, template, version, url))
        if changed.rowcount != 1:
            return False
        if not admin and authority is not None:
            key = 'recovery:' + operation
            try:
                reserved = await max_reserve(authority, user_id, 'postcard', key)
            except InsufficientRights:
                return False
            if reserved.state != 'reserved' or not await max_submit(authority, user_id, key):
                return False
        await db.commit()
        return True


async def complete(operation, user_id, reference, event, *, admin=False):
    import database
    from private_media import is_private
    if not is_private(reference):
        raise ValueError('Expected an owned private postcard reference')
    async with aiosqlite.connect(database.DATABASE_PATH, timeout=30) as db:
        await db.execute('BEGIN IMMEDIATE')
        async with db.execute("SELECT 1 FROM postcard_recovery_runs WHERE id=? AND user_id=? AND state='submitting'",
                              (operation, user_id)) as cursor:
            if not await cursor.fetchone():
                return False
        if admin:
            await database.increment_generations(user_id, event_name=event, connection=db)
            charged = True
        elif (authority := max_client()) is not None:
            reserved = await max_commit(authority, user_id, 'recovery:' + operation, sha256(reference.encode()).hexdigest())
            trial = await authority.call(user_id, 'committed_trial', identifier=reserved.id)
            await database.count_shared_image_generation(user_id, event, trial=trial, connection=db)
            charged = True
        else:
            charged = await database._deduct_credit(db, user_id, count_generation=True,
                                                    generation_event=event, allow_promo_images=True)
        await db.execute('UPDATE postcard_recovery_runs SET result_ref=?,state=? WHERE id=?',
                         (reference, 'ready' if charged else 'review', operation))
        await db.commit()
        return charged


async def saved(user_id):
    import database
    async with aiosqlite.connect(database.DATABASE_PATH, timeout=30) as db:
        async with db.execute("""SELECT result_ref FROM postcard_recovery_runs
                    WHERE user_id=? AND state='ready' ORDER BY rowid DESC LIMIT 10""", (user_id,)) as cursor:
            return [row[0] for row in await cursor.fetchall()]
