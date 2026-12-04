"""Plan and recheck legacy share cleanup without changing any object or reference."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from legacy_media import BUCKET, configured_bucket
from legacy_photo_recovery import signed_legacy_sdk
from media_legacy_inventory import _review, database_references

SOURCES = frozenset({"fsm", "provider_jobs", "studio_projects", "manual_orders", "redelivery", "incident"})
SHARE = ("active", "shared_image")
MAX_AGE = 86400
FSM_MAX_AGE = 300
MAX_FILE = 4 * 1024 * 1024


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _protected(path):
    parent = path.parent
    info = parent.stat()
    if (not path.is_absolute() or parent.resolve() != parent or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise ValueError("Expected protected local directory")


def _read(path):
    _protected(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Expected protected local file")
        data = stream.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise ValueError("Report input exceeds limit")
        return json.loads(data)


def _write(path, plan):
    _protected(path)
    encoded = _json(plan)
    if len(encoded) > MAX_FILE:
        raise ValueError("Report exceeds limit")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(encoded + "\n")


def _dependencies(snapshot, now):
    if snapshot is None:
        return set(), sorted(SOURCES)
    if not isinstance(snapshot, dict) or set(snapshot) - SOURCES:
        raise ValueError("Invalid dependency inventory")
    active = set()
    incomplete = set(SOURCES)
    for name, inventory in snapshot.items():
        timestamp = inventory["observed_at"]
        keys = inventory["keys"]
        if (type(timestamp) is not int or not isinstance(keys, list)
                or not all(isinstance(key, str) and key for key in keys)):
            raise ValueError("Invalid dependency inventory")
        active.update(keys)
        max_age = FSM_MAX_AGE if name == "fsm" else MAX_AGE
        if inventory.get("complete") is True and 0 <= now - timestamp < max_age:
            incomplete.discard(name)
    return active, sorted(incomplete)


def _identity(entry):
    modified = entry.get("LastModified")
    etag = entry.get("ETag")
    size = entry.get("Size")
    if (not isinstance(modified, datetime) or modified.tzinfo is None or
            not isinstance(etag, str) or not etag or type(size) is not int or size < 0):
        return None
    return {"etag": etag, "modified": modified.astimezone(timezone.utc).isoformat(), "size": size}


def build_plan(sdk, references, review, snapshot, now):
    active, incomplete = _dependencies(snapshot, now)
    service, evidence = review["service"], review["evidence"]
    shared_keys = {key for key, refs in references.items() if SHARE in refs}
    seen, entries = set(), {}
    counts = dict(shared_objects=0, shared_only=0, other_db_link=0, protected=0,
                  external_dependency=0, unverifiable_version=0, needs_review=0,
                  reviewable=0, missing=0, unmatched=0, listed_objects=0, listed_bytes=0)
    for page in sdk.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
        for entry in page.get("Contents", ()):
            key = entry["Key"]
            if key in seen:
                raise ValueError("Duplicate object in listing")
            seen.add(key)
            counts['listed_objects'] += 1
            size = entry.get('Size')
            if type(size) is int and size >= 0:
                counts['listed_bytes'] += size
            if key not in shared_keys:
                if key not in references and key not in evidence and key not in service:
                    counts["unmatched"] += 1
                continue
            counts["shared_objects"] += 1
            if references[key] != {SHARE}:
                counts["other_db_link"] += 1
                continue
            counts["shared_only"] += 1
            identity = _identity(entry)
            if key in service or key in evidence:
                decision = "protected"
            elif key in active:
                decision = "external_dependency"
            elif not identity:
                decision = "unverifiable_version"
            else:
                decision = "needs_review" if incomplete else "reviewable"
            counts[decision] += 1
            entries[key] = {"identity": identity, "decision": decision}
    counts["missing"] = len(shared_keys - seen)
    bind = sha256(_json({
        "entries": entries, "active": sorted(active), "incomplete": incomplete,
        "review": {name: sorted(keys) for name, keys in review.items()},
        "references": {key: sorted(refs) for key, refs in references.items()},
    }).encode()).hexdigest()
    return {"format": 1, "bucket": BUCKET, "observed_at": now, "binding": bind,
            "incomplete": incomplete, "counts": counts, "entries": entries}


def recheck(previous, current):
    if (previous.get("format") != 1 or previous.get("bucket") != BUCKET
            or type(previous.get("observed_at")) is not int
            or not 0 <= current["observed_at"] - previous["observed_at"] < MAX_AGE):
        return "stale"
    if previous.get("binding") != current["binding"] or previous.get("entries") != current["entries"]:
        return "changed"
    if current["incomplete"]:
        return "coverage_incomplete"
    return "unchanged_for_review"


def main():
    from config import Config
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "recheck"))
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--review", type=Path)
    parser.add_argument("--dependency-inventory", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        _protected(args.report)
        prior = _read(args.report) if args.action == "recheck" else None
        config = Config.from_env()
        if not configured_bucket(config):
            raise ValueError("Unexpected bucket configuration")
        observed = int(datetime.now(timezone.utc).timestamp())
        snapshot = _read(args.dependency_inventory) if args.dependency_inventory else None
        if args.review:
            _protected(args.review)
        review = _review(args.review)
        refs = database_references(args.db, config, strict=True)
        with closing(signed_legacy_sdk(config)) as sdk:
            plan = build_plan(sdk, refs, review, snapshot, observed)
        if prior is not None:
            result = recheck(prior, plan)
        else:
            _write(args.report, plan)
            result = "plan_created"
        print(_json({"status": result, "counts": plan["counts"], "missing_sources": plan["incomplete"]}))
        return 0 if result in {"plan_created", "unchanged_for_review"} else 2
    except Exception:
        print(_json({"status": "incomplete"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
