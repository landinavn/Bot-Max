"""Durable media retention ledger. Storage execution requires an explicit route attestation."""
import asyncio
from contextlib import contextmanager, closing
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from safe_logging import get_logger

PRODUCTS = frozenset({
    "postcards", "vision_board", "photosession", "song", "musical_card", "animation",
    "cartoon", "ded_moroz", "multstudio", "custom_order",
})
ID = re.compile(r"[A-Za-z0-9._:-]{1,160}")
DAY = 86400
logger = get_logger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
    operation_hash TEXT NOT NULL, product TEXT NOT NULL, slot INTEGER NOT NULL,
    receipt TEXT NOT NULL, observed INTEGER NOT NULL,
    PRIMARY KEY (operation_hash, product, slot)
);
CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY, product TEXT NOT NULL, owner INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'draft', updated INTEGER NOT NULL,
    expected_slots INTEGER NOT NULL, eligible_at INTEGER, receipt TEXT
);
CREATE TABLE IF NOT EXISTS receipts (
    operation TEXT NOT NULL REFERENCES operations(id),
    slot INTEGER NOT NULL, proof TEXT NOT NULL,
    PRIMARY KEY (operation, slot), UNIQUE (operation, proof)
);
CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY, store TEXT NOT NULL, locator TEXT, generation TEXT,
    owner INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'retained'
);
CREATE TABLE IF NOT EXISTS uses (
    operation TEXT NOT NULL REFERENCES operations(id),
    asset TEXT NOT NULL REFERENCES assets(id),
    PRIMARY KEY (operation, asset)
);
CREATE INDEX IF NOT EXISTS uses_asset ON uses(asset);
CREATE TABLE IF NOT EXISTS holds (
    asset TEXT NOT NULL REFERENCES assets(id), reason TEXT NOT NULL,
    PRIMARY KEY (asset, reason)
);
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY, asset TEXT NOT NULL REFERENCES assets(id),
    event TEXT NOT NULL, observed INTEGER NOT NULL
);
"""


class RetentionError(ValueError):
    pass


@dataclass(frozen=True)
class Policy:
    enabled: bool = False
    verified_products: frozenset[str] = frozenset()
    draft_seconds: int = 7 * DAY
    delivery_seconds: int = 0

    def __post_init__(self):
        if (type(self.enabled) is not bool or not isinstance(self.verified_products, frozenset)
                or self.verified_products - PRODUCTS
                or type(self.draft_seconds) is not int or self.draft_seconds < 0
                or type(self.delivery_seconds) is not int or self.delivery_seconds < 0):
            raise RetentionError("Invalid retention policy")


def _hash(*parts):
    return sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def attachment_receipt(response, uploaded, owner):
    """Fingerprint the attachment returned by the direct send to its owner."""
    kind = getattr(uploaded, "type", None)
    kind = getattr(kind, "value", kind)
    token = getattr(getattr(uploaded, "payload", None), "token", None)
    message = getattr(response, "message", response)
    recipient = getattr(message, "recipient", None)
    if getattr(recipient, "user_id", None) != owner or getattr(recipient, "chat_type", None) != "dialog":
        return None
    body = getattr(message, "body", None)
    mid = getattr(body, "mid", None)
    if kind not in {"image", "audio", "video", "file"} or not isinstance(token, str) or not token.strip():
        return None
    if not isinstance(mid, str) or not mid.strip():
        return None
    matching = []
    for attachment in getattr(body, "attachments", None) or ():
        actual = getattr(attachment, "type", None)
        if getattr(actual, "value", actual) == kind:
            matching.append(getattr(attachment, "payload", None))
    if len(matching) != 1:
        return None
    payload, = matching
    sent_token = getattr(payload, "token", None)
    if sent_token == token:
        return _hash("max", mid, kind, token)
    # MAX can issue a different token for the delivered photo. This branch is
    # restricted to a direct response from the bot with a single identified photo.
    photo = getattr(payload, "photo_id", None)
    chat = getattr(recipient, "chat_id", None)
    if (kind == 'image' and getattr(getattr(message, 'sender', None), 'is_bot', None) is True
            and getattr(message, 'link', None) is None and type(chat) is int and chat != 0
            and type(photo) is int and photo > 0 and isinstance(sent_token, str) and sent_token.strip()):
        return _hash("max-photo", mid, photo)
    return None


class Ledger:
    def __init__(self, path, policy=None, *, initialize=False):
        self.path = Path(path)
        self.policy = Policy() if policy is None else policy
        parent = self.path.parent
        if not self.path.is_absolute() or parent.resolve() != parent:
            raise RetentionError("Ledger requires a canonical absolute path")
        info = parent.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RetentionError("Ledger directory must be private")
        if initialize:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            with self._connection() as db:
                db.executescript(SCHEMA)

    @contextmanager
    def _connection(self):
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = Path(str(self.path) + suffix)
            if path.is_symlink() or (path.exists() and
                    (not path.is_file() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077)):
                raise RetentionError("Unsafe ledger file")
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    @contextmanager
    def _write(self):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def begin(self, operation, product, owner, now, *, expected_slots=1):
        if not isinstance(operation, str) or not ID.fullmatch(operation) or product not in PRODUCTS:
            raise RetentionError("Invalid operation")
        if (type(owner) is not int or owner <= 0 or type(now) is not int or now < 0
                or type(expected_slots) is not int or not 1 <= expected_slots <= 1000):
            raise RetentionError("Invalid owner, clock or delivery count")
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO operations(id,product,owner,updated,expected_slots) VALUES(?,?,?,?,?)",
                       (operation, product, owner, now, expected_slots))
            row = self._operation(db, operation)
            if (row["product"], row["owner"], row["expected_slots"]) != (product, owner, expected_slots):
                raise RetentionError("Conflicting operation identity")

    @staticmethod
    def _operation(db, operation):
        row = db.execute("SELECT * FROM operations WHERE id=?", (operation,)).fetchone()
        if not row:
            raise RetentionError("Operation was never registered")
        return row

    def advance(self, operation, state, now):
        if state not in {"active", "paid", "provider_unknown", "delivery_failed"}:
            raise RetentionError("Invalid operation state")
        with self._write() as db:
            row = self._operation(db, operation)
            if row["state"] in {"closed", "abandoned", "delivered"} or now < row["updated"]:
                raise RetentionError("Operation cannot be reopened")
            if row["state"] == "provider_unknown" and state != "provider_unknown":
                raise RetentionError("Unknown provider result must be reconciled")
            if row["state"] != "draft" and state == "active" and row["state"] != "active":
                raise RetentionError("Protected operation state cannot be downgraded")
            db.execute("UPDATE operations SET state=?,updated=? WHERE id=?", (state, now, operation))

    def attach(self, operation, store, locator, generation):
        if store not in {"private_s3_version", "managed_local", "review_only"} or not all(
                isinstance(value, str) and 0 < len(value) <= 1024 and "\x00" not in value
                for value in (locator, generation)):
            raise RetentionError("Invalid storage identity")
        asset = _hash(store, locator, generation)
        with self._write() as db:
            owner = self._operation(db, operation)
            if owner["state"] in {"closed", "abandoned"}:
                raise RetentionError("Operation is no longer accepting dependencies")
            db.execute("INSERT OR IGNORE INTO assets(id,store,locator,generation,owner) VALUES(?,?,?,?,?)",
                       (asset, store, locator, generation, owner["owner"]))
            obj = db.execute("SELECT state,owner FROM assets WHERE id=?", (asset,)).fetchone()
            if obj["state"] != "retained" or obj["owner"] != owner["owner"]:
                raise RetentionError("Asset is fenced or belongs to another owner")
            db.execute("INSERT OR IGNORE INTO uses VALUES(?,?)", (operation, asset))
        return asset

    def protect(self, asset, reason):
        if reason not in {"incident", "service", "dispute", "restore", "external_dependency"}:
            raise RetentionError("Invalid hold")
        with self._write() as db:
            row = db.execute("SELECT state FROM assets WHERE id=?", (asset,)).fetchone()
            if not row or row["state"] == "deleted":
                raise RetentionError("Asset unavailable for protection")
            db.execute("INSERT OR IGNORE INTO holds VALUES(?,?)", (asset, reason))

    @staticmethod
    def _can_deliver(row, now):
        return row["state"] in {"active", "paid", "delivery_failed"} and now >= row["updated"]

    @staticmethod
    def _save_receipt(db, operation, slot, proof):
        prior = db.execute("SELECT proof FROM receipts WHERE operation=? AND slot=?", (operation, slot)).fetchone()
        if prior is not None:
            return  # A retry cannot replace the original proof.
        if db.execute("SELECT 1 FROM receipts WHERE operation=? AND proof=?", (operation, proof)).fetchone():
            raise RetentionError("Delivery proof already used for a different slot")
        db.execute("INSERT INTO receipts VALUES(?,?,?)", (operation, slot, proof))

    @staticmethod
    def _finish_delivery(db, row, now):
        operation = row["id"]
        proofs = [r[0] for r in db.execute("SELECT proof FROM receipts WHERE operation=? ORDER BY slot",
                                           (operation,))]
        if len(proofs) != row["expected_slots"]:
            return False
        db.execute("UPDATE operations SET state='delivered',receipt=?,updated=? WHERE id=?",
                   (_hash(*proofs), now, operation))
        return True

    def record_slot(self, operation, slot, response, uploaded, now):
        with self._write() as db:
            row = self._operation(db, operation)
            if type(slot) is not int or not 0 <= slot < row["expected_slots"]:
                raise RetentionError("Unexpected delivery slot")
            proof = attachment_receipt(response, uploaded, row["owner"])
            if proof is None:
                return False
            if row["state"] in {"closed", "delivered"}:
                return bool(row["receipt"])
            if not self._can_deliver(row, now):
                return False
            self._save_receipt(db, operation, slot, proof)
            return self._finish_delivery(db, row, now)

    def delivered(self, operation, attachments, now):
        """Confirm an entire delivery at once, or use record_slot to persist each part."""
        with self._write() as db:
            row = self._operation(db, operation)
            proofs = [attachment_receipt(response, uploaded, row["owner"]) for response, uploaded in attachments]
            if len(proofs) != row["expected_slots"] or any(proof is None for proof in proofs):
                return False
            if row["state"] in {"closed", "delivered"}:
                return bool(row["receipt"])
            if not self._can_deliver(row, now):
                return False
            for slot, proof in enumerate(proofs):
                self._save_receipt(db, operation, slot, proof)
            return self._finish_delivery(db, row, now)

    def close(self, operation, now, *, continuation_seconds=0):
        if type(continuation_seconds) is not int or continuation_seconds < 0:
            raise RetentionError("Invalid continuation period")
        with self._write() as db:
            row = self._operation(db, operation)
            if row["state"] == "closed":
                return
            if row["state"] != "delivered" or not row["receipt"] or now < row["updated"]:
                raise RetentionError("Verified final MAX attachment required")
            due = now + max(self.policy.delivery_seconds, continuation_seconds)
            db.execute("UPDATE operations SET state='closed',eligible_at=?,updated=? WHERE id=?",
                       (due, now, operation))

    def touch_draft(self, operation, now):
        with self._write() as db:
            row = self._operation(db, operation)
            if row["state"] != "draft" or now < row["updated"]:
                raise RetentionError("Draft cannot be updated")
            db.execute("UPDATE operations SET updated=? WHERE id=?", (now, operation))

    def abandon_draft(self, operation, now, *, checkout_closed):
        with self._write() as db:
            row = self._operation(db, operation)
            if row["state"] == "abandoned":
                return
            if (checkout_closed is not True or row["state"] != "draft"
                    or now < row["updated"] + self.policy.draft_seconds):
                raise RetentionError("Draft is not eligible")
            db.execute("UPDATE operations SET state='abandoned',eligible_at=?,updated=? WHERE id=?",
                       (now, now, operation))

    def _eligible(self, db, asset, now):
        if db.execute("SELECT 1 FROM holds WHERE asset=?", (asset,)).fetchone():
            return False
        ops = db.execute("""SELECT o.state,o.product,o.eligible_at FROM operations o
                           JOIN uses u ON o.id=u.operation WHERE u.asset=?""", (asset,)).fetchall()
        return bool(ops) and all(
            row["product"] in self.policy.verified_products and row["state"] in {"closed", "abandoned"}
            and row["eligible_at"] is not None and row["eligible_at"] <= now for row in ops
        )

    def sweep(self, now, backends, *, apply=False):
        counts = dict(eligible=0, deleted=0, retained=0, unsupported=0, retry=0)
        if apply and not self.policy.enabled:
            raise RetentionError("Permanent removal is disabled")
        with self._connection() as db:
            candidates = db.execute("SELECT id FROM assets WHERE state!='deleted' ORDER BY id").fetchall()
        for candidate in candidates:
            asset = candidate["id"]
            with self._write() as db:
                row = db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
                if row["state"] == "deleted":
                    continue
                if not self._eligible(db, asset, now):
                    counts["retained"] += 1
                    continue
                backend = backends.get(row["store"])
                if backend is None or row["store"] == "review_only":
                    counts["unsupported"] += 1
                    continue
                counts["eligible"] += 1
                if not apply:
                    continue
                if row["state"] == "retained":
                    db.execute("UPDATE assets SET state='fenced' WHERE id=?", (asset,))
                    db.execute("INSERT INTO events(asset,event,observed) VALUES(?,'fenced',?)", (asset, now))
            # The fence survives a lost response or crash. Recheck holds under the writer lock.
            with self._write() as db:
                row = db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
                if row["state"] != "fenced" or not self._eligible(db, asset, now):
                    continue
                try:
                    removed = backend(row["locator"], row["generation"])
                except Exception:
                    removed = False
                event = "deleted" if removed is True else "retry"
                db.execute("INSERT INTO events(asset,event,observed) VALUES(?,?,?)", (asset, event, now))
                if removed is True:
                    db.execute("UPDATE assets SET state='deleted',locator=NULL,generation=NULL WHERE id=?", (asset,))
                counts[event] += 1
        return counts

    def suppress_restore(self, store, locator, generation):
        """Fail closed for a restored link when any destructive attempt was started."""
        with self._connection() as db:
            row = db.execute("SELECT state FROM assets WHERE id=?", (_hash(store, locator, generation),)).fetchone()
            return row is not None and row["state"] in {"fenced", "deleted"}


    def restore_checkpoint(self):
        with self._connection() as db:
            rows = db.execute("SELECT id,state FROM assets WHERE state IN ('fenced','deleted') ORDER BY id")
            return _hash("media-retention-v1", [tuple(row) for row in rows])

    def restore_blocks(self, entries, checkpoint):
        """Review a restore manifest against the authoritative post-backup ledger."""
        with self._connection() as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT id,state FROM assets WHERE state IN ('fenced','deleted') ORDER BY id")
            fences = [tuple(row) for row in rows]
            if checkpoint != _hash("media-retention-v1", fences):
                raise RetentionError("Retention checkpoint changed or was restored from a different snapshot")
            ids = {asset for asset, _ in fences}
            return tuple(_hash(*entry) in ids for entry in entries)

    def observe(self, product, operation, owner, slot, response, uploaded, now):
        if product not in PRODUCTS or not isinstance(operation, str) or not ID.fullmatch(operation):
            raise RetentionError("Invalid observed operation")
        if type(owner) is not int or owner <= 0 or type(slot) is not int or slot < 0:
            raise RetentionError("Invalid observed recipient or slot")
        proof = attachment_receipt(response, uploaded, owner)
        if proof is None:
            return False
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?)",
                       (_hash(product, operation, owner), product, slot, proof, now))
        return True


async def observe_delivery(product, operation, owner, response, uploaded, *, slot=0, slots=1, inputs=(), outputs=()):
    """Record confirmed MAX attachments and their managed references without removing bytes."""
    path = os.environ.get("BOTMAX_MEDIA_RETENTION_LEDGER")
    if not path or not operation:
        return
    try:
        def save():
            Ledger(path).observe(product, operation, owner, slot, response, uploaded, int(time.time()))
            if inputs or outputs:
                from media_lifecycle_runtime import observe

                observe(product, operation, owner, slot, slots, response, uploaded, inputs, outputs)
        await asyncio.to_thread(save)
    except (OSError, sqlite3.Error, ValueError):
        logger.event("request_failed", product=product, stage="retention_observation")


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "status", "checkpoint", "review-restore"))
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--checkpoint")
    args = parser.parse_args()
    try:
        ledger = Ledger(args.ledger, initialize=args.action == "init")
        if args.action == "checkpoint":
            report = {"checkpoint": ledger.restore_checkpoint()}
        elif args.action == "review-restore":
            from media_legacy_plan import _read
            if args.manifest is None or args.checkpoint is None:
                raise RetentionError("Restore review requires a manifest and an authoritative checkpoint")
            entries = _read(args.manifest)
            if not isinstance(entries, list) or not all(
                    isinstance(entry, list) and len(entry) == 3 and all(isinstance(part, str) for part in entry)
                    for entry in entries):
                raise RetentionError("Invalid restore manifest")
            blocks = ledger.restore_blocks(entries, args.checkpoint)
            report = {"entries": len(blocks), "blocked": sum(blocks)}
        else:
            with ledger._connection() as db:
                report = {"observed": dict(db.execute("SELECT product, count(*) FROM observations GROUP BY product")),
                          "assets": dict(db.execute("SELECT state, count(*) FROM assets GROUP BY state"))}
        print(json.dumps({"status": "ok", **report}, sort_keys=True))
    except (OSError, sqlite3.Error, ValueError):
        print(json.dumps({"status": "ledger_unavailable"}))
        return 2
    return 2 if report.get("blocked") else 0


if __name__ == "__main__":
    raise SystemExit(main())
