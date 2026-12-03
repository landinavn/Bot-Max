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

from media_lifecycle_graph import dependencies, sanitize_database
from media_lifecycle_runtime import (APPLY, GRACE, RETRY, STATE, ManagedLedger, _exclusive, _lock, digest, operation_hash)
from media_legacy_plan import _protected, _read
from media_retention import PRODUCTS, RetentionError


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


def _status(db, ledger, item, source_edges, live, products, now):
    key = item['ref']
    if key in live or db.execute('SELECT 1 FROM managed_holds WHERE ref=?', (key,)).fetchone():
        return 'held'
    groups = ledger.delivery_groups(db, key)
    if not groups:
        return 'no_delivery'
    if any(row['expected'] != row['received'] or row['finished'] is None for row in groups):
        return 'incomplete_delivery'
    if any(row['product'] not in products or now < row['finished'] + GRACE for row in groups):
        return 'waiting'
    completed = {(row['product'], row['operation']) for row in groups}
    # Studio job receipts are material delivery to the admin, not closure of a project.
    if all(product == 'multstudio' for product, _ in completed) and not any(
            db.execute('SELECT 1 FROM manual_cases WHERE product=? AND operation=?', pair).fetchone()
            for pair in completed):
        return 'dependent'
    if source_edges.get(key, set()) - completed:
        return 'dependent'
    return 'eligible' if item['next_attempt'] <= now else 'deferred'


def _event(db, ref, action, now):
    db.execute('INSERT INTO managed_events(ref,action,observed) VALUES(?,?,?)', (ref, action, now))


def sweep(ledger, source_edges, live, products, backends, now, *, apply=False, limit=8, publish_checkpoint=None):
    """Must run under the coordinated writer fence when apply=True."""
    if not 1 <= limit <= 25:
        raise ValueError('Unsafe cleanup batch size')
    if apply and (os.environ.get(APPLY) != 'true' or not products or not _exclusive.get()):
        raise RetentionError('Permanent media deletion is disabled')
    counts = Counter()
    with ledger._connection() as db:
        items = db.execute("SELECT * FROM managed_objects WHERE state!='deleted' ORDER BY next_attempt,created,ref").fetchall()
    for item in items:
        if counts['attempted'] >= limit:
            break
        ref = item['ref']
        with ledger._write() as db:
            current = db.execute('SELECT * FROM managed_objects WHERE ref=?', (ref,)).fetchone()
            if current['state'] == 'deleted':
                continue
            status = _status(db, ledger, current, source_edges, live, products, now)
            counts[status] += 1
            remover = backends.get(current['store'])
            if status != 'eligible' or remover is None:
                if status == 'eligible':
                    counts['unsupported'] += 1
                continue
            if not apply:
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
            removed = remover(current['locator'], json.loads(current['generation'])) is True
        except Exception:
            removed = False
        with ledger._write() as db:
            if removed:
                db.execute("UPDATE managed_objects SET state='deleted',locator=NULL,generation=NULL WHERE ref=?", (ref,))
            _event(db, ref, 'deleted' if removed else 'retry', now)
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


def backends(config, proof, stack, studio):
    from legacy_media import BUCKET, configured_bucket
    from legacy_photo_recovery import signed_legacy_sdk
    from media_retention_storage import exact_local_remover, exact_s3_remover
    from private_media import storage_client

    result = {}
    if configured_bucket(config):
        sdk = stack.enter_context(closing(signed_legacy_sdk(config)))
        result['s3:'+BUCKET] = exact_s3_remover(sdk, BUCKET, conditional_verified=BUCKET in proof['conditional_buckets'],
                                                exclusive_policy=proof['exclusive_bucket_policies'].get(BUCKET))
    if (config.private_media_bucket and config.private_media_bucket != BUCKET
            and config.private_media_access_key_id and config.private_media_secret_access_key):
        sdk = stack.enter_context(closing(storage_client(config)))
        bucket = config.private_media_bucket
        result['s3:'+bucket] = exact_s3_remover(sdk, bucket, conditional_verified=bucket in proof['conditional_buckets'],
                                                exclusive_policy=proof['exclusive_bucket_policies'].get(bucket))
    if studio is not None:
        result['local'] = exact_local_remover(studio)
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
    parser.add_argument('--limit', type=int, default=8)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    from config import Config

    try:
        if args.apply and (os.environ.get(APPLY) != 'true' or args.approval is None):
            raise RetentionError('Permanent media deletion is disabled')
        if (args.web_db is None) != (args.web_media_registry is None):
            raise RetentionError('Web dependencies require both the orders and media registry databases')
        ledger = ManagedLedger(os.environ[STATE])
        with _lock(exclusive=True), ExitStack() as stack:
            if args.apply:
                ledger.verify_checkpoint()
            now = int(time.time())
            live = current_fsm(args.fsm, args.pid)
            if args.web_db is not None:
                from media_lifecycle_web import pending_web_refs

                live.update(pending_web_refs(args.web_db, args.web_media_registry, now=now))
            proof = load_approval(args.approval, now=now) if args.approval else None
            stores = backends(Config.from_env(), proof, stack, args.studio) if args.apply else {}
            with ledger._connection() as db:
                studio_closed = dict(db.execute('SELECT operation,fingerprint FROM studio_closures'))
            counts = sweep(ledger, dependencies(args.db, studio_closed), live,
                           PRODUCTS if proof is None else set(proof['reviewed_products']), stores,
                           now, apply=args.apply, limit=args.limit,
                           publish_checkpoint=ledger.publish_checkpoint if args.apply else None)
            if args.apply:
                counts['rows_minimized'] = clean_metadata(args.db, ledger)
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
