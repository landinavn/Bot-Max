"""Read-only dependencies between Web orders and the existing PrivateMedia registry."""

from contextlib import closing
from pathlib import Path
import sqlite3

from media_lifecycle_runtime import digest
from media_retention import RetentionError
from private_media import PREFIX


def _reader(path):
    resolved = Path(path).resolve(strict=True)
    conn = sqlite3.connect(resolved.as_uri() + '?mode=ro', uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    conn.execute('BEGIN')
    return conn


def pending_web_refs(database, registry, *, now, image_seconds=86400, audiovisual_seconds=259200):
    """Fence referenced materials of pending work and outputs still offered for download."""
    if type(now) is not int or min(image_seconds, audiovisual_seconds) <= 0:
        raise ValueError('Invalid Web retention clock')
    open_orders, source_drafts, source_works, outputs, known_orders = set(), set(), set(), set(), set()
    with closing(_reader(database)) as db:
        for row in db.execute("""SELECT id,owner,state,ready_at,asset_id FROM web_postcards"""):
            known_orders.add((row['owner'], row['id']))
            if row['state'] != 'ready' or row['ready_at'] is None:
                open_orders.add((row['owner'], row['id']))
            elif now < row['ready_at'] + image_seconds:
                outputs.add((row['owner'], row['id'], row['asset_id']))
        for row in db.execute("""SELECT id,owner,stage,ready_at,asset,source_work,source_draft,audio_work
                                 FROM web_service_drafts"""):
            known_orders.add((row['owner'], row['id']))
            if row['stage'] != 'ready' or row['ready_at'] is None:
                open_orders.add((row['owner'], row['id']))
                if row['source_draft']:
                    source_drafts.add((row['owner'], row['source_draft']))
                for linked in (row['source_work'], row['audio_work']):
                    if linked:
                        source_works.add((row['owner'], linked))
            elif now < row['ready_at'] + audiovisual_seconds:
                outputs.add((row['owner'], row['id'], row['asset']))
        if source_works:
            for row in db.execute('SELECT public_id,account_id,order_id,asset_id FROM account_data_works'):
                if (row['account_id'], row['public_id']) in source_works:
                    outputs.add((row['account_id'], row['order_id'], row['asset_id']))

    held = set()
    active = open_orders | source_drafts
    with closing(_reader(registry)) as db:
        for row in db.execute("""SELECT id,owner_id,order_id,operation_id FROM media_objects
                                 WHERE owner_namespace='account' AND state='ready'"""):
            relation = (row['owner_id'], row['order_id'])
            if not all(relation):
                raise RetentionError('Unverified private Web media ownership')
            # Keep all material for incomplete orders and attached photo drafts. A
            # published result from a completed order is kept until its access window closes.
            if relation not in known_orders or relation in active or (*relation, row['id']) in outputs:
                held.add(digest(PREFIX + row['id']))
    return held
