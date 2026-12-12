"""Short, fail-closed SQLite write fence for operator-approved data minimization."""
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
import stat

from accounts.storage import connect
from entitlements.image_authority import member
from entitlements.repository import one
from max_subject_requests import active
from payment_identity_store import MAX_TABLES


@dataclass(frozen=True)
class Databases:
    receipts: Path
    rights: Path
    max: Path
    web: Path

    def files(self):
        identities = set()
        for role in ('receipts', 'rights', 'max', 'web'):
            path = getattr(self, role)
            if not path.is_absolute() or path.resolve(strict=True) != path:
                raise ValueError(f'Use a canonical path for {role}.')
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o022:
                raise ValueError(f'Unsafe SQLite file for {role}.')
            identities.add((info.st_dev, info.st_ino))
            yield role, path
        if len(identities) != 4:
            raise ValueError('The four roles must use distinct files.')


def production_databases(profile_path, receipts, rights, marker):
    from payment_receipts.registry import verify_private_file
    from payment_receipts.split import load_profile

    if Path(marker).parent != Path('/etc/botmax-linked'):
        raise ValueError('Invalid operator marker location.')
    verify_private_file(marker)
    profile = load_profile(profile_path)
    if (profile.controller_uid, profile.max.endpoint.uid, profile.web.endpoint.uid) != (993, 994, 997):
        raise ValueError('The writer profile does not match the deployed role layout.')
    for channel in ('max', 'web'):
        profile.verify_target(channel)
    for path in (receipts, rights):
        info = path.lstat()
        if info.st_uid != 993 or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Expected an authority-private database.')
    web = profile.web.database
    for path in (web, Path(str(web)+'-wal'), Path(str(web)+'-shm')):
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (997, 982, 0o640)):
            raise ValueError('Web must have a ready SQLite WAL with deployed ownership.')
    return Databases(receipts, rights, profile.max.database, web)


@asynccontextmanager
async def fenced(databases):
    """Acquire each native writer lock without waiting for a competing writer."""
    files = tuple(databases.files())
    async with AsyncExitStack() as stack:
        connections = {}
        for role, path in files:
            db = await stack.enter_async_context(connect(path, 0.1))
            await db.execute('BEGIN IMMEDIATE')
            connections[role] = db
        yield connections
        # The caller commits only the one database it changed. Closing every
        # connection rolls back any remaining transaction, including on failure.


async def has_row(db, table, predicate, parameters, *, optional=False):
    if optional and not await one(db, 'SELECT 1 FROM sqlite_schema WHERE name=? AND type=?', (table, 'table')):
        return False
    return bool(await one(db, f'SELECT 1 FROM {table} WHERE {predicate} LIMIT 1', parameters))


async def external_exposure(dbs, owner, max_user):
    """Keep any pair with an issued invoice or acquired rights for provider review."""
    if await has_row(dbs['web'], 'web_payment_orders', 'owner=?', (owner,), optional=True):
        return True
    actors = (member('web', owner), member('max', max_user) if max_user is not None else '')
    if await has_row(dbs['rights'], 'image_purchases', 'member IN (?,?)', actors):
        return True
    if max_user is not None:
        for table in MAX_TABLES:
            if await has_row(dbs['max'], table, 'user_id=?', (max_user,)):
                return True
    return False


async def pending(dbs, owner, max_user, stamp, *, check_native_hold=True):
    """Check durable obligations; unresolved provider cases with no owner fail closed."""
    web, native, rights, receipts = (dbs[role] for role in ('web', 'max', 'rights', 'receipts'))
    users = (member('web', owner), member('max', max_user)) if max_user is not None else (member('web', owner), '')
    if await one(receipts, "SELECT 1 FROM authority LIMIT 1") is None:
        raise ValueError('The payment authority is not provisioned.')
    if await has_row(receipts, 'receipts', "state!='settled'", ()):
        return 'receipt_pending'
    if await has_row(receipts, 'reconciliation_required', '''NOT EXISTS (
            SELECT 1 FROM operator_decisions d WHERE d.event_key=reconciliation_required.event_key)''', ()):
        return 'receipt_review'
    if await one(rights, 'SELECT 1 FROM image_active_links WHERE web=? OR max=?', users):
        return 'wallet_link'
    if await one(rights, """SELECT 1 FROM image_unlink_cases
                        WHERE (web=? OR max=?) AND state!='finished'""", users):
        return 'wallet_link'
    if await one(rights, """SELECT 1 FROM image_reservations r
                         LEFT JOIN image_allocations a ON a.reservation=r.id
                         LEFT JOIN image_lots l ON l.id=a.lot
                         WHERE r.state IN ('reserved','submitting','uncertain')
                         AND (r.member IN (?,?) OR l.member IN (?,?))""", (*users, *users)):
        return 'wallet_reservation'
    if await one(rights, """SELECT 1 FROM image_refunds r JOIN image_purchases p ON p.id=r.purchase
                         WHERE r.state='held' AND p.member IN (?,?)""", users):
        return 'wallet_refund'
    web_checks = (
        ('entitlement_reservations', "account_id=? AND state IN ('reserved','submitting','uncertain')", (owner,)),
        ('web_verified_refunds', "owner=? AND state='held'", (owner,)),
        ('web_fulfillment_orders', "owner=? AND stage IN ('processing','manual')", (owner,)),
        ('web_service_drafts', "owner=? AND stage IN ('queued','submitting','polling','held')", (owner,)),
        ('web_postcards', "owner=? AND state IN ('running','unknown')", (owner,)),
    )
    for table, predicate, params in web_checks:
        if await has_row(web, table, predicate, params, optional=table!='entitlement_reservations'):
            return 'web_obligation'
    if await one(web, "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='web_payment_orders'"):
        if await one(web, """SELECT 1 FROM web_payment_orders o JOIN web_checkout_terms t USING(order_num)
            LEFT JOIN web_payment_link_attempts a USING(order_num) WHERE o.owner=?
            AND (t.deadline>? OR a.state='link_unknown') LIMIT 1""", (owner, stamp)):
            return 'web_invoice'
    if max_user is None:
        return None
    native_hold = await active(native, max_user)
    if check_native_hold and native_hold:
        return 'max_restriction'
    for table in MAX_TABLES:
        if await has_row(native, table, "user_id=? AND status='pending'", (max_user,)):
            return 'max_invoice'
    native_checks = (
        ('photo_orders', "status='paid' AND generation_status!='completed'"),
        ('audio_orders', "status='paid' AND delivered=0"),
        ('musical_orders', "status='paid' AND delivered=0"),
        ('cartoon_orders', "status IN ('paid','manual')"),
        ('pending_videos', "status!='completed'"),
        ('animation_jobs', "status NOT IN ('completed','done','cancelled')"),
        ('ded_moroz_payments', "status='paid' AND claimed_id IS NULL"),
        ('ded_moroz_orders', "payment_order_id IS NOT NULL AND status!='done'"),
    )
    for table, predicate in native_checks:
        if await has_row(native, table, f'user_id=? AND ({predicate})', (max_user,)):
            return 'max_obligation'
    if await one(native, "SELECT 1 FROM sqlite_schema WHERE name='cartoon_projects' AND type='table'"):
        if await one(native, """SELECT 1 FROM cartoon_jobs j JOIN cartoon_projects p ON p.id=j.project_id
            WHERE p.owner_id=? AND j.status NOT IN ('done','cancelled','stale','failed','preflight_failed')
            AND (j.status!='quoted' OR j.expires>?) LIMIT 1""", (max_user, stamp)):
            return 'max_obligation'
    return None
