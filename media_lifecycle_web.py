"""Read-only dependencies between Web orders and the existing PrivateMedia registry."""

from contextlib import closing
from pathlib import Path
import sqlite3

from media_lifecycle_runtime import digest
from media_retention import RetentionError
from media_retention_policy import LEGACY_WEB_AUDIO_WINDOW, RESULT_WINDOW
from private_media import PREFIX


DELIVERY_SCHEMA = '''CREATE TABLE IF NOT EXISTS web_media_delivery (
    order_id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES accounts(id),
    product TEXT NOT NULL CHECK(product IN ('postcards','vision_board','song','musical_card')),
    processed_at INTEGER, notice_available_at INTEGER, available_until INTEGER,
    CHECK((processed_at IS NULL AND notice_available_at IS NULL AND available_until IS NULL)
       OR (processed_at IS NOT NULL AND notice_available_at IS NOT NULL AND available_until IS NOT NULL
           AND processed_at <= notice_available_at AND notice_available_at < available_until))
) STRICT'''
PUBLISH_NOTICE = '''UPDATE web_media_delivery
    SET processed_at=?,notice_available_at=?,available_until=? WHERE order_id=? AND owner=?
    AND notice_available_at IS NULL'''


def notice_values(now, order, owner):
    return now, now, now + RESULT_WINDOW, order, owner


def _reader(path):
    resolved = Path(path).resolve(strict=True)
    conn = sqlite3.connect(resolved.as_uri() + '?mode=ro', uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    conn.execute('BEGIN')
    return conn


def web_retention_snapshot(database, registry, *, now, image_seconds=RESULT_WINDOW, audiovisual_seconds=LEGACY_WEB_AUDIO_WINDOW):
    """Fence referenced materials of pending work and outputs still offered for download."""
    if type(now) is not int or min(image_seconds, audiovisual_seconds) <= 0:
        raise ValueError('Invalid Web retention clock')
    open_orders, source_drafts, source_works, outputs, known_orders = set(), set(), set(), set(), set()
    with closing(_reader(database)) as db:
        notices = {}
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='web_media_delivery' AND type='table'").fetchone():
            notices = {(row['owner'], row['order_id']): (row['available_until'], row['product'])
                       for row in db.execute('SELECT owner,order_id,available_until,product FROM web_media_delivery')}
        deadlines = {key: value[0] for key, value in notices.items()}
        for row in db.execute("""SELECT id,owner,state,ready_at,asset_id FROM web_postcards"""):
            relation = (row['owner'], row['id'])
            known_orders.add(relation)
            if row['state'] != 'ready' or row['ready_at'] is None or relation in notices and deadlines[relation] is None:
                open_orders.add(relation)
            elif now < deadlines.get(relation, row['ready_at'] + image_seconds):
                outputs.add((*relation, row['asset_id']))
        for row in db.execute("""SELECT id,owner,stage,ready_at,asset,source_work,source_draft,audio_work
                                 FROM web_service_drafts"""):
            relation = (row['owner'], row['id'])
            known_orders.add(relation)
            if row['stage'] != 'ready' or row['ready_at'] is None or relation in notices and deadlines[relation] is None:
                open_orders.add(relation)
                if row['source_draft']:
                    source_drafts.add((row['owner'], row['source_draft']))
                for linked in (row['source_work'], row['audio_work']):
                    if linked:
                        source_works.add((row['owner'], linked))
            elif now < deadlines.get(relation, row['ready_at'] + audiovisual_seconds):
                outputs.add((*relation, row['asset']))
        if source_works:
            for row in db.execute('SELECT public_id,account_id,order_id,asset_id FROM account_data_works'):
                if (row['account_id'], row['public_id']) in source_works:
                    outputs.add((row['account_id'], row['order_id'], row['asset_id']))

    held, ready = set(), {}
    active = open_orders | source_drafts
    with closing(_reader(registry)) as db:
        for row in db.execute("""SELECT id,owner_id,order_id,operation_id FROM media_objects
                                 WHERE owner_namespace='account' AND state='ready'"""):
            relation = (row['owner_id'], row['order_id'])
            if not all(relation):
                raise RetentionError('Unverified private Web media ownership')
            # Keep all material for incomplete orders and attached photo drafts. A
            # published result from a completed order is kept until its access window closes.
            ref = digest(PREFIX + row['id'])
            if relation not in known_orders or relation in active or (*relation, row['id']) in outputs:
                held.add(ref)
            elif relation in notices and deadlines[relation] is not None:
                ready[ref] = (digest(row['owner_id']), notices[relation][1])
    return held, ready


def pending_web_refs(database, registry, *, now, image_seconds=RESULT_WINDOW, audiovisual_seconds=LEGACY_WEB_AUDIO_WINDOW):
    return web_retention_snapshot(database, registry, now=now, image_seconds=image_seconds,
                                  audiovisual_seconds=audiovisual_seconds)[0]
