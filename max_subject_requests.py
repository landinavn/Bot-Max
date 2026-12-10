"""Addressable MAX processing holds, independent of sessions and marketing consent."""
from pathlib import Path

from accounts.storage import connect, transaction
from entitlements.repository import one

DDL = """
CREATE TABLE IF NOT EXISTS max_subject_events (
    action_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, case_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('restrict','release','allow_order','minimize_activity')),
    operation TEXT, evidence TEXT NOT NULL, occurred INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS max_subject_event_user ON max_subject_events(user_id,kind);
CREATE TRIGGER IF NOT EXISTS max_subject_events_no_update BEFORE UPDATE ON max_subject_events
BEGIN SELECT RAISE(ABORT,'immutable subject decision'); END;
CREATE TRIGGER IF NOT EXISTS max_subject_events_no_delete BEFORE DELETE ON max_subject_events
BEGIN SELECT RAISE(ABORT,'immutable subject decision'); END;
"""


async def install(path):
    async with connect(path, 10) as db:
        await db.executescript(DDL)


async def active(db, user):
    row = await one(db, """SELECT case_id,kind,rowid AS sequence FROM max_subject_events
        WHERE user_id=? AND kind IN ('restrict','release') ORDER BY rowid DESC LIMIT 1""", (user,))
    return row if row and row['kind'] == 'restrict' else None


async def permits(user, *, operation=None, path=None):
    if path is None:
        from database import DATABASE_PATH

        path = DATABASE_PATH
    path = Path(path)
    if not path.exists():
        return True
    async with connect(path, 5, readonly=True) as db:
        if not await one(db, "SELECT 1 FROM sqlite_schema WHERE name='max_subject_events'"):
            return True
        restriction = await active(db, user)
        if restriction is None:
            return True
        if not operation:
            return False
        return bool(await one(db, """SELECT 1 FROM max_subject_events WHERE user_id=? AND case_id=?
            AND kind='allow_order' AND operation=? AND rowid>?""",
                             (user, restriction['case_id'], operation, restriction['sequence'])))


async def decide(path, action_id, user, case, kind, evidence, *, operation=None, now=None):
    import time

    from accounts.models import max_subject
    from entitlements.link_review import checked_evidence
    from entitlements.models import token

    max_subject(user)
    token(action_id)
    token(case)
    checked_evidence(evidence)
    if kind not in ('restrict','release','allow_order','minimize_activity') or (kind == 'allow_order') != (operation is not None):
        raise ValueError('Invalid subject decision')
    if operation is not None:
        token(operation)
    binding = (user, case, kind, operation, evidence)
    async with connect(path, 10) as db, transaction(db):
        prior = await one(db, """SELECT user_id,case_id,kind,operation,evidence FROM max_subject_events
            WHERE action_id=?""", (action_id,))
        if prior:
            if tuple(prior.values()) != binding:
                raise ValueError('Subject decision identifier reused')
            return {'state': kind}
        current = await active(db, user)
        if kind == 'restrict' and current is not None:
            raise ValueError('An active restriction already exists')
        if kind != 'restrict' and (not current or current['case_id'] != case):
            raise ValueError('The decision does not belong to the active restriction')
        if kind == 'minimize_activity':
            await db.execute('UPDATE users SET last_active_at=NULL,is_active=0 WHERE user_id=?', (user,))
        await db.execute('INSERT INTO max_subject_events VALUES(?,?,?,?,?,?,?)',
                         (action_id, *binding, int(time.time()) if now is None else now))
    return {'state': kind}


class SubjectRestrictionMiddleware:
    async def __call__(self, handler, event, data):
        from maxapi.types import BotStarted, MessageCallback, MessageCreated

        if isinstance(event, BotStarted):
            actor = event.user
        elif isinstance(event, MessageCallback):
            actor = event.callback.user
        elif isinstance(event, MessageCreated):
            actor = event.message.sender
        else:
            return await handler(event, data)
        if actor is None or actor.is_bot or await permits(actor.user_id):
            return await handler(event, data)
        if isinstance(event, MessageCallback):
            await event.ack()
        message = getattr(event, 'message', None)
        recipient = getattr(message, 'recipient', None)
        if isinstance(event, BotStarted) or getattr(recipient, 'chat_type', None) == 'dialog':
            bot = getattr(event, 'bot', None)
            if bot is not None:
                await bot.send_message(user_id=actor.user_id, text=(
                    'Обработка новых заказов и материалов по этому профилю ограничена. '
                    'По действующим заказам, возвратам и данным обращайтесь на landinavn@mail.ru.'))
        return None


async def inventory(path, user):
    from accounts.models import max_subject

    max_subject(user)
    own_tables = ('users','payment_orders','postcard_requests','postcard_recovery_runs','audio_orders',
                  'musical_orders','cartoon_orders','photo_orders','animation_orders','animation_jobs',
                  'ded_moroz_orders','ded_moroz_payments','promo_offers')
    counts = {}
    async with connect(path, 10, readonly=True) as db:
        await db.execute('BEGIN')
        for table in own_tables + ('cartoon_projects',):
            if not await one(db, "SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (table,)):
                continue
            field = 'owner_id' if table == 'cartoon_projects' else 'user_id'
            column = await one(db, f"SELECT name FROM pragma_table_info('{table}') WHERE name=?", (field,))
            if column:
                row = await one(db, f'SELECT count(*) AS n FROM {table} WHERE {field}=?', (user,))
                counts[table] = row['n']
    return {'native_counts': counts}


def main():
    import argparse
    import asyncio
    import json
    from pathlib import Path

    from accounts.errors import AccountError
    from entitlements.errors import EntitlementError
    from payment_receipts.registry import RegistryUnavailable, verify_private_file

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('record', type=Path)
    parser.add_argument('--inventory', action='store_true')
    args = parser.parse_args()
    try:
        verify_private_file(args.record)
        record = json.loads(args.record.read_bytes())
        action = inventory if args.inventory else decide
        result = asyncio.run(action(args.database, **record))
    except (ValueError, KeyError, TypeError, OSError, AccountError, EntitlementError, RegistryUnavailable):
        parser.exit(1, 'Subject registry operation refused.\n')
    print(json.dumps(result))


async def queue_condition(db, user_column, operation_sql):
    """SQL fragments below accept code-owned columns and literals only."""
    async with db.execute("SELECT 1 FROM sqlite_schema WHERE name='max_subject_events'") as cursor:
        if await cursor.fetchone() is None:
            return '1'
    return f"""NOT EXISTS (SELECT 1 FROM max_subject_events restriction
        WHERE restriction.rowid=(SELECT max(last.rowid) FROM max_subject_events last
          WHERE last.user_id={user_column} AND last.kind IN ('restrict','release'))
        AND restriction.kind='restrict' AND NOT EXISTS (SELECT 1 FROM max_subject_events approved
          WHERE approved.user_id={user_column} AND approved.case_id=restriction.case_id
            AND approved.kind='allow_order' AND approved.rowid>restriction.rowid
            AND approved.operation=({operation_sql})))"""


if __name__ == '__main__':
    main()
