"""Bounded automatic cleanup of registered media with conservative live dependency checks."""
import argparse
from collections import Counter
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import time

from media_lifecycle_graph import dependency_snapshot, sanitize_database
from media_lifecycle_runtime import (APPLY, GRACE, RETRY, STATE, ManagedLedger, _exclusive, _lock, digest, operation_hash)
from media_legacy_plan import _protected, _read
from media_retention import PRODUCTS, RetentionError

OVERDUE_MARGIN = 3600


def current_fsm(path, expected_pid):
    endpoint = path.with_suffix(path.suffix + '.sock')
    _protected(path)
    started = time.time()
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(4)
        channel.connect(str(endpoint))
        channel.sendall(b'snapshot\n')
        with channel.makefile('rb') as reply:
            summary = json.loads(reply.readline(4096))
    result = _read(path)
    if (summary.get('complete') is not True or result.get('complete') is not True
            or result.get('process') != expected_pid or result.get('fence_scope') != digest(os.environ.get(STATE, ''))
            or not int(started) <= result['observed_at'] <= int(time.time())):
        raise RetentionError('Live process did not confirm a complete FSM snapshot')
    return set(result['managed'])


def load_approval(path, *, now):
    proof = _read(path)
    fields = {'max_tested', 'reviewed_products', 'writer_fence_verified', 'conditional_buckets', 'exclusive_bucket_policies', 'approved_at'}
    if (set(proof) != fields or proof['max_tested'] != ['image', 'audio', 'video']
            or proof['writer_fence_verified'] is not True or type(proof['approved_at']) is not int
            or not 0 <= now - proof['approved_at'] < 30 * 86400
            or not isinstance(proof['reviewed_products'], list) or not proof['reviewed_products']
            or not set(proof['reviewed_products']) <= PRODUCTS or not isinstance(proof['conditional_buckets'], list)
            or not all(isinstance(bucket, str) and bucket for bucket in proof['conditional_buckets'])
            or not isinstance(proof['exclusive_bucket_policies'], dict)
            or not all(isinstance(key, str) and isinstance(value, str) and len(value) == 64
                       and set(value) <= set('0123456789abcdef')
                       for key, value in proof['exclusive_bucket_policies'].items())):
        raise RetentionError('A current verified deployment approval is required')
    return proof


def _status(db, ledger, item, source_edges, live, products, now, order_created, web_ready):
    key = item['ref']
    if key in live or db.execute('SELECT 1 FROM managed_holds WHERE ref=?', (key,)).fetchone():
        return 'held', None
    groups = ledger.delivery_groups(db, key)
    if not groups:
        if web := web_ready.get(key):
            if web[0] != item['owner'] or source_edges.get(key):
                return 'dependent', None
            if web[1] not in products:
                return 'waiting', None
            return ('eligible' if item['next_attempt'] <= now else 'deferred'), web[2]
        return 'no_delivery', None
    if any(row['expected'] != row['received'] or row['finished'] is None for row in groups):
        return 'incomplete_delivery', None
    contract = db.execute('SELECT cutoff FROM managed_retention_contracts WHERE ref=?', (key,)).fetchone()
    last_due = 0
    for row in groups:
        birth = order_created.get((row['product'], row['operation']))
        current = contract is not None and birth is not None and birth >= contract['cutoff']
        due = row['finished'] + GRACE
        if current and row['expires_at'] is not None:
            if row['output']:
                due = row['expires_at']
            elif row['consumable']:
                due = row['finished']
        if row['product'] not in products or now < due:
            return 'waiting', None
        last_due = max(last_due, due)
    completed = {(row['product'], row['operation']) for row in groups}
    # Studio job receipts are material delivery to the admin, not closure of a project.
    if all(product == 'multstudio' for product, _ in completed) and not any(
            db.execute('SELECT 1 FROM manual_cases WHERE product=? AND operation=?', pair).fetchone()
            for pair in completed):
        return 'dependent', None
    if source_edges.get(key, set()) - completed:
        return 'dependent', None
    return ('eligible' if item['next_attempt'] <= now else 'deferred'), last_due


def _event(db, ref, action, now):
    return db.execute('INSERT INTO managed_events(ref,action,observed) VALUES(?,?,?)', (ref, action, now)).lastrowid


def sweep(ledger, source_edges, live, products, backends, now, *, apply=False, limit=8, publish_checkpoint=None,
          order_created=None, web_ready=None, refresh=None, stopping=None, only_refs=None):
    """Must run under the coordinated writer fence when apply=True."""
    if not 1 <= limit <= 25:
        raise ValueError('Unsafe cleanup batch size')
    if apply and (os.environ.get(APPLY) != 'true' or not products or not _exclusive.get()):
        raise RetentionError('Permanent media deletion is disabled')
    counts = Counter()
    order_created = {} if order_created is None else order_created
    web_ready = {} if web_ready is None else web_ready
    with ledger._connection() as db:
        items = db.execute("SELECT * FROM managed_objects WHERE state!='deleted' ORDER BY next_attempt,created,ref").fetchall()
    for item in items:
        if counts['attempted'] >= limit or apply and stopping is not None and stopping():
            break
        ref = item['ref']
        if only_refs is not None and ref not in only_refs:
            continue
        with ledger._write() as db:
            current = db.execute('SELECT * FROM managed_objects WHERE ref=?', (ref,)).fetchone()
            if current['state'] == 'deleted':
                continue
            status, due = _status(db, ledger, current, source_edges, live, products, now, order_created, web_ready)
            counts[status] += 1
            if due is not None and now - due >= OVERDUE_MARGIN:
                counts['overdue'] += 1
            remover = backends.get(current['store'])
            if status != 'eligible' or remover is None:
                if status == 'eligible':
                    counts['unsupported'] += 1
                continue
            if not apply:
                continue
            if refresh is not None:
                latest_edges, latest_live, latest_births, latest_web = refresh()
                if stopping is not None and stopping():
                    break
                if _status(db, ledger, current, latest_edges, latest_live, products, now, latest_births, latest_web)[0] != 'eligible':
                    counts['changed_dependency'] += 1
                    continue
            attempts = current['attempts'] + 1
            delay = RETRY[min(attempts - 1, len(RETRY) - 1)]
            db.execute("UPDATE managed_objects SET state='fenced',next_attempt=?,attempts=? WHERE ref=?",
                       (now + delay, attempts, ref))
            _event(db, ref, 'attempted', now)
        if publish_checkpoint is not None:
            publish_checkpoint()
        counts['attempted'] += 1
        try:
            outcome = remover(current['locator'], json.loads(current['generation']))
        except Exception:
            outcome = False
        removed = outcome is True or outcome in ('absence_verified', 'deleted_and_verified')
        with ledger._write() as db:
            if removed:
                db.execute("UPDATE managed_objects SET state='deleted',locator=NULL,generation=NULL WHERE ref=?", (ref,))
            event = _event(db, ref, 'deleted' if removed else 'retry', int(time.time()) if refresh else now)
            if removed:
                identity = json.loads(current['generation'])
                method = outcome if type(outcome) is str else 'absence_or_exact_verification'
                db.execute('INSERT INTO managed_deletion_evidence VALUES(?,?,?,?)',
                           (event, current['store'], identity.get('size', 0) if method == 'deleted_and_verified' else 0, method))
        if removed and publish_checkpoint is not None:
            publish_checkpoint()
        counts['deleted' if removed else 'retry'] += 1
    return dict(counts)


def _read_origins(ledger):
    with ledger._connection() as db:
        operations = db.execute('''SELECT DISTINCT u.product,u.operation FROM managed_uses u
            WHERE NOT EXISTS (SELECT 1 FROM managed_uses v JOIN managed_objects a ON v.ref=a.ref
                WHERE v.product=u.product AND v.operation=u.operation AND a.state!='deleted')''').fetchall()
        blocked = db.execute("SELECT ref FROM managed_objects WHERE state!='retained'").fetchall()
    return set(map(tuple, operations)), {row[0] for row in blocked}


def clean_metadata(path, ledger):
    operations, blocked = _read_origins(ledger)
    if not operations:
        return 0
    path = Path(path)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=rw', uri=True, timeout=5)) as db:
        with db:
            db.execute('BEGIN IMMEDIATE')
            # Runtime states stay intact. Old backups use a stricter check on every tombstone.
            with ledger._connection() as registry:
                studio_closed = dict(registry.execute('SELECT operation,fingerprint FROM studio_closures'))
            return sanitize_database(db, operations, eligible_refs=blocked, studio_closed=studio_closed)


def web_file_backends(roots, studio):
    from media_lifecycle_web import local_web_store
    from media_retention_storage import exact_local_remover

    known_roots = [studio.resolve(strict=True)] if studio is not None else []
    stores = {}
    for root in roots:
        store = local_web_store(root)
        if any(root.is_relative_to(known) or known.is_relative_to(root) for known in known_roots):
            raise RetentionError('Web media roots must be distinct and must not overlap studio')
        stores[store] = exact_local_remover(root, evidence=True)
        known_roots.append(root)
    return stores


def backends(config, proof, stack, studio):
    from legacy_media import BUCKET, configured_bucket
    from legacy_photo_recovery import signed_legacy_sdk
    from media_retention_storage import exact_local_remover, exact_s3_remover
    from private_media import storage_client

    result = {}
    if configured_bucket(config):
        sdk = stack.enter_context(closing(signed_legacy_sdk(config)))
        if BUCKET in proof['conditional_buckets']:
            result['s3:'+BUCKET] = exact_s3_remover(sdk, BUCKET, conditional_verified=True, evidence=True)
    if (config.private_media_bucket and config.private_media_bucket in proof['conditional_buckets']
            and config.private_media_bucket != BUCKET
            and config.private_media_access_key_id and config.private_media_secret_access_key):
        sdk = stack.enter_context(closing(storage_client(config)))
        bucket = config.private_media_bucket
        result['s3:'+bucket] = exact_s3_remover(sdk, bucket, conditional_verified=True, evidence=True)
    if studio is not None:
        result['local'] = exact_local_remover(studio, evidence=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--fsm', type=Path, required=True)
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--approval', type=Path)
    parser.add_argument('--studio', type=Path)
    parser.add_argument('--web-db', type=Path)
    parser.add_argument('--web-media-registry', type=Path)
    parser.add_argument('--web-files', type=Path, action='append', default=[])
    parser.add_argument('--limit', type=int, default=8)
    parser.add_argument('--time-budget', type=int, default=30)
    parser.add_argument('--pause-file', type=Path)
    parser.add_argument('--subject-case', help='Exact reviewed media case UUID')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    from config import Config

    try:
        if not 1 <= args.time_budget <= 120:
            raise RetentionError('Unsafe cleanup time budget')
        if args.apply and (os.environ.get(APPLY) != 'true' or args.approval is None):
            raise RetentionError('Permanent media deletion is disabled')
        if (args.web_db is None) != (args.web_media_registry is None):
            raise RetentionError('Web dependencies require both the orders and media registry databases')
        if args.web_files and args.web_db is None:
            raise RetentionError('Web filesystem cleanup requires both metadata sources')
        web_stores = web_file_backends(args.web_files, args.studio) if args.web_files else {}
        ledger = ManagedLedger(os.environ[STATE])
        with _lock(exclusive=True), ExitStack() as stack:
            if args.apply:
                ledger.verify_checkpoint()
            now = int(time.time())
            proof = load_approval(args.approval, now=now) if args.approval else None
            stores = backends(Config.from_env(), proof, stack, args.studio) | web_stores if args.apply else {}
            with ledger._connection() as db:
                studio_closed = dict(db.execute('SELECT operation,fingerprint FROM studio_closures'))
                custom_births = {('custom_order', key): opened for key, opened in
                                 db.execute('SELECT operation,opened FROM manual_case_opening')}
            deadline = time.monotonic() + args.time_budget

            def stopping():
                return time.monotonic() >= deadline or args.pause_file is not None and os.path.lexists(args.pause_file)

            def refresh():
                live = current_fsm(args.fsm, args.pid)
                web_ready = {}
                if args.web_db is not None:
                    from media_lifecycle_web import web_retention_snapshot

                    web_live, web_ready = web_retention_snapshot(args.web_db, args.web_media_registry, now=int(time.time()))
                    live.update(web_live)
                edges, births = dependency_snapshot(args.db, studio_closed)
                births.update(custom_births)
                return edges, live, births, web_ready

            only_refs = None
            if args.subject_case:
                from media_subject_execution import case_scope

                only_refs = case_scope(ledger, args.subject_case, apply_at=now if args.apply else None)
            edges, live, births, web_ready = refresh()
            products = PRODUCTS if proof is None else set(proof['reviewed_products'])
            counts = sweep(ledger, edges, live, products, stores,
                           now, apply=args.apply, limit=args.limit,
                           publish_checkpoint=ledger.publish_checkpoint if args.apply else None,
                           order_created=births, web_ready=web_ready, refresh=refresh, stopping=stopping, only_refs=only_refs)
            if args.subject_case:
                print(json.dumps({'status': 'applied' if args.apply else 'dry_run', **counts}, sort_keys=True))
                return int(bool(counts.get('retry')))
            if args.apply and not stopping():
                counts['rows_minimized'] = clean_metadata(args.db, ledger)
                if args.web_db is not None:
                    from media_lifecycle_web import minimize_unpaid_drafts

                    with ledger._connection() as db:
                        held = {row[0] for row in db.execute('SELECT DISTINCT ref FROM managed_holds')}
                    counts['web_abandoned_minimized'] = minimize_unpaid_drafts(
                        args.web_db, args.web_media_registry, now=now, products=products, held=held)
            remaining = sweep(ledger, edges, live, products, stores, now, order_created=births, web_ready=web_ready)
            from legacy_media import BUCKET

            verified = set(proof['conditional_buckets']) if proof else set()
            with ledger._write() as db:
                db.execute('''INSERT INTO managed_cleanup_alert(singleton,observed,overdue,enabled) VALUES(1,?,?,?)
                    ON CONFLICT(singleton) DO UPDATE SET observed=excluded.observed, overdue=excluded.overdue,
                    enabled=excluded.enabled''', (int(time.time()), remaining.get('overdue', 0),
                    int(args.apply and not (args.pause_file and os.path.lexists(args.pause_file)))))
                db.execute('INSERT OR REPLACE INTO managed_scheduler_status VALUES(1,?,?,?,?,?,?)',
                           (int(time.time()), 'paused' if args.pause_file and os.path.lexists(args.pause_file)
                            else 'apply' if args.apply else 'observe', remaining.get('eligible', 0),
                            remaining.get('unsupported', 0) if args.apply else 0, int(BUCKET in verified),
                            int('wish-bot-private-media' in verified)))
        print(json.dumps({'status': 'applied' if args.apply else 'dry_run', **counts}, sort_keys=True))
        return int(bool(counts.get('retry')))
    except BlockingIOError:
        print(json.dumps({'status': 'busy'}))
        return 0
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        print(json.dumps({'status': 'blocked'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
