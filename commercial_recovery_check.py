"""Produce sanitized commercial release checks. No payment or generative API calls."""

import argparse
import asyncio
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import aiohttp

import commercial_recovery as recovery
from config import Config
import legacy_media


# These queries expose counts only. The operator can inspect their own provider panel separately.
QUEUE_CHECKS = {
    'paid_photos_queued': ("SELECT count(*) FROM photo_orders WHERE status='paid' AND generation_status='queued'"),
    'paid_photo_slots_undelivered': ("SELECT count(*) FROM photo_results r JOIN photo_orders o ON o.order_id=r.order_id "
                                    "WHERE o.status='paid' AND r.delivered=0"),
    'song_task_saved': ("SELECT count(*) FROM audio_orders WHERE status='paid' AND delivered=0 AND job_id IS NOT NULL"),
    'song_result_saved': ("SELECT count(*) FROM audio_orders WHERE status='paid' AND delivered=0 AND tracks_json IS NOT NULL"),
    'song_unknown_submission': ("SELECT count(*) FROM audio_orders WHERE status='paid' AND delivered=0 "
                                "AND submit_started=1 AND job_id IS NULL AND tracks_json IS NULL"),
    'musical_result_saved': ("SELECT count(*) FROM musical_orders WHERE status='paid' AND delivered=0 AND result_url IS NOT NULL"),
    'cartoon_kling_task_saved': ("SELECT count(*) FROM cartoon_orders WHERE status IN ('paid','manual') AND "
                                 "json_extract(CASE WHEN json_valid(fsm_data) THEN fsm_data ELSE '{}' END, '$.cartoon_kling_task_id') IS NOT NULL"),
    'cartoon_manual': ("SELECT count(*) FROM cartoon_orders WHERE status='manual'"),
    'animation_task_saved': ("SELECT count(*) FROM animation_jobs WHERE task_id IS NOT NULL AND status!='delivered'"),
    'animation_unknown_submission': ("SELECT count(*) FROM animation_jobs WHERE status='creating' AND task_id IS NULL"),
    'ded_moroz_input': ("SELECT count(*) FROM ded_moroz_orders WHERE status='input'"),
    'ded_moroz_task_saved': ("SELECT count(*) FROM ded_moroz_orders WHERE video_id IS NOT NULL AND status!='done'"),
    'ded_moroz_unknown_submission': ("SELECT count(*) FROM ded_moroz_orders WHERE status IN ('audio_submitting','video_submitting')"),
    'studio_saved_provider': ("SELECT count(*) FROM cartoon_jobs WHERE provider_id IS NOT NULL AND status!='done'"),
    'studio_unknown_submission': ("SELECT count(*) FROM cartoon_jobs WHERE status='submitting' AND provider_id IS NULL"),
}


def queues(database_path):
    uri = Path(database_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        result = {}
        for name, sql in QUEUE_CHECKS.items():
            try:
                result[name], = db.execute(sql).fetchone()
            except sqlite3.OperationalError:
                result[name] = 'unavailable'
    return result


def settings(config):
    from handlers import EXAMPLES_DIR, MAIN_SCREEN_IMAGE, START_EXAMPLE_FILES
    from newyear_cards import load_style_reference
    from install_newyear_references import ORIGINALS
    from hashlib import sha256
    recovery.validate(config)
    reference_status = {}
    for key, (_, digest) in ORIGINALS.items():
        try:
            data = load_style_reference(key)
            reference_status[key] = bool(data) and sha256(data).hexdigest() == digest
        except (OSError, ValueError):
            reference_status[key] = False
    return {'products': sorted(recovery.products()), 'enabled_provider_routes': sorted(recovery.provider_ttls()),
            'authenticated_bucket_settings': legacy_media.configured_bucket(config),
            'menu_hero_present': (EXAMPLES_DIR / MAIN_SCREEN_IMAGE).is_file(),
            'menu_examples_present': sum((EXAMPLES_DIR / name).is_file() for name in START_EXAMPLE_FILES),
            'newyear_references_verified': reference_status}


async def storage_synthetic(config):
    from emergency_hold import _fixture
    from private_media import Access, Owner, media_scope

    if not recovery.active() or not legacy_media.configured_bucket(config):
        raise ValueError('Set the commercial mode and exact legacy storage settings')
    key = 'legacy-inputs/smoke-' + uuid4().hex + '.png'
    data = _fixture()
    stored = legacy_media.locator(config, key)
    with media_scope(Access(Owner('max', '1'))):
        with closing(legacy_media.signed_legacy_sdk(config)) as sdk:
            legacy_media.put_owned(sdk, config, key, body=io.BytesIO(data), mime='image/png', size=len(data))
            if await legacy_media.read_image(stored, 1024 * 1024) != data:
                raise ValueError('Authenticated read returned different data')
            signed = sdk.generate_presigned_url('get_object', Params={'Bucket': legacy_media.BUCKET, 'Key': key},
                                                ExpiresIn=15, HttpMethod='GET')
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            async with http.get(stored, allow_redirects=False) as response:
                if response.status != 403:
                    raise ValueError('Anonymous operation was not rejected')
            async with http.get(signed, allow_redirects=False) as response:
                if response.status != 200 or await response.read() != data:
                    raise ValueError('Signed read returned an unexpected result')
            await asyncio.sleep(17)
            async with http.get(signed, allow_redirects=False) as response:
                if response.status != 403:
                    raise ValueError('Expired signed GET was not rejected')
    return {'storage': 'pass', 'synthetic_objects_written': 1, 'provider_calls': 0}



LOOKUPS = {
    'song': ("SELECT job_id FROM audio_orders WHERE order_id=? AND status='paid'", 'ttapi'),
    'animation': ("SELECT j.task_id FROM animation_jobs j JOIN animation_orders o ON o.order_id=j.order_id WHERE j.job_id=? AND o.status='paid'", 'piapi'),
    'ded_moroz': ("SELECT o.video_id FROM ded_moroz_orders o JOIN ded_moroz_payments p ON p.order_id=o.payment_order_id AND p.user_id=o.user_id AND p.claimed_id=o.id WHERE o.id=? AND p.status='paid'", 'heygen-video'),
    'cartoon': ("SELECT fsm_data FROM cartoon_orders WHERE order_id=? AND status IN ('paid','manual','completed') AND paid_at IS NOT NULL", 'cartoon-snapshot'),
}


def recorded_tasks(database_path, product, order):
    sql, provider = LOOKUPS[product]
    uri = Path(database_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        row = db.execute(sql, (order,)).fetchone()
    if not row or not row[0]:
        return []
    if provider != 'cartoon-snapshot':
        return [(provider, row[0])]
    values = json.loads(row[0])
    tasks = []
    if values.get('cartoon_kling_task_id'):
        tasks.append(('piapi', values['cartoon_kling_task_id']))
    for shot in (values.get('cartoon_kling_story') or {}).get('shots', []):
        if shot.get('task_id'):
            tasks.append(('heygen-model', shot['task_id']))
    return list(dict.fromkeys(tasks))[:12]


async def lookup(config, database_path, product, order):
    from payment_incidents import safe_identifier
    from audio_service import fetch_song
    from heygen import HeyGenAdapter
    from video_service import _request, TASK_URL
    import httpx
    import os

    tasks = recorded_tasks(database_path, product, order)
    results = []
    for provider, task in tasks:
        identifier = safe_identifier(task)
        if not identifier:
            results.append({'provider': provider, 'state': 'invalid_saved_id'})
            continue
        try:
            if provider == 'ttapi':
                result = await fetch_song(identifier)
            elif provider == 'piapi':
                if not config.piapi_key:
                    raise ValueError('PiAPI credentials unavailable')
                async with httpx.AsyncClient(timeout=20, trust_env=False) as http:
                    response = await _request(http, 'GET', TASK_URL + '/' + identifier, config.piapi_key)
                result = response.get('data', {})
            else:
                adapter = HeyGenAdapter(os.environ.get('HEYGEN_API_KEY', ''))
                endpoint = '/v3/videos/' if provider == 'heygen-video' else '/v3/models/videos/'
                result = await adapter.request('GET', endpoint + identifier, timeout=20)
            state = result.get('status')
            allowed = {'pending', 'queued', 'processing', 'running', 'completed', 'success', 'failed', 'error', 'cancelled'}
            state = state.lower() if isinstance(state, str) else ''
            results.append({'provider': provider, 'state': state if state in allowed else 'other'})
        except Exception:
            results.append({'provider': provider, 'state': 'lookup_unavailable'})
    return {'tasks': results, 'paid_requests': 0}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument('--settings', action='store_true')
    actions.add_argument('--queues', action='store_true')
    actions.add_argument('--storage-synthetic', action='store_true')
    actions.add_argument('--lookup-existing', choices=LOOKUPS)
    cmd = parser.parse_args()
    try:
        if cmd.lookup_existing:
            from database import DATABASE_PATH
            from getpass import getpass
            import sys
            if not sys.stdin.isatty():
                raise ValueError('A protected terminal is required')
            order = getpass('Идентификатор записи (ввод скрыт): ').strip()
            if not order or len(order) > 200:
                raise ValueError('Invalid order identifier')
            result = asyncio.run(lookup(Config.from_env(), DATABASE_PATH, cmd.lookup_existing, order))
        elif cmd.queues:
            from database import DATABASE_PATH
            result = queues(DATABASE_PATH)
        else:
            config = Config.from_env()
            result = settings(config) if cmd.settings else asyncio.run(storage_synthetic(config))
        print(json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'kind': type(exc).__name__}))
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
