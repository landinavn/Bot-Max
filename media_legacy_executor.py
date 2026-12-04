"""Execute a reviewed historical cleanup batch after rechecking exact identities and active dependencies."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from urllib.parse import quote

from legacy_media import BUCKET, configured_bucket
from legacy_photo_recovery import signed_legacy_sdk
from media_dependency_inventory import ledger_dependencies
from media_lifecycle_jobs import current_fsm, load_approval
from media_lifecycle_runtime import APPLY, STATE, ManagedLedger, _lock, digest
from media_retention_storage import exact_s3_remover
from media_legacy_inventory import database_references, _review
from media_legacy_plan import _identity, _protected, _read, build_plan, recheck

MAX_BATCH = 25


class UnsafeBatch(ValueError):
    pass


def approved_entries(previous, current, approval):
    if recheck(previous, current) != "unchanged_for_review":
        raise UnsafeBatch("Plan or dependency coverage changed")
    if approval.get("binding") != previous["binding"]:
        raise UnsafeBatch("Approval is bound to another plan")
    keys = approval.get("keys")
    if (not isinstance(keys, list) or not 1 <= len(keys) <= MAX_BATCH
            or not all(isinstance(key, str) and key for key in keys) or len(set(keys)) != len(keys)):
        raise UnsafeBatch("An explicit reviewed batch is required")
    result = {}
    for key in keys:
        entry = current["entries"].get(key)
        if not entry or entry["decision"] != "reviewable" or not entry["identity"]:
            raise UnsafeBatch("Protected or unknown object in batch")
        result[key] = entry["identity"]
    return result


def execute(previous, approval, refresh, head, *, journal=None, atomic_remove=None, fence=None, apply=False):
    """Apply only behind a real writer fence and an atomic exact-generation adapter.

    An adapter must never synthesize compare-and-delete from separate S3 HEAD and DELETE.
    The older unversioned Yandex bucket does not have a verified adapter.
    """
    if apply and (journal is None or atomic_remove is None or fence is None):
        raise UnsafeBatch("Verified deletion transport and coordinated writer fence are required")

    def verify_head(key, identity):
        raw = head(key)
        observed = _identity({"LastModified": raw.get("LastModified"), "ETag": raw.get("ETag"),
                              "Size": raw.get("ContentLength")})
        if observed != identity:
            raise UnsafeBatch("Object identity changed")

    def verify():
        entries = approved_entries(previous, refresh(), approval)
        for key, identity in entries.items():
            verify_head(key, identity)
        return entries

    if not apply:
        entries = verify()
        return {"status": "dry_run", "reviewed": len(entries), "removed": 0}
    removed = 0
    with fence():
        for key, identity in verify().items():
            # Persist the attempt before I/O. A submitted key is never automatically retried.
            verify_head(key, identity)
            if not journal(key, identity, "attempt"):
                raise UnsafeBatch("Previously attempted object needs separate reconciliation")
            if atomic_remove(key, identity) is not True:
                raise UnsafeBatch("Deletion requires reconciliation")
            if not journal(key, identity, "confirmed"):
                raise UnsafeBatch("Permanent result must be reconciled with the journal")
            removed += 1
    return {"status": "completed", "reviewed": removed, "removed": removed}


def historical_journal(ledger, key, identity, phase):
    ref = digest('legacy:' + quote(key, safe='/'))
    now = int(datetime.now(timezone.utc).timestamp())
    with ledger._write() as db:
        row = db.execute('SELECT state FROM managed_objects WHERE ref=?', (ref,)).fetchone()
        hold = db.execute('SELECT 1 FROM managed_holds WHERE ref=?', (ref,)).fetchone()
        if hold:
            return False
        if phase == 'attempt':
            if row or db.execute('SELECT 1 FROM managed_uses WHERE ref=?', (ref,)).fetchone():
                return False
            db.execute("""INSERT INTO managed_objects(ref,store,locator,generation,owner,created,state)
                         VALUES(?,?,?,?,?,?,'fenced')""",
                       (ref, 's3:'+BUCKET, key, json.dumps(identity), digest('reviewed-archive'), now))
        elif phase == 'confirmed' and row and row['state'] == 'fenced':
            db.execute("UPDATE managed_objects SET state='deleted',locator=NULL,generation=NULL WHERE ref=?", (ref,))
        else:
            return False
        db.execute('INSERT INTO managed_events(ref,action,observed) VALUES(?,?,?)', (ref, 'history_'+phase, now))
    return True


def main():
    from config import Config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--dependency-inventory", type=Path, required=True)
    parser.add_argument("--retention-ledger", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--activation", type=Path)
    parser.add_argument("--fsm", type=Path)
    parser.add_argument("--pid", type=int)
    args = parser.parse_args()
    try:
        config = Config.from_env()
        if not configured_bucket(config):
            raise UnsafeBatch("Unexpected bucket configuration")
        previous, approval = _read(args.plan), _read(args.approval)
        removal = None
        journal = None
        if args.apply:
            if (os.environ.get(APPLY) != 'true' or not args.activation or not args.fsm or not args.pid
                    or str(args.retention_ledger) != os.environ.get(STATE)):
                raise UnsafeBatch('Historical apply is disabled')
            proof = load_approval(args.activation, now=int(datetime.now(timezone.utc).timestamp()))
            if BUCKET not in proof['conditional_buckets'] and BUCKET not in proof['exclusive_bucket_policies']:
                raise UnsafeBatch('Legacy deletion mode must be independently verified')
            ledger = ManagedLedger(args.retention_ledger)
            def journal(key, identity, action):
                ledger.verify_checkpoint()
                if not historical_journal(ledger, key, identity, action):
                    return False
                ledger.publish_checkpoint()
                return True
        _protected(args.review)
        with closing(signed_legacy_sdk(config)) as sdk:
            def refresh():
                refs = database_references(args.db, config, strict=True)
                manual, retained = ledger_dependencies(args.retention_ledger)
                snapshot = _read(args.dependency_inventory)
                if args.apply:
                    current_fsm(args.fsm, args.pid)
                    present = _read(args.fsm)
                    snapshot['fsm'] = {'observed_at': present['observed_at'], 'complete': True, 'keys': present['keys']}
                for name, keys in (("manual_orders", manual), ("incident", retained)):
                    if not keys.issubset(snapshot[name]["keys"]):
                        raise UnsafeBatch("New retention ledger dependencies require a fresh inventory")
                return build_plan(sdk, refs, _review(args.review), snapshot,
                                  int(datetime.now(timezone.utc).timestamp()))

            if args.apply:
                if BUCKET not in proof['conditional_buckets']:
                    raise UnsafeBatch('The historical bucket requires verified conditional deletion')
                remover = exact_s3_remover(sdk, BUCKET, conditional_verified=True)
                removal = lambda key, identity: remover(key, {**identity, 'version': None})
            result = execute(previous, approval, refresh, lambda key: sdk.head_object(Bucket=BUCKET, Key=key),
                             journal=journal, atomic_remove=removal, fence=lambda: _lock(exclusive=True), apply=args.apply)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception:
        print(json.dumps({"status": "blocked"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
