"""Authenticated, read-only inventory of legacy media. Reports contain only counts."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from legacy_media import BUCKET, HOSTS, configured_bucket
from legacy_photo_recovery import signed_legacy_sdk
from private_media_migration import _identifier, _walk, legacy_key

ORDER_PRODUCTS = {
    "postcard_requests": "postcards",
    "postcard_recovery_runs": "postcards",
    "photo_orders": "photosession",
    "photo_results": "photosession",
    "commercial_photo_slots": "photosession",
    "audio_orders": "song",
    "musical_orders": "musical_card",
    "pending_videos": "cartoon",
    "cartoon_orders": "cartoon",
    "animation_jobs": "animation",
    "ded_moroz_orders": "ded_moroz",
    "ded_moroz_audio_versions": "ded_moroz",
    "ded_moroz_mobile_jobs": "ded_moroz",
    "cartoon_assets": "multstudio",
    "cartoon_jobs": "multstudio",
    "cartoon_versions": "multstudio",
    "cartoon_projects": "multstudio",
    "cartoon_characters": "multstudio",
    "cartoon_episodes": "multstudio",
    "cartoon_scenes": "multstudio",
}
PREFIXES = frozenset({"vision-boards", "legacy-inputs", "audio-previews", "videos", "studio", "multstudio"})


def _state(table, row, photo_states):
    if table == "shared_images":
        return "active", "shared_image"
    if table == "ded_moroz_avatar":
        return "service", "ded_moroz"
    product = ORDER_PRODUCTS.get(table)
    if not product:
        return "unverified", None
    status = row.get("status")
    delivered = {
        "postcard_requests": status == "delivered",
        "audio_orders": row.get("delivered") == 1 and not row.get("running"),
        "musical_orders": row.get("delivered") == 1 and not row.get("running"),
        "cartoon_orders": status == "completed",
        "animation_jobs": status == "delivered" and not row.get("running"),
        "ded_moroz_orders": status == "done" and row.get("notified") == 1,
        "ded_moroz_mobile_jobs": status == "done" and row.get("notified") == 1,
        "photo_orders": row.get("generation_status") == "completed",
        "photo_results": row.get("delivered") == 1 and photo_states.get(row.get("order_id")) == "completed",
        "commercial_photo_slots": photo_states.get(row.get("order_id")) == "completed",
    }.get(table, False)
    return ("completed" if delivered else "active"), product


def _matchers(config):
    bases = [f"https://{host}/{BUCKET}" for host in HOSTS]
    bases.extend(f"https://{BUCKET}.{host}" for host in HOSTS)
    return [replace(config, storage_public_base_url=base) for base in bases]


def database_references(path, config, *, strict=False):
    references = defaultdict(set)
    matchers = _matchers(config)
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        photo_states = {}
        if "photo_orders" in tables:
            columns = {r[1] for r in db.execute("PRAGMA table_info(photo_orders)")}
            if {"order_id", "generation_status"} <= columns:
                photo_states = dict(db.execute("SELECT order_id, generation_status FROM photo_orders"))
        for table in sorted(tables):
            for raw in db.execute("SELECT * FROM " + _identifier(table)):
                row = dict(raw)
                state = _state(table, row, photo_states)
                if table == "commercial_photo_slots" and isinstance(row.get("object_key"), str):
                    references[row["object_key"]].add(state)
                for text in row.values():
                    if not isinstance(text, str) or not any(host in text for host in HOSTS):
                        continue
                    value = text
                    if text.lstrip().startswith(("{", "[")):
                        try:
                            value = json.loads(text)
                        except (ValueError, RecursionError):
                            if strict:
                                raise ValueError("A stored dependency could not be decoded") from None
                            continue
                    for _, leaf in _walk(value):
                        try:
                            parsed = urlsplit(leaf)
                            leaf = parsed._replace(query="", fragment="").geturl()
                        except ValueError:
                            continue
                        for matcher in matchers:
                            key = legacy_key(matcher, leaf)
                            if key:
                                references[key].add(state)
                                break
    return references


def _review(path):
    if path is None:
        return {"evidence": set(), "service": set()}
    if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise ValueError("Review file must be private")
    values = json.loads(path.read_text())
    if not isinstance(values, dict) or set(values) - {"evidence", "service"}:
        raise ValueError("Unknown review field")
    result = {}
    for kind in ("evidence", "service"):
        keys = values.get(kind, [])
        if not isinstance(keys, list) or not all(isinstance(value, str) and value for value in keys):
            raise ValueError("Unexpected review entry")
        result[kind] = set(keys)
    return result


def summarize(sdk, references, review, details=None):
    counts, sizes, prefixes, product_counts = Counter(), Counter(), Counter(), Counter()
    seen = set()
    for page in sdk.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
        for entry in page.get("Contents", ()):
            key, size = entry["Key"], entry["Size"]
            if key in seen or type(size) is not int or size < 0:
                raise ValueError("Unexpected object listing")
            seen.add(key)
            refs = references.get(key, set())
            states = {state for state, _ in refs}
            if key in review["evidence"]:
                group = "evidence"
            elif key in review["service"] or "service" in states:
                group = "service"
            elif "active" in states:
                group = "active"
            elif states == {"completed"}:
                group = "completed"
            elif refs:
                group = "referenced_unverified"
            else:
                group = "unmatched"
            counts[group] += 1
            sizes[group] += size
            if details is not None:
                details.append({"key": key, "class": group, "bytes": size})
            prefix = key.split("/", 1)[0]
            prefixes[prefix if prefix in PREFIXES else "other"] += 1
            for product in {product for _, product in refs if product}:
                product_counts[product] += 1
    return {"objects": len(seen), "bytes": sum(sizes.values()), "classes": counts,
            "bytes_by_class": sizes, "prefixes": prefixes, "linked_products": product_counts,
            "db_references_missing_from_listing": len(set(references) - seen),
            "review_keys_missing_from_listing": len((review["evidence"] | review["service"]) - seen)}


def _write_details(path, details):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        for record in details:
            stream.write(json.dumps(record) + "\n")


def main():
    from config import Config
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--review", type=Path)
    parser.add_argument("--private-report", type=Path, help="Local mode-0600 JSON lines with object keys")
    args = parser.parse_args()
    try:
        config = Config.from_env()
        if not configured_bucket(config):
            raise ValueError("Unexpected storage configuration")
        refs = database_references(args.db, config)
        review = _review(args.review)
        details = [] if args.private_report else None
        with closing(signed_legacy_sdk(config)) as sdk:
            report = summarize(sdk, refs, review, details)
        if args.private_report:
            _write_details(args.private_report, details)
    except Exception:
        # SDK and SQLite exceptions can contain object names, keys or endpoint details.
        print(json.dumps({"status": "inventory_incomplete"}))
        return 2
    print(json.dumps({"status": "ok", **report}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
