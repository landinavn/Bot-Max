"""Durable inventory and cross-process exclusion for customer media cleanup."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import time

from media_retention import Ledger, RetentionError, attachment_receipt
from media_retention_policy import LEGACY_MAX_WINDOW, minimal_media_cutoff

STATE = 'BOTMAX_MEDIA_RETENTION_LEDGER'
APPLY = 'BOTMAX_MEDIA_PERMANENT_DELETE'
GRACE = LEGACY_MAX_WINDOW
RETRY = (60, 300, 1800, 7200, 86400)
_fenced = ContextVar('retention_has_shared_lock', default=False)
_exclusive = ContextVar('retention_has_exclusive_lock', default=False)
SCHEMA = '''
CREATE TABLE IF NOT EXISTS managed_objects (
 ref TEXT PRIMARY KEY, store TEXT NOT NULL, locator TEXT, generation TEXT, owner TEXT NOT NULL,
 created INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'retained', next_attempt INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, UNIQUE(store, locator));
CREATE TABLE IF NOT EXISTS managed_delivery (
 product TEXT NOT NULL, operation TEXT NOT NULL, slot INTEGER NOT NULL, slots INTEGER NOT NULL,
 proof TEXT NOT NULL, observed INTEGER NOT NULL, PRIMARY KEY(product, operation, slot),
 UNIQUE(product, operation, proof));
CREATE TABLE IF NOT EXISTS managed_uses (
 ref TEXT NOT NULL, product TEXT NOT NULL, operation TEXT NOT NULL, role TEXT NOT NULL,
 PRIMARY KEY(ref, product, operation, role));
CREATE TABLE IF NOT EXISTS managed_holds (ref TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(ref,reason));
CREATE TABLE IF NOT EXISTS managed_hold_review (
 ref TEXT NOT NULL, reason TEXT NOT NULL, review_at INTEGER NOT NULL, PRIMARY KEY(ref,reason));
CREATE TABLE IF NOT EXISTS managed_subject_cases (
 case_ref TEXT PRIMARY KEY, owner_digest TEXT NOT NULL, state TEXT NOT NULL,
 created INTEGER NOT NULL, updated INTEGER NOT NULL, next_review INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS managed_subject_case_refs (
 case_ref TEXT NOT NULL REFERENCES managed_subject_cases(case_ref), ref TEXT NOT NULL REFERENCES managed_objects(ref),
 PRIMARY KEY(case_ref,ref));
CREATE TABLE IF NOT EXISTS manual_cases (product TEXT NOT NULL, operation TEXT NOT NULL,
 proof TEXT NOT NULL, closed INTEGER NOT NULL, PRIMARY KEY(product,operation));
CREATE TABLE IF NOT EXISTS manual_case_opening (operation TEXT PRIMARY KEY, opened INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS studio_closures (operation TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS managed_events (seq INTEGER PRIMARY KEY, ref TEXT NOT NULL, action TEXT NOT NULL,
 observed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS managed_retention_contracts (
 ref TEXT PRIMARY KEY REFERENCES managed_objects(ref), cutoff INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS managed_delivery_windows (
 product TEXT NOT NULL, operation TEXT NOT NULL, delivered_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
 PRIMARY KEY(product,operation));
CREATE TABLE IF NOT EXISTS managed_deletion_evidence (
 event INTEGER PRIMARY KEY REFERENCES managed_events(seq), store TEXT NOT NULL, bytes INTEGER NOT NULL,
 method TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS managed_scheduler_status (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), observed INTEGER NOT NULL, mode TEXT NOT NULL,
 eligible INTEGER NOT NULL, unsupported INTEGER NOT NULL, main_verified INTEGER NOT NULL, private_verified INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS managed_cleanup_alert (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), observed INTEGER NOT NULL, overdue INTEGER NOT NULL,
 enabled INTEGER NOT NULL, last_alert INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS managed_uses_operation ON managed_uses(product,operation);
'''


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def operation_hash(product, operation, owner):
    return digest(f'{product}\0{owner}\0{operation}')


def configured():
    return bool(os.environ.get(STATE))


class ManagedLedger(Ledger):
    def initialize_managed(self):
        with self._connection() as db:
            db.executescript(SCHEMA)

    def register(self, reference, store, locator, generation, owner, now, *, scope=None):
        ref = digest(reference)
        fingerprint = json.dumps(generation, sort_keys=True, separators=(',', ':'))
        with self._write() as db:
            existing = db.execute('SELECT * FROM managed_objects WHERE ref=? OR (store=? AND locator=?)',
                                  (ref, store, locator)).fetchall()
            if existing:
                row = existing[0]
                if (len(existing) != 1 or row['ref'] != ref or row['state'] != 'retained'
                        or (row['store'], row['locator'], row['generation'], row['owner']) !=
                        (store, locator, fingerprint, digest(str(owner)))):
                    raise RetentionError('Managed media identity changed or has been retired')
            else:
                db.execute('INSERT INTO managed_objects(ref,store,locator,generation,owner,created) VALUES(?,?,?,?,?,?)',
                           (ref, store, locator, fingerprint, digest(str(owner)), now))
                cutoff = minimal_media_cutoff()
                if cutoff is not None and now >= cutoff:
                    db.execute('INSERT INTO managed_retention_contracts VALUES(?,?)', (ref, cutoff))
            if scope is not None:
                product, operation = scope
                db.execute("INSERT OR IGNORE INTO managed_uses VALUES(?,?,?,'work')",
                           (ref, product, operation_hash(product, operation, owner)))

    def observe_managed(self, product, operation, owner, slot, slots, proof, refs, now):
        if proof is None or not 1 <= slots <= 1000 or not 0 <= slot < slots:
            return
        key = operation_hash(product, operation, owner)
        with self._write() as db:
            previous = db.execute('SELECT DISTINCT slots FROM managed_delivery WHERE product=? AND operation=?',
                                  (product, key)).fetchall()
            if previous and (len(previous) != 1 or previous[0][0] != slots):
                raise RetentionError('Conflicting delivery size')
            db.execute('INSERT OR IGNORE INTO managed_delivery VALUES(?,?,?,?,?,?)',
                       (product, key, slot, slots, proof, now))
            stored = db.execute('SELECT proof FROM managed_delivery WHERE product=? AND operation=? AND slot=?',
                                (product, key, slot)).fetchone()
            if stored is None or stored[0] != proof:
                return
            for role, reference in refs:
                ref = digest(reference)
                row = db.execute('SELECT owner,state FROM managed_objects WHERE ref=?', (ref,)).fetchone()
                if row and row['owner'] == digest(str(owner)) and row['state'] == 'retained':
                    db.execute('INSERT OR IGNORE INTO managed_uses VALUES(?,?,?,?)', (ref, product, key, role))
            self.record_delivery_window(db, product, key)

    def record_delivery_window(self, db, product, operation):
        from media_retention_policy import RESULT_WINDOW

        db.execute('''INSERT OR IGNORE INTO managed_delivery_windows
            SELECT product,operation,MAX(observed),MAX(observed)+? FROM managed_delivery
            WHERE product=? AND operation=? GROUP BY product,operation HAVING COUNT(*)=MAX(slots)''',
                   (RESULT_WINDOW, product, operation))

    def require_readable(self, reference):
        with self._connection() as db:
            row = db.execute('SELECT state FROM managed_objects WHERE ref=?', (digest(reference),)).fetchone()
        if row and row[0] != 'retained':
            raise RetentionError('Previously retired media is unavailable')

    def delivery_groups(self, db, ref):
        return db.execute('''SELECT u.product,u.operation,COUNT(DISTINCT d.slot) AS received,
            MAX(d.slots) AS expected, MAX(d.observed) AS finished, w.expires_at,
            MAX(u.role='output') AS output, MAX(u.role IN ('input','intermediate')) AS consumable
            FROM managed_uses u
            LEFT JOIN managed_delivery d ON d.product=u.product AND d.operation=u.operation
            LEFT JOIN managed_delivery_windows w ON w.product=u.product AND w.operation=u.operation
            WHERE u.ref=? GROUP BY u.product,u.operation''', (ref,)).fetchall()

    def summary(self):
        with self._connection() as db:
            states = dict(db.execute('SELECT state,COUNT(*) FROM managed_objects GROUP BY state'))
            held, = db.execute('SELECT COUNT(DISTINCT ref) FROM managed_holds').fetchone()
            reviews, = db.execute('''SELECT COUNT(*) FROM managed_holds h LEFT JOIN managed_hold_review r
                ON r.ref=h.ref AND r.reason=h.reason WHERE r.review_at IS NULL OR r.review_at<=?''', (int(time.time()),)).fetchone()
            errors, = db.execute("SELECT COUNT(*) FROM managed_events WHERE action='retry'").fetchone()
            freed, = db.execute('SELECT COALESCE(SUM(bytes),0) FROM managed_deletion_evidence').fetchone()
            status = db.execute('SELECT observed,mode,eligible,unsupported,main_verified,private_verified '
                                'FROM managed_scheduler_status WHERE singleton=1').fetchone()
            alert = db.execute('SELECT overdue FROM managed_cleanup_alert WHERE singleton=1').fetchone()
        return {'files': states.get('retained', 0) + states.get('fenced', 0), 'deleted': states.get('deleted', 0),
                'manual_holds': held, 'holds_to_review': reviews, 'errors': errors, 'confirmed_freed_bytes': freed,
                'overdue': alert['overdue'] if alert else None, 'scheduler': dict(status) if status else None}

    def checkpoint(self):
        with self._connection() as db:
            rows = db.execute("SELECT ref,state FROM managed_objects WHERE state!='retained' ORDER BY ref")
            return digest(json.dumps([tuple(row) for row in rows]))


    @property
    def checkpoint_path(self):
        return self.path.with_name(self.path.name + '.checkpoint.json')

    def publish_checkpoint(self, *, initialize=False):
        from media_legacy_plan import _protected, _read, _write
        from uuid import uuid4

        path = self.checkpoint_path
        _protected(path)
        state = self.checkpoint()
        report = {'checkpoint': state}
        if initialize:
            if state != digest('[]'):
                raise RetentionError('A previously used journal cannot be initialized')
            _write(path, report)
            return
        _read(path)  # Require the established protected checkpoint to remain present.
        scratch = path.with_name('.checkpoint-' + uuid4().hex)
        try:
            _write(scratch, report)
            fd = os.open(scratch, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(scratch, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            scratch.unlink(missing_ok=True)

    def verify_checkpoint(self, expected=None):
        from media_legacy_plan import _read

        value = _read(self.checkpoint_path)['checkpoint']
        if value != self.checkpoint() or (expected is not None and value != expected):
            raise RetentionError('The authoritative deletion checkpoint is not current')
        return value


def _ledger():
    return ManagedLedger(os.environ[STATE])


def ensure_configured():
    if configured():
        _ledger().initialize_managed()


def operator_summary():
    if not configured():
        return None
    import sqlite3

    try:
        return _ledger().summary()
    except (OSError, sqlite3.Error, RetentionError):
        return None


@contextmanager
def _lock(exclusive=False):
    import fcntl

    if not configured():
        yield
        return
    ledger = _ledger()
    ledger_path = ledger.path
    fd = os.open(ledger_path.with_name(ledger_path.name + '.lifecycle-lock'),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        import stat
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RetentionError('Unsafe lifecycle lock')
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        marker = _exclusive.set(exclusive)
        try:
            yield
        finally:
            _exclusive.reset(marker)
    finally:
        os.close(fd)


@asynccontextmanager
async def operation_fence():
    if not configured() or _fenced.get():
        yield
        return
    while True:
        lock = _lock()
        try:
            lock.__enter__()
            break
        except BlockingIOError:
            await asyncio.sleep(0.1)
    try:
        marker = _fenced.set(True)
        try:
            yield
        finally:
            _fenced.reset(marker)
    finally:
        lock.__exit__(None, None, None)


def fenced(fn):
    @wraps(fn)
    async def wrapped(*args, **kwargs):
        async with operation_fence():
            return await fn(*args, **kwargs)
    return wrapped


class LifecycleFenceMiddleware:
    async def __call__(self, handler, event, data):
        async with operation_fence():
            return await handler(event, data)


def register(reference, store, locator, generation, owner):
    if configured():
        from commercial_recovery import scoped_product
        from private_media import MediaAccessDenied, current_access

        try:
            actor = current_access()
        except MediaAccessDenied:
            actor = None
        product = scoped_product()
        scope = None
        if actor is not None and actor.owner is not None and actor.order_id and actor.owner.identifier == str(owner):
            if product in {'song', 'musical_card', 'photosession'}:
                scope = product, actor.order_id
            elif product == 'ded_moroz' and actor.order_id.startswith('ded_moroz:'):
                scope = product, actor.order_id.split(':', 1)[1]
        with _lock():
            _ledger().register(reference, store, locator, generation, owner, int(time.time()), scope=scope)


async def mark_completed_context(context, values):
    if configured():
        refs = sorted({digest(ref) for ref in normalized_refs(list(values))})
        if refs:
            await context.update_data(lifecycle_completed={'at': int(time.time()), 'refs': refs,
                                                           'state': str(await context.get_state())})


def require_readable(reference):
    if configured():
        from private_media import MediaUnavailable

        try:
            _ledger().require_readable(reference)
        except RetentionError:
            raise MediaUnavailable('Previously retired media is unavailable') from None


def retired(value):
    if not configured():
        return False
    try:
        for ref in normalized_refs(value):
            _ledger().require_readable(ref)
    except RetentionError:
        return True
    return False


def confirmed_removed(value):
    if not configured():
        return False
    with _ledger()._connection() as db:
        for ref in normalized_refs(value):
            if db.execute("SELECT 1 FROM managed_objects WHERE ref=? AND state='deleted'", (digest(ref),)).fetchone():
                return True
    return False


def result_window_closed(value, product, operation, owner, created, *, now=None):
    if not configured() or type(created) is not int:
        return False
    key = operation_hash(product, operation, owner)
    checked_at = int(time.time()) if now is None else now
    with _ledger()._connection() as db:
        for ref in normalized_refs(value):
            if db.execute('''SELECT 1 FROM managed_objects o
                JOIN managed_retention_contracts c ON c.ref=o.ref
                JOIN managed_uses u ON u.ref=o.ref AND u.role='output'
                JOIN managed_delivery_windows w ON w.product=u.product AND w.operation=u.operation
                WHERE o.ref=? AND o.owner=? AND u.product=? AND u.operation=? AND c.cutoff<=? AND w.expires_at<=?''',
                (digest(ref), digest(str(owner)), product, key, created, checked_at)).fetchone():
                return True
    return False


def hold_manual(case, owner, materials, opened=None):
    if not configured():
        return
    op = operation_hash('custom_order', case, owner)
    with _ledger()._write() as db:
        if type(opened) is int and 0 < opened <= int(time.time()):
            db.execute('INSERT OR IGNORE INTO manual_case_opening VALUES(?,?)', (op, opened))
        for value in normalized_refs(materials):
            ref = digest(value)
            row = db.execute('SELECT owner,state FROM managed_objects WHERE ref=?', (ref,)).fetchone()
            if row and row['owner'] == digest(str(owner)) and row['state'] == 'retained':
                db.execute("INSERT OR IGNORE INTO managed_uses VALUES(?,'custom_order',?,'input')", (ref, op))
                db.execute('INSERT OR IGNORE INTO managed_holds VALUES(?,?)', (ref, 'manual:'+op))
                db.execute('INSERT OR IGNORE INTO managed_hold_review VALUES(?,?,?)', (ref, 'manual:'+op, int(time.time())+GRACE))


def normalized_refs(value):
    """Yield only exact durable Bot-Max locators, including nested JSON values."""
    from media_dependency_inventory import legacy_reference
    from private_media import is_private
    from private_media_migration import _walk
    from urllib.parse import quote

    for _, text in _walk(value):
        if is_private(text):
            yield text
        elif key := legacy_reference(text):
            yield 'legacy:' + quote(key, safe='/')
        elif text.startswith('studio-local:'):
            yield text
        elif text.lstrip().startswith(('{', '[')) and ('storage.yandexcloud' in text or 'private-media:v1:' in text):
            yield from normalized_refs(json.loads(text))


def observe(product, operation, owner, slot, slots, response, uploaded, inputs, outputs):
    proof = attachment_receipt(response, uploaded, owner)
    if proof is None:
        return
    refs = {(kind, reference) for kind, values in (('input', inputs), ('output', outputs))
            for reference in normalized_refs(list(values))}
    _ledger().observe_managed(product, operation, owner, slot, slots, proof, refs, int(time.time()))


def version_identity(head):
    from media_legacy_plan import _identity

    identity = _identity({"ETag": head.get("ETag"), "LastModified": head.get("LastModified"),
                          "Size": head.get("ContentLength")})
    if identity is None:
        raise RetentionError("Storage did not confirm an exact object identity")
    version = head.get("VersionId")
    identity["version"] = version if isinstance(version, str) and version.lower() != "null" else None
    return identity


def register_s3(reference, bucket, key, head, owner):
    if configured():
        register(reference, "s3:" + bucket, key, version_identity(head), owner)


def local_identity(info, checksum):
    return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size,
            "modified_ns": info.st_mtime_ns, "sha256": checksum}
