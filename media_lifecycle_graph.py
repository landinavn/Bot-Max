"""Project current dependencies from the business database, including legacy schemas."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from media_lifecycle_runtime import digest, normalized_refs, operation_hash
from private_media_migration import _identifier

# Per-order fields that can be minimized after the delivery window. Financial columns are excluded.
SCRUB = {
    'postcard_requests': {'data': '{}', 'result_url': None},
    'photo_orders': {'photo': None, 'photo_json': None, 'reference_url': None, 'birthday_number': None, 'style': None},
    'photo_results': {'image_url': ''},
    'commercial_photo_slots': {},
    'musical_orders': {'image_url': '', 'audio_url': '', 'result_url': None, 'draft': '{}'},
    'animation_jobs': {'image_url': '', 'video_url': None},
    'cartoon_orders': {'result_url': None, 'fsm_data': None, 'fsm_state': None},
    'pending_videos': {'avatar_url': '', 'song_url': '', 'result_url': None},
    'ded_moroz_orders': {'details': '{}', 'text': None, 'photo_path': None, 'photo_url': None, 'audio_path': None,
                          'audio_url': None, 'speech_provider_url': None, 'approved_audio_path': None,
                          'approved_audio_url': None, 'video_url': None, 'raw_path': None, 'output_path': None,
                          'output_url': None, 'edit_details': None, 'edit_field': None},
    'ded_moroz_audio_versions': {'text': '', 'provider_url': '', 'path': None, 'public_url': None,
                                  'submitted_text': None, 'details': None},
    'ded_moroz_mobile_jobs': {'source_path': None, 'path': None, 'url': None},
    'cartoon_assets': {'public_url': None, 'source_url': None, 'metadata': '{}'},
    'cartoon_jobs': {'result_url': None},
    'cartoon_projects': {}, 'cartoon_episodes': {}, 'cartoon_characters': {}, 'cartoon_scenes': {}, 'cartoon_versions': {},
    # Keep inputs/lyrics needed by an unused contractual regeneration right.
    'audio_orders': {'preview_url': None, 'tracks_json': None, 'previous_tracks_json': None},
}


def _rows(db):
    db.row_factory = sqlite3.Row
    for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        for row in db.execute(f'SELECT * FROM {_identifier(table)}'):
            yield table, dict(row)


def _done(table, row, photos, santa):
    status = row.get('status')
    order = row.get('order_id')
    user = row.get('user_id')
    if table == 'postcard_requests' and status == 'delivered':
        return 'postcards', row.get('request_id'), user
    if table == 'photo_orders' and status == 'paid' and row.get('generation_status') == 'completed':
        return 'photosession', order, user
    if table in {'photo_results', 'commercial_photo_slots'} and order in photos:
        if table != 'photo_results' or row.get('delivered') == 1:
            return 'photosession', order, photos[order]
    if table == 'audio_orders' and row.get('delivered') == 1 and not row.get('running'):
        if status == 'paid' or row.get('free_access') == 1:
            return 'song', order, user
    if table == 'musical_orders' and status == 'paid' and row.get('delivered') == 1 and not row.get('running'):
        return 'musical_card', order, user
    if table == 'cartoon_orders' and status == 'completed':
        return 'cartoon', order, user
    if table == 'pending_videos' and status == 'completed':
        return ('musical_card' if row.get('render_kind') == 'musical' else 'cartoon'), str(row.get('id')), user
    if table == 'animation_jobs' and status == 'delivered' and not row.get('running'):
        return 'animation', row.get('job_id'), user
    if table == 'ded_moroz_orders' and row.get('id') in santa:
        return 'ded_moroz', row['id'], user
    if table in {'ded_moroz_audio_versions', 'ded_moroz_mobile_jobs'} and order in santa:
        mob_done = table != 'ded_moroz_mobile_jobs' or (status == 'done' and row.get('notified') == 1)
        if mob_done:
            return 'ded_moroz', order + ':mobile' if table == 'ded_moroz_mobile_jobs' else order, santa[order]
    return None


def _refs(table, row):
    from urllib.parse import quote

    for key, value in row.items():
        if not isinstance(value, str) or not value:
            continue
        yield from normalized_refs(value)
        if table in {'cartoon_assets', 'ded_moroz_orders', 'ded_moroz_audio_versions', 'ded_moroz_mobile_jobs'}:
            if key == 'path' or key.endswith('_path'):
                yield 'studio-local:' + value
        if table == 'commercial_photo_slots' and key == 'object_key':
            yield 'legacy:' + quote(value, safe='/')


def studio_fingerprint(db, project):
    import json

    snapshots = []
    queries = (
        ('cartoon_projects', 'id=?'), ('cartoon_assets', 'project_id=?'), ('cartoon_jobs', 'project_id=?'),
        ('cartoon_characters', 'project_id=?'), ('cartoon_episodes', 'project_id=?'),
        ('cartoon_scenes', 'episode_id IN (SELECT id FROM cartoon_episodes WHERE project_id=?)'),
    )
    for table, clause in queries:
        rows = [tuple(row) for row in db.execute(f'SELECT * FROM {table} WHERE {clause} ORDER BY id', (project,))]
        snapshots.append(rows)
    return digest(json.dumps(snapshots, ensure_ascii=True, separators=(',', ':')))


def _business_rows(db, studio_closed=frozenset()):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    photos = {order: user for order, user in db.execute('''SELECT order_id,user_id FROM photo_orders
              WHERE status='paid' AND generation_status='completed' ''')} if 'photo_orders' in tables else {}
    santa = dict(db.execute("SELECT id,user_id FROM ded_moroz_orders WHERE status='done' AND notified=1")) \
        if 'ded_moroz_orders' in tables else {}
    projects = {}
    entities = {}
    if studio_closed and 'cartoon_projects' in tables:
        for project, owner in db.execute('SELECT id,owner_id FROM cartoon_projects'):
            op = operation_hash('multstudio', project, owner)
            if op in studio_closed and studio_fingerprint(db, project) == studio_closed[op]:
                projects[project] = owner
        for table in ('cartoon_episodes', 'cartoon_characters'):
            if table in tables:
                entities.update(db.execute(f'SELECT id,project_id FROM {table}'))
        if 'cartoon_scenes' in tables:
            entities.update((scene, entities.get(episode)) for scene, episode in
                            db.execute('SELECT id,episode_id FROM cartoon_scenes'))
    for table, row in _rows(db):
        completed = _done(table, row, photos, santa)
        identity = (completed[0], operation_hash(*completed)) if completed and all(completed) else None
        if identity is None and projects and table.startswith('cartoon_') and table != 'cartoon_orders':
            project = (row.get('id') if table == 'cartoon_projects' else row.get('project_id')
                       or entities.get(row.get('entity_id') or row.get('id') or row.get('scene_id')))
            if project in projects:
                candidate = operation_hash('multstudio', project, projects[project])
                if candidate in studio_closed:
                    identity = 'multstudio', candidate
        yield table, row, identity


ORDER_TABLES = {'postcard_requests', 'photo_orders', 'audio_orders', 'musical_orders', 'cartoon_orders',
                'cartoon_projects'}


def _created(value):
    if type(value) is int and value > 0:
        return value
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return int(stamp.replace(tzinfo=timezone.utc).timestamp() if stamp.tzinfo is None else stamp.timestamp())


def dependency_snapshot(path, studio_closed=frozenset()):
    rows = defaultdict(set)
    births = {}
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        paid_parents = {}
        for table in ('animation_orders', 'ded_moroz_payments'):
            if table in tables:
                for order, owner, created in db.execute(f'SELECT order_id,user_id,created_at FROM {_identifier(table)}'):
                    paid_parents[table, order, owner] = _created(created)
        for table, row, identity in _business_rows(db, studio_closed):
            if identity is not None and table in ORDER_TABLES and (created := _created(row.get('created_at'))) is not None:
                births[identity] = min(created, births.get(identity, created))
            if identity is not None and table == 'animation_jobs':
                date = paid_parents.get(('animation_orders', row.get('order_id'), row.get('user_id')))
                if date is not None:
                    births[identity] = date
            if identity is not None and table == 'ded_moroz_orders':
                date = paid_parents.get(('ded_moroz_payments', row.get('payment_order_id'), row.get('user_id')))
                if date is not None and (created := _created(row.get('created_at'))) is not None:
                    births[identity] = min(date, created)
            for reference in _refs(table, row):
                rows[digest(reference)].add(identity)
    return rows, births


def dependencies(path, studio_closed=frozenset()):
    return dependency_snapshot(path, studio_closed)[0]


def _primary_columns(db, table):
    return [column[1] for column in db.execute('PRAGMA table_info(' + _identifier(table) + ')') if column[5]]


def sanitize_database(db, operations, *, blocked_refs=frozenset(), eligible_refs=None, studio_closed=frozenset()):
    """Remove only authorized terminal fields; fail if an old backup would revive an active dependency."""
    db.execute('PRAGMA secure_delete=ON')
    changes = []
    for table, row, identity in _business_rows(db, studio_closed):
        if table == 'shared_images' and blocked_refs.intersection(digest(ref) for ref in _refs(table, row)):
            # share_ issuance and reading were retired in PR 310; the row is not a purchase record.
            changes.append(('DELETE FROM shared_images WHERE token=?', (row['token'],)))
            continue
        hit = blocked_refs.intersection(digest(ref) for ref in _refs(table, row))
        if (hit or (identity in operations)) and (not identity or table not in SCRUB):
            raise ValueError('Restored database still has an unresolved media dependency')
        if identity not in operations and not hit:
            continue
        clean = {column: value for column, value in SCRUB[table].items() if column in row and row[column] != value}
        if table == 'cartoon_assets' and not row['path'].startswith('retired/'):
            clean['path'] = 'retired/' + digest(row['path'])
        if identity and identity[0] == 'multstudio':
            import json

            def redact(value):
                if isinstance(value, dict):
                    return {key: redact(item) for key, item in value.items()}
                if isinstance(value, list):
                    return [redact(item) for item in value]
                if isinstance(value, str) and any(digest(ref) in (eligible_refs or blocked_refs)
                                                  for ref in normalized_refs(value)):
                    return None
                return value

            for key in ('spec', 'snapshot'):
                if key in row and isinstance(row[key], str):
                    original = json.loads(row[key])
                    trimmed = redact(original)
                    if trimmed != original:
                        clean[key] = json.dumps(trimmed, ensure_ascii=False)
        if table == 'commercial_photo_slots' and not row['object_key'].startswith('retired/'):
            clean['object_key'] = 'retired/' + digest(row['object_key'])
        if table == 'audio_orders' and row.get('regeneration_used') == 1:
            clean.update({k: v for k, v in {'details': '', 'prompt': '', 'style': None, 'lyrics': None}.items()
                          if k in row and row[k] != v})
        if eligible_refs is not None and set(digest(ref) for ref in _refs(table, row)) - eligible_refs:
            continue
        if not clean:
            continue
        keys = _primary_columns(db, table)
        if not keys:
            raise ValueError('Cleanup requires a stable row identity')
        where = ' AND '.join(_identifier(key)+'=?' for key in keys)
        assignments = ','.join(_identifier(key)+'=?' for key in clean)
        changes.append((f'UPDATE {_identifier(table)} SET {assignments} WHERE {where}',
                        (*clean.values(), *(row[key] for key in keys))))
        if hit:
            row.update(clean)
            if blocked_refs.intersection(digest(ref) for ref in _refs(table, row)):
                raise ValueError('Restored database would re-expose retired media')
    for query, values in changes:
        db.execute(query, values)
    return len(changes)
