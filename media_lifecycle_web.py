"""Read-only dependencies between Web orders and the existing PrivateMedia registry."""

from contextlib import closing
from pathlib import Path
import re
import sqlite3

from media_lifecycle_runtime import digest, local_identity, register
from media_retention import PRODUCTS, RetentionError
from media_retention_policy import LEGACY_WEB_AUDIO_WINDOW, RESULT_WINDOW
from private_media import PREFIX


DELIVERY_PRODUCTS = ','.join(repr(p) for p in sorted(PRODUCTS))
DELIVERY_SCHEMA = f'''CREATE TABLE IF NOT EXISTS web_media_delivery (
    order_id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES accounts(id),
    product TEXT NOT NULL CHECK(product IN ({DELIVERY_PRODUCTS})),
    processed_at INTEGER, notice_available_at INTEGER, available_until INTEGER,
    CHECK((processed_at IS NULL AND notice_available_at IS NULL AND available_until IS NULL)
       OR (processed_at IS NOT NULL AND notice_available_at IS NOT NULL AND available_until IS NOT NULL
           AND processed_at <= notice_available_at AND notice_available_at < available_until))
) STRICT'''
PUBLISH_NOTICE = '''UPDATE web_media_delivery
    SET processed_at=?,notice_available_at=?,available_until=? WHERE order_id=? AND owner=?
    AND notice_available_at IS NULL'''
UNPAID_SERVICE_WINDOW = 7 * RESULT_WINDOW
EXPIRED_UNPAID_EDITOR = '''SELECT c.owner,c.id FROM web_postcards c
    JOIN web_media_delivery n ON (n.owner,n.order_id)=(c.owner,c.id)
    WHERE c.editor=1 AND c.state='draft' AND c.ready_at IS NULL AND c.reservation_id IS NULL
      AND n.available_until IS NULL AND (c.cancelled=1 OR c.expires<=?)
      AND NOT EXISTS(SELECT 1 FROM web_postcard_jobs j WHERE j.draft_id=c.id)
      AND NOT EXISTS(SELECT 1 FROM web_checkout_drafts p WHERE p.draft_id=c.id)'''
EXPIRED_UNPAID_SERVICE = '''SELECT d.owner,d.id FROM web_service_drafts d
    JOIN web_media_delivery n ON (n.owner,n.order_id)=(d.owner,d.id)
    WHERE d.stage IN ('review','checkout') AND d.reservation IS NULL AND d.provider_job IS NULL
      AND n.processed_at IS NULL AND (d.discarded_at IS NOT NULL OR d.updated<=?)
      AND NOT EXISTS(SELECT 1 FROM web_checkout_drafts p WHERE p.draft_id=d.id)'''
EXPIRED_UNPAID_FULFILLMENT = '''SELECT f.owner,f.id FROM web_fulfillment_orders f
    JOIN web_media_delivery n ON (n.owner,n.order_id)=(f.owner,f.id)
    WHERE f.stage IN ('draft','expired') AND f.expires<=? AND n.processed_at IS NULL
      AND NOT EXISTS(SELECT 1 FROM web_checkout_drafts p WHERE p.draft_id=f.id)
      AND NOT EXISTS(SELECT 1 FROM web_fulfillment_slots s WHERE s.order_id=f.id)'''


def notice_values(now, order, owner):
    return now, now, now + RESULT_WINDOW, order, owner


def local_web_store(root):
    root = Path(root)
    if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
        raise RetentionError('Expected canonical local Web media root')
    return 'local:web:' + digest(str(root))


def register_web_file(root, identifier, owner, checksum, info):
    if not re.fullmatch(r'[a-f0-9]{32}', identifier):
        raise RetentionError('Invalid local Web asset identifier')
    register(PREFIX + identifier, local_web_store(root), identifier, local_identity(info, checksum), owner)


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
    finished_animation = {}
    with closing(_reader(database)) as db:
        notices = {}
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if 'web_media_delivery' in tables:
            notices = {(row['owner'], row['order_id']): (row['available_until'], row['product'])
                       for row in db.execute('SELECT owner,order_id,available_until,product FROM web_media_delivery')}
        deadlines = {key: value[0] for key, value in notices.items()}
        abandoned = set()
        if {'web_media_delivery', 'web_postcard_jobs', 'web_checkout_drafts'} <= tables:
            abandoned = {tuple(row) for row in db.execute(EXPIRED_UNPAID_EDITOR, (now,))}
        for row in db.execute("""SELECT id,owner,state,ready_at,asset_id FROM web_postcards"""):
            relation = (row['owner'], row['id'])
            known_orders.add(relation)
            if relation in abandoned:
                continue
            if row['state'] != 'ready' or row['ready_at'] is None or relation in notices and deadlines[relation] is None:
                open_orders.add(relation)
            elif now < deadlines.get(relation, row['ready_at'] + image_seconds):
                outputs.add((*relation, row['asset_id']))
        service_fields = {row[1] for row in db.execute('PRAGMA table_info(web_service_drafts)')}
        if {'web_media_delivery', 'web_checkout_drafts'} <= tables and 'discarded_at' in service_fields:
            abandoned.update(tuple(row) for row in db.execute(EXPIRED_UNPAID_SERVICE, (now - UNPAID_SERVICE_WINDOW,)))
        for row in db.execute("""SELECT id,owner,stage,ready_at,asset,source_work,source_draft,audio_work
                                 FROM web_service_drafts"""):
            relation = (row['owner'], row['id'])
            known_orders.add(relation)
            if relation in abandoned:
                continue
            if row['stage'] != 'ready' or row['ready_at'] is None or relation in notices and deadlines[relation] is None:
                open_orders.add(relation)
                if row['source_draft']:
                    source_drafts.add((row['owner'], row['source_draft']))
                for linked in (row['source_work'], row['audio_work']):
                    if linked:
                        source_works.add((row['owner'], linked))
            elif now < deadlines.get(relation, row['ready_at'] + audiovisual_seconds):
                outputs.add((*relation, row['asset']))
        if {'web_fulfillment_orders','web_fulfillment_slots','web_media_delivery','web_checkout_drafts'} <= tables:
            abandoned.update(tuple(row) for row in db.execute(EXPIRED_UNPAID_FULFILLMENT, (now,)))
            for row in db.execute('SELECT owner,id,stage,ready_at,product FROM web_fulfillment_orders'):
                relation = (row['owner'], row['id'])
                known_orders.add(relation)
                if relation in abandoned:
                    continue
                if row['product'] == 'animation' and relation in notices:
                    slots = db.execute('''SELECT s.asset AS output,s.ready_at,i.asset AS input FROM web_fulfillment_slots s
                        JOIN web_fulfillment_inputs i ON (i.order_id,i.slot)=(s.order_id,s.slot)
                        WHERE s.order_id=? AND s.state='ready' ''', (row['id'],))
                    for slot in slots:
                        for asset, due in ((slot['input'],slot['ready_at']), (slot['output'],slot['ready_at']+RESULT_WINDOW)):
                            if now >= due:
                                finished_animation[(*relation,asset)] = due
                            else:
                                outputs.add((*relation,asset))
                if row['stage'] != 'ready' or row['ready_at'] is None or relation in notices and deadlines[relation] is None:
                    open_orders.add(relation)
                else:
                    legacy_seconds = image_seconds if row['product'] in ('photosession','custom_order') else audiovisual_seconds
                    if now < deadlines.get(relation, row['ready_at'] + legacy_seconds):
                        for item in db.execute('SELECT asset FROM web_fulfillment_slots WHERE order_id=? AND state=\'ready\'', (row['id'],)):
                            outputs.add((*relation, item['asset']))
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
            due = finished_animation.get((*relation,row['id']))
            if due is not None:
                ready[ref] = (digest(row['owner_id']), 'animation', due)
            elif relation not in known_orders or relation in active or (*relation, row['id']) in outputs:
                held.add(ref)
            elif relation in abandoned or relation in notices and deadlines[relation] is not None:
                ready[ref] = (digest(row['owner_id']), notices[relation][1], deadlines[relation])
    return held, ready


def minimize_unpaid_drafts(database, registry, *, now, products, held):
    """Clear only data of v2 drafts with no financial or provider dependency."""
    approved = tuple(sorted(set(products) & PRODUCTS))
    if not approved:
        return 0
    product_filter = ' AND n.product IN (' + ','.join('?' for _ in approved) + ')'
    protected = set()
    if held:
        with closing(_reader(registry)) as db:
            protected = {(row['owner_id'], row['order_id']) for row in db.execute('''
                SELECT id,owner_id,order_id FROM media_objects WHERE owner_namespace='account' ''')
                         if digest(PREFIX + row['id']) in held}
    product_filter += ''' AND NOT EXISTS(SELECT 1 FROM web_held_orders h
                         WHERE (h.owner,h.order_id)=(n.owner,n.order_id))'''
    resolved = Path(database).resolve(strict=True)
    with closing(sqlite3.connect(resolved.as_uri() + '?mode=rw', uri=True, timeout=3)) as db, db:
        db.execute('PRAGMA secure_delete=ON')
        db.execute('BEGIN IMMEDIATE')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        service_fields = {row[1] for row in db.execute('PRAGMA table_info(web_service_drafts)')}
        if not {'web_media_delivery', 'web_checkout_drafts'} <= tables or 'discarded_at' not in service_fields:
            return 0
        db.execute('CREATE TEMP TABLE web_held_orders(owner TEXT, order_id TEXT, PRIMARY KEY(owner,order_id)) WITHOUT ROWID')
        db.executemany('INSERT INTO web_held_orders VALUES(?,?)', protected)
        expired_services = db.execute('''UPDATE web_service_drafts SET discarded_at=?, details='',occasion='',style='',
                lyrics=NULL,tags=NULL,title=NULL,source_work=NULL,source_draft=NULL,audio_work=NULL,
                source_bound_at=NULL,audio_bound_at=NULL WHERE discarded_at IS NULL AND (owner,id) IN ('''
                                      + EXPIRED_UNPAID_SERVICE + product_filter + ')',
                                      (now, now - UNPAID_SERVICE_WINDOW, *approved)).rowcount
        if not {'web_postcards', 'web_postcard_jobs'} <= tables:
            return expired_services
        editor_fields = {row[1] for row in db.execute('PRAGMA table_info(web_postcards)')}
        design_assign = ',card_design=NULL' if 'card_design' in editor_fields else ''
        design_condition = ' OR card_design IS NOT NULL' if design_assign else ''
        if 'blank_caption' in editor_fields:
            design_assign += ',blank_caption=0'
        expired_editors = db.execute('''UPDATE web_postcards AS c SET wish='',photo='',photo_sha256=NULL,photo_size=NULL'''
              + design_assign + '''
              WHERE (wish!='' OR photo!='' OR photo_sha256 IS NOT NULL OR photo_size IS NOT NULL'''
              + design_condition + ''')
                AND (c.owner,c.id) IN (''' + EXPIRED_UNPAID_EDITOR + product_filter + ''')
                AND NOT EXISTS(SELECT 1 FROM web_service_drafts d
                    WHERE d.owner=c.owner AND d.source_draft=c.id AND d.stage!='ready') RETURNING id''',
            (now, *approved)).fetchall()
        if expired_editors and 'checksum' in {row[1] for row in db.execute('PRAGMA table_info(web_postcard_materials)')}:
            db.executemany('UPDATE web_postcard_materials SET checksum=NULL,size=NULL WHERE draft_id=?', expired_editors)
        expired_fulfillment = 0
        if {'web_fulfillment_orders','web_fulfillment_slots'} <= tables:
            expired_fulfillment = db.execute('''UPDATE web_fulfillment_orders SET stage='expired',details=''
                WHERE stage='draft' AND (owner,id) IN (''' + EXPIRED_UNPAID_FULFILLMENT + product_filter + ')',
                                             (now, *approved)).rowcount
        return len(expired_editors) + expired_services + expired_fulfillment


def pending_web_refs(database, registry, *, now, image_seconds=RESULT_WINDOW, audiovisual_seconds=LEGACY_WEB_AUDIO_WINDOW):
    return web_retention_snapshot(database, registry, now=now, image_seconds=image_seconds,
                                  audiovisual_seconds=audiovisual_seconds)[0]
