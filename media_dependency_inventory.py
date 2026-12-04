"""Inventory of dependencies for legacy cleanup. Only the local protected artifact has object keys."""
import argparse
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import socket
import stat
import time
from uuid import uuid4

from media_legacy_inventory import database_references, _review
from media_legacy_plan import FSM_MAX_AGE, MAX_AGE, SOURCES, _protected, _read, _write
from legacy_media import BUCKET, HOSTS
from urllib.parse import unquote, urlsplit

DATABASE_SURFACES = {
    "provider_jobs": {"postcards", "photosession", "song", "musical_card", "animation", "cartoon", "ded_moroz", "multstudio"},
    "studio_projects": {"multstudio", "ded_moroz"},
    "redelivery": {"shared_image", "postcards", "vision_board", "photosession", "song", "musical_card",
                   "animation", "cartoon", "ded_moroz", "multstudio", "custom_order"},
}


def legacy_reference(value):
    try:
        parts = urlsplit(value)
        if parts.scheme != "https" or parts.username or parts.password or parts.port is not None:
            return None
        if parts.hostname in HOSTS and parts.path.startswith(f"/{BUCKET}/"):
            raw = parts.path.removeprefix(f"/{BUCKET}/")
        elif parts.hostname in {f"{BUCKET}.{host}" for host in HOSTS}:
            raw = parts.path[1:]
        else:
            return None
        key = unquote(raw, errors="strict")
    except (UnicodeError, ValueError):
        return None
    if key and "\x00" not in key and "\\" not in key and all(p not in ("", ".", "..") for p in key.split("/")):
        return key
    return None


def fsm_snapshot(contexts, *, now=None, budget=0.15):
    """Run on the dispatcher loop without touching the SDK's FSM expiration state."""
    from maxapi.context import MemoryContext
    from media_policy import infer_product
    from media_retention import PRODUCTS

    deadline = time.monotonic() + budget
    from media_lifecycle_runtime import GRACE, digest
    from private_media import is_private
    from urllib.parse import quote

    keys = set()
    managed = set()
    seen = 0
    complete = True
    stats = Counter()
    for context in contexts:
        if time.monotonic() > deadline:
            complete = False
            break
        if type(context) is not MemoryContext or context._lock.locked():
            complete = False
            continue
        if context.is_ttl_expired():
            continue
        seen += 1
        data = context._context
        clock = int(time.time()) if now is None else now
        completed = data.get('lifecycle_completed')
        ignored = set()
        if (isinstance(completed, dict) and type(completed.get('at')) is int
                and clock - completed['at'] >= GRACE and completed.get('state') == str(context._state)):
            ignored = set(completed.get('refs', ()))
        product = data.get("media_product") or infer_product(data)

        stats[product if isinstance(product, str) and product in PRODUCTS else "unknown"] += 1
        nodes = [iter((data,))]
        while nodes:
            if time.monotonic() > deadline or len(nodes) > 40:
                complete = False
                break
            try:
                item = next(nodes[-1])
            except StopIteration:
                nodes.pop()
                continue
            if isinstance(item, dict):
                nodes.append(iter(item.values()))
            elif isinstance(item, (list, tuple, set, frozenset)):
                nodes.append(iter(item))
            elif hasattr(type(item), 'model_fields') and type(item).__module__.startswith('maxapi.'):
                nodes.append(iter(vars(item).values()))
            elif isinstance(item, str):
                key = legacy_reference(item)
                if key:
                    keys.add(key)
                    ref = digest('legacy:' + quote(key, safe='/'))
                    if ref not in ignored:
                        managed.add(ref)
                elif is_private(item) or item.startswith('studio-local:'):
                    if digest(item) not in ignored:
                        managed.add(digest(item))
                elif any(host in item for host in HOSTS) and item.lstrip().startswith(("[", "{")):
                    try:
                        nodes.append(iter((json.loads(item),)))
                    except (ValueError, RecursionError):
                        complete = False
            elif item is not None and not isinstance(item, (int, float, bool)):
                complete = False
    return {"observed_at": int(time.time()) if now is None else now, "complete": complete,
            "keys": sorted(keys), "managed": sorted(managed), "fence_scope": digest(os.environ.get("BOTMAX_MEDIA_RETENTION_LEDGER", "")),
            "process": os.getpid()}, {"contexts": seen, "by_product": dict(stats),
                                                            "references": len(keys), "complete": complete}


def _publish_snapshot(target, snapshot):
    temporary = target.parent / f".fsm-{uuid4().hex}.json"
    try:
        _write(temporary, snapshot)
        os.replace(temporary, target)
    finally:
        if temporary.exists() and not temporary.is_symlink() and temporary.stat().st_uid == os.getuid():
            temporary.unlink()


async def install_fsm_snapshot(dispatcher):
    """Optional socket in a directory exclusively accessible to the service owner."""
    configured = os.environ.get("BOTMAX_FSM_MEDIA_SNAPSHOT")
    if not configured:
        return None
    from safe_logging import get_logger

    log = get_logger(__name__)
    target = Path(configured)
    endpoint = target.with_suffix(target.suffix + ".sock")
    try:
        _protected(target)
        if endpoint.exists() or endpoint.is_symlink():
            info = endpoint.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("Unexpected FSM socket path")
            try:
                _, probe = await asyncio.wait_for(asyncio.open_unix_connection(str(endpoint)), timeout=1)
            except ConnectionRefusedError:
                current = endpoint.lstat()
                if current.st_ino != info.st_ino or current.st_dev != info.st_dev:
                    raise ValueError("FSM socket changed") from None
                endpoint.unlink()
            else:
                probe.close()
                await probe.wait_closed()
                raise ValueError("FSM socket already has a live listener")

        capture_lock = asyncio.Lock()

        async def capture(reader, writer):
            try:
                request = await asyncio.wait_for(reader.readline(), timeout=1)
                if request != b"snapshot\n":
                    return
                async with capture_lock:
                    snapshot, summary = fsm_snapshot(dispatcher.contexts.values())
                    await asyncio.to_thread(_publish_snapshot, target, snapshot)
                writer.write((json.dumps(summary) + "\n").encode())
                await writer.drain()
            except (OSError, ValueError, TimeoutError):
                log.warning("FSM media inventory unavailable.")
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_unix_server(capture, path=endpoint, limit=64)
        return server, endpoint
    except (OSError, ValueError, NotImplementedError, AttributeError):
        log.warning("FSM media inventory unavailable.")
        return None


async def stop_fsm_snapshot(handle):
    if handle:
        server, endpoint = handle
        server.close()
        await server.wait_closed()
        endpoint.unlink(missing_ok=True)


def _manual_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS manual_media_dependencies (
        case_digest TEXT NOT NULL, object_key TEXT NOT NULL, first_seen INTEGER NOT NULL,
        PRIMARY KEY(case_digest, object_key))""")


async def observe_manual_handoff(case, materials):
    """Record exact managed keys, without names, messages, credentials, or client identifiers."""
    import sqlite3
    from hashlib import sha256
    from media_retention import Ledger

    store = os.environ.get("BOTMAX_MEDIA_RETENTION_LEDGER")
    if not store:
        return
    keys = {key for item in materials if isinstance(item, dict) and isinstance(item.get("url"), str)
            and (key := legacy_reference(item["url"]))}
    if not keys:
        return

    def save():
        with Ledger(store)._write() as db:
            _manual_schema(db)
            db.executemany("INSERT OR IGNORE INTO manual_media_dependencies VALUES(?,?,?)",
                           [(sha256(case.encode()).hexdigest(), key, int(time.time())) for key in keys])
    try:
        await asyncio.to_thread(save)
    except (OSError, sqlite3.Error, ValueError):
        from safe_logging import get_logger

        get_logger(__name__).warning("Manual media dependency inventory unavailable.")


def ledger_dependencies(path):
    """Treat every legacy reference in the protected ledger as retained, even without an explicit hold."""
    import sqlite3
    from contextlib import closing

    _protected(path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        item = path.with_name(path.name + suffix)
        if item.is_symlink() or (item.exists() and (not item.is_file() or item.stat().st_uid != os.getuid()
                                                   or item.stat().st_mode & 0o077)):
            raise ValueError("Unsafe retention ledger")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        ledger_refs = {legacy_reference(locator) or locator for locator, in db.execute(
            "SELECT locator FROM assets WHERE store='review_only' AND state!='deleted' AND locator IS NOT NULL")}
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'managed_objects' in tables:
            ledger_refs.update(locator for locator, in db.execute('''SELECT locator FROM managed_objects
                WHERE store=? AND state!='deleted' AND locator IS NOT NULL''', ('s3:' + BUCKET,)))
        manual = ({row[0] for row in db.execute("SELECT DISTINCT object_key FROM manual_media_dependencies")}
                  if 'manual_media_dependencies' in tables else set())
        return manual, ledger_refs


def assemble(refs, review, attest, fsms, *, expected_workers, now, manual=(), retained=()):
    if not isinstance(attest, dict) or set(attest) - (SOURCES - {"fsm"}):
        raise ValueError("Invalid attestation sources")
    result = {name: {"observed_at": now, "complete": False, "keys": set()} for name in SOURCES}
    for key, edges in refs.items():
        labels = {product for _, product in edges}
        for source, names in DATABASE_SURFACES.items():
            # A bare historical share is the subject of the plan, not an independent redelivery right.
            if (labels - {"shared_image"}) & names:
                result[source]["keys"].add(key)
        if "custom_order" in labels or None in labels:
            result["manual_orders"]["keys"].add(key)

    result["incident"]["keys"].update(review["evidence"])
    result["incident"]["keys"].update(retained)
    result["manual_orders"]["keys"].update(manual)
    for name, row in attest.items():
        stamp, keys = row["observed_at"], row["keys"]
        if type(stamp) is not int or not isinstance(keys, list) or not all(isinstance(key, str) and key for key in keys):
            raise ValueError("Invalid attestation data")
        result[name]["keys"].update(keys)
        result[name]["observed_at"] = stamp
        result[name]["complete"] = row.get("complete") is True and 0 <= now - stamp < MAX_AGE

    process_ids, snapshots_ok = set(), True
    observed = []
    for row in fsms:
        stamp, keys, process = row["observed_at"], row["keys"], row["process"]
        if (type(process) is not int or process < 1 or type(stamp) is not int or not isinstance(keys, list)
                or not all(isinstance(key, str) and key for key in keys)):
            raise ValueError("Invalid FSM snapshot")
        if process in process_ids or row.get("complete") is not True or not 0 <= now - stamp < FSM_MAX_AGE:
            snapshots_ok = False
        process_ids.add(process)
        observed.append(stamp)
        result["fsm"]["keys"].update(keys)
    result["fsm"]["observed_at"] = min(observed, default=now)
    result["fsm"]["complete"] = bool(expected_workers and snapshots_ok and len(process_ids) == expected_workers)
    for row in result.values():
        row["keys"] = sorted(row["keys"])
    return result


def main():
    from config import Config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request-fsm", type=Path, help="Request a snapshot through the protected local socket")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--review", type=Path)
    parser.add_argument("--attestations", type=Path)
    parser.add_argument("--fsm", type=Path, action="append", default=[])
    parser.add_argument("--expected-workers", type=int, default=0)
    parser.add_argument("--retention-ledger", type=Path)
    args = parser.parse_args()
    try:
        if args.request_fsm:
            _protected(args.request_fsm)
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(3)
                connection.connect(str(args.request_fsm))
                connection.sendall(b"snapshot\n")
                with connection.makefile() as stream:
                    print(json.dumps(json.loads(stream.readline(2048)), sort_keys=True))
            return 0
        if args.db is None or args.output is None:
            parser.error("--db and --output are required for an inventory")
        if args.review:
            _protected(args.review)
        manual, retained = ledger_dependencies(args.retention_ledger) if args.retention_ledger else (set(), set())
        snapshot = assemble(database_references(args.db, Config.from_env(), strict=True), _review(args.review),
                            _read(args.attestations) if args.attestations else {}, [_read(p) for p in args.fsm],
                            expected_workers=args.expected_workers, now=int(time.time()),
                            manual=manual, retained=retained)
        _write(args.output, snapshot)
        print(json.dumps({name: {"complete": row["complete"], "references": len(row["keys"])}
                          for name, row in snapshot.items()}, sort_keys=True))
    except Exception:
        print(json.dumps({"status": "inventory_incomplete"}))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
