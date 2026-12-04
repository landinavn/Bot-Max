"""Record verified closure of a manual order or a studio project and protect exact media."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time
from uuid import UUID

from media_legacy_plan import _read
from media_lifecycle_graph import _refs, studio_fingerprint
from media_lifecycle_runtime import _lock, _ledger, digest, normalized_refs, operation_hash
from media_retention import RetentionError

REVIEW_MAX = 30 * 86400


def subject_case(ledger, action, record, now):
    """Record verified requests and local outcomes without changing deletion eligibility."""
    if not isinstance(record, dict) or record.get('identity_verified') is not True:
        raise RetentionError('The operator must verify the requester and any representative')
    case = record.get('case')
    owner = record.get('owner')
    if (not isinstance(case, str) or str(UUID(case)) != case or not isinstance(owner, (int, str))
            or type(owner) is bool or not re.fullmatch(r'[A-Za-z0-9._:-]{1,160}', str(owner))):
        raise RetentionError('Invalid opaque reference or owner')
    hashed_owner = digest(str(owner))
    with ledger._write() as db:
        prior = db.execute('SELECT owner_digest,state FROM managed_subject_cases WHERE case_ref=?', (case,)).fetchone()
        if prior and prior['owner_digest'] != hashed_owner:
            raise RetentionError('Case ownership changed')
        if action == 'receive':
            raw = record.get('references', [])
            if not isinstance(raw, list) or not 1 <= len(raw) <= 100:
                raise RetentionError('Identify the reviewed media objects')
            refs = {digest(ref) for ref in normalized_refs(raw)}
            if not refs:
                raise RetentionError('Identify an exact registered object')
            for ref in refs:
                found = db.execute('SELECT owner FROM managed_objects WHERE ref=?', (ref,)).fetchone()
                if found is None or found['owner'] != hashed_owner:
                    raise RetentionError('Case contains unverified or foreign material')
            if prior:
                saved = {row[0] for row in db.execute('SELECT ref FROM managed_subject_case_refs WHERE case_ref=?', (case,))}
                if refs != saved:
                    raise RetentionError('An existing case cannot silently change scope')
                return prior['state']
            db.execute('INSERT INTO managed_subject_cases VALUES(?,?,?,?,?,?)', (case, hashed_owner, 'received', now, now, now+86400))
            db.executemany('INSERT INTO managed_subject_case_refs VALUES(?,?)', ((case, ref) for ref in refs))
            return 'received'
        if not prior:
            raise RetentionError('Case not found')
        if action == 'review-request':
            again = record.get('review_at')
            if (prior['state'] not in {'received', 'reviewing'} or type(again) is not int
                    or not now < again <= now + REVIEW_MAX):
                raise RetentionError('A current review date is required')
            state = 'reviewing'
        elif action == 'record-local-outcome' and prior['state'] in {'reviewing', 'local_outcome_recorded'}:
            if db.execute('''SELECT 1 FROM managed_subject_case_refs c JOIN managed_objects o ON o.ref=c.ref
                            WHERE c.case_ref=? AND (o.state!='deleted' OR NOT EXISTS (
                                SELECT 1 FROM managed_events e JOIN managed_deletion_evidence d ON d.event=e.seq
                                WHERE e.ref=c.ref AND e.action='deleted' AND d.method='deleted_and_verified'))''', (case,)).fetchone():
                raise RetentionError('The case still has unconfirmed local outcomes')
            state, again = 'local_outcome_recorded', now
        else:
            raise RetentionError('Invalid case transition')
        db.execute('UPDATE managed_subject_cases SET state=?,updated=?,next_review=? WHERE case_ref=?', (state, now, again, case))
        return state


def studio_project(path, identifier, owner):
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        project = db.execute('SELECT * FROM cartoon_projects WHERE id=? AND owner_id=?', (identifier, owner)).fetchone()
        if not project or db.execute("""SELECT 1 FROM cartoon_jobs WHERE project_id=?
                AND (status NOT IN ('done','cancelled','preflight_failed') OR (status='done' AND notified=0))""",
                                     (identifier,)).fetchone():
            raise RetentionError('Studio project has active or unverified work')
        rows = [dict(row) for row in db.execute('SELECT * FROM cartoon_assets WHERE project_id=?', (identifier,))]
        if not rows:
            raise RetentionError('Studio project has no identified media')
        return {reference for row in rows for reference in _refs('cartoon_assets', row)}, studio_fingerprint(db, identifier)


def close_case(ledger, path, evidence, now):
    required = {'product', 'order', 'owner', 'delivery_sha256', 'confirmed_at', 'references', 'no_open_work'}
    if set(evidence) not in (required, required | {'outputs'}) or evidence['no_open_work'] is not True:
        raise RetentionError('Explicit proof of manual completion required')
    product, order, owner = (evidence[k] for k in ('product', 'order', 'owner'))
    proof, stamp = evidence['delivery_sha256'], evidence['confirmed_at']
    if (product not in {'multstudio', 'custom_order'} or not isinstance(order, str)
            or not re.fullmatch(r'[A-Za-z0-9._:-]{1,160}', order) or type(owner) is not int or owner <= 0
            or not isinstance(proof, str) or not re.fullmatch(r'[a-f0-9]{64}', proof)
            or type(stamp) is not int or not 0 <= now - stamp <= 7 * 86400
            or not isinstance(evidence['references'], list) or not evidence['references']):
        raise RetentionError('Invalid closure proof')
    refs = {digest(ref) for ref in normalized_refs(evidence['references'])}
    if not refs:
        raise RetentionError('Exact managed references required')
    outputs = evidence.get('outputs')
    if outputs is not None:
        if not isinstance(outputs, list) or not outputs:
            raise RetentionError('Identify the delivered output explicitly')
        outputs = {digest(ref) for ref in normalized_refs(outputs)}
        if not outputs or not outputs <= refs:
            raise RetentionError('The delivered output must be within the reviewed references')
    if product == 'multstudio':
        project_refs, fingerprint = studio_project(path, order, owner)
        trusted = {digest(ref) for ref in project_refs}
        if not refs <= trusted:
            raise RetentionError('A reviewed object is outside the project')
    op = operation_hash(product, order, owner)
    with ledger._write() as db:
        prior = db.execute('SELECT proof FROM manual_cases WHERE product=? AND operation=?', (product, op)).fetchone()
        if prior and prior[0] != proof:
            raise RetentionError('Case already closed against another proof')
        if product == 'custom_order':
            current = {row[0] for row in db.execute('SELECT ref FROM managed_uses WHERE product=? AND operation=?', (product, op))}
            if not refs <= current:
                raise RetentionError('An object is outside the manual handoff')
        for ref in refs:
            item = db.execute('SELECT owner,state FROM managed_objects WHERE ref=?', (ref,)).fetchone()
            if item is None or item['owner'] != digest(str(owner)) or item['state'] != 'retained':
                raise RetentionError('A reviewed object is unavailable or has another owner')
            kind = 'work' if outputs is None else 'output' if ref in outputs else 'input'
            db.execute('INSERT OR IGNORE INTO managed_uses VALUES(?,?,?,?)', (ref, product, op, kind))
            db.execute('DELETE FROM managed_holds WHERE ref=? AND reason=?', (ref, 'manual:'+op))
            db.execute('DELETE FROM managed_hold_review WHERE ref=? AND reason=?', (ref, 'manual:'+op))
        if product == 'multstudio':
            db.execute('INSERT OR IGNORE INTO studio_closures VALUES(?,?)', (op, fingerprint))
        db.execute('INSERT OR IGNORE INTO manual_cases VALUES(?,?,?,?)', (product, op, proof, now))
        db.execute('INSERT OR IGNORE INTO managed_delivery VALUES(?,?,0,1,?,?)', (product, op, proof, stamp))
        if outputs is not None:
            ledger.record_delivery_window(db, product, op)
    return len(refs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('close', 'hold', 'release', 'receive', 'review-request', 'record-local-outcome'))
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--record', type=Path, required=True)
    args = parser.parse_args()
    try:
        with _lock(exclusive=True):
            ledger = _ledger()
            record = _read(args.record)
            if args.action == 'close':
                count = close_case(ledger, args.db, record, int(time.time()))
            elif args.action in {'receive', 'review-request', 'record-local-outcome'}:
                state = subject_case(ledger, args.action, record, int(time.time()))
                print(json.dumps({'status': state}))
                return 0
            else:
                keys = {digest(ref) for ref in normalized_refs(record.get('references', []))}
                reason = record.get('reason')
                if not keys or reason not in {'incident', 'dispute', 'service', 'external_dependency'}:
                    raise RetentionError('Invalid hold')
                now = int(time.time())
                review = record.get('review_at', now + 7 * 86400)
                if args.action == 'hold' and (type(review) is not int or not now < review <= now + REVIEW_MAX):
                    raise RetentionError('A current bounded hold review date is required')
                with ledger._write() as db:
                    for key in keys:
                        if args.action == 'hold':
                            db.execute('INSERT OR IGNORE INTO managed_holds VALUES(?,?)', (key, reason))
                            db.execute('''INSERT INTO managed_hold_review VALUES(?,?,?) ON CONFLICT(ref,reason)
                                DO UPDATE SET review_at=excluded.review_at''', (key, reason, review))
                        elif record.get('confirmed_released') is True:
                            db.execute('DELETE FROM managed_holds WHERE ref=? AND reason=?', (key, reason))
                            db.execute('DELETE FROM managed_hold_review WHERE ref=? AND reason=?', (key, reason))
                        else:
                            raise RetentionError('Release of the documented hold was not confirmed')
                count = len(keys)
        print(json.dumps({'status': 'recorded', 'objects': count}))
        return 0
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        print(json.dumps({'status': 'blocked'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
