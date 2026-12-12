"""Reconcile a MAX builder request without sending another provider request."""

import argparse
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time

from accounts.models import max_subject
from accounts.storage import connect, transaction
from entitlements.link_review import checked_evidence
from entitlements.models import VerifiedOutcome, token
from entitlements.repository import one, rows
from media_lifecycle_runtime import fenced
from safe_logging import get_logger

logger = get_logger(__name__)
SCHEMA = """CREATE TABLE IF NOT EXISTS postcard_recovery (
    request_id TEXT PRIMARY KEY NOT NULL REFERENCES postcard_requests(request_id),
    category TEXT NOT NULL, recorded_at INTEGER NOT NULL,
    decision TEXT CHECK(decision IN ('provider_refusal','operator_compensation')),
    evidence TEXT, closed_at INTEGER, notified_at INTEGER,
    CHECK((decision IS NULL)=(evidence IS NULL)),
    CHECK(closed_at IS NULL OR decision IS NOT NULL)
) STRICT"""
CATEGORIES = frozenset({
    'moderation', 'configuration', 'unsupported_input', 'provider_limit', 'transport_timeout',
    'transport_failure', 'provider_http', 'response_invalid', 'result_storage', 'saved_result', 'unknown',
})
LIMIT_REFUSALS = frozenset({'provider_billing', 'provider_quota', 'provider_rate_confirmed'})
REFUSALS = frozenset({'moderation', 'configuration', 'unsupported_input'}) | LIMIT_REFUSALS
CATEGORIES |= LIMIT_REFUSALS
_RESULT = ContextVar('builder_result', default=None)


@contextmanager
def result_scope(owner, request_id):
    context = _RESULT.set((str(owner), request_id))
    try:
        yield
    finally:
        _RESULT.reset(context)


def storage_operation():
    item = _RESULT.get()
    return 'builder-output:' + item[1] if item else None


def storage_access():
    from private_media import MediaAccessDenied, Owner, current_access

    owner, request_id = _RESULT.get()
    access = current_access()
    if access.owner != Owner('max', owner) or access.role == 'admin':
        raise MediaAccessDenied('Builder storage requires the native request owner.')
    return replace(access, order_id='builder:' + request_id)


async def recover_private_result(owner, request_id):
    """Only an integrity-verified existing storage write can be recovered here."""
    from config import Config
    from private_media import MediaError, PREFIX, PrivateMedia, private_enabled

    config = Config.from_env()
    if not private_enabled(config):
        return None

    def recover():
        with result_scope(owner, request_id):
            access = replace(storage_access(), role='service')
            service = PrivateMedia(config)
            try:
                return PREFIX + service.recover_write(access, storage_operation(), observe_lifecycle=True)
            finally:
                service.close()

    try:
        return await asyncio.to_thread(recover)
    except MediaError:
        return None


def classify(error):
    from image_service import (
        GenerationLimitError, GenerationNotConfigured, GenerationTimeoutError,
        ImageModerationError, UnsupportedPhotoFormatError,
    )

    if isinstance(error, GenerationLimitError):
        return error.generation_category if error.generation_category in LIMIT_REFUSALS else 'provider_limit'
    for kind, category in (
        (ImageModerationError, 'moderation'), (GenerationNotConfigured, 'configuration'),
        (UnsupportedPhotoFormatError, 'unsupported_input'),
        (GenerationTimeoutError, 'transport_timeout'), (TimeoutError, 'transport_timeout'),
    ):
        if isinstance(error, kind):
            return category
    category = getattr(error, 'generation_category', None)
    if category in {'transport_failure', 'provider_http', 'response_invalid', 'result_storage'}:
        return category
    return 'unknown'


async def record(path, owner, request_id, category, *, decision=None, evidence=None):
    token(request_id)
    max_subject(owner)
    if category not in CATEGORIES or (decision is None) != (evidence is None):
        raise ValueError('Invalid recovery evidence.')
    if decision not in (None, 'provider_refusal', 'operator_compensation'):
        raise ValueError('Invalid recovery decision.')
    if decision == 'provider_refusal' and category not in REFUSALS:
        raise ValueError('A provider refusal needs conclusive evidence.')
    if evidence is not None:
        checked_evidence(evidence)
    async with connect(path, 5) as db, transaction(db):
        request = await one(db, 'SELECT * FROM postcard_requests WHERE request_id=? AND user_id=?',
                            (request_id, owner))
        if not request or request['credit_source'] == 'admin':
            raise ValueError('Expected an owned paid or trial builder request.')
        previous = await one(db, 'SELECT * FROM postcard_recovery WHERE request_id=?', (request_id,))
        if previous and previous['decision'] is not None:
            if decision is not None and (previous['decision'], previous['evidence']) != (decision, evidence):
                raise ValueError('Recovery already has a different decision.')
            return 'closed' if previous['closed_at'] is not None else 'decided'
        if request['status'] != 'submitting' or request['result_url'] is not None:
            return 'closed' if request['status'] == 'failed' else 'result_or_state_changed'
        await db.execute("""INSERT INTO postcard_recovery(request_id,category,recorded_at,decision,evidence)
            VALUES(?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET
            decision=excluded.decision,evidence=excluded.evidence""",
                         (request_id, category, int(time.time()), decision, evidence))
        if decision is None:
            return 'waiting'
        await db.execute("""UPDATE postcard_requests SET status='reconciling',updated_at=CURRENT_TIMESTAMP
                          WHERE request_id=? AND user_id=?""", (request_id, owner))
        return 'decided'


async def finish(path, owner, request_id, release):
    """Replay the same wallet decision, then close the native request in one transaction."""
    async with connect(path, 5, readonly=True) as db:
        item = await one(db, """SELECT r.* FROM postcard_recovery r JOIN postcard_requests p USING(request_id)
            WHERE r.request_id=? AND p.user_id=?""", (request_id, owner))
        if not item or not item['decision']:
            return 'waiting'
        if item['closed_at'] is not None:
            return 'closed'
        # Keep the MAX connection open for the restricted SQLite reader in
        # WAL mode. The SELECT cursor is closed before the wallet call.
        # The durable intent excludes publishing a late result.
        await release(owner, 'builder:' + request_id, item['decision'], item['evidence'])
    async with connect(path, 5) as db, transaction(db):
        current = await one(db, 'SELECT closed_at FROM postcard_recovery WHERE request_id=?', (request_id,))
        if current['closed_at'] is not None:
            return 'closed'
        updated = await db.execute("""UPDATE postcard_requests SET status='failed',updated_at=CURRENT_TIMESTAMP
            WHERE request_id=? AND user_id=? AND status='reconciling' AND result_url IS NULL""", (request_id, owner))
        if updated.rowcount != 1:
            raise ValueError('Native postcard changed during reconciliation.')
        await db.execute('UPDATE postcard_recovery SET closed_at=? WHERE request_id=?', (int(time.time()), request_id))
    return 'closed'


async def register_failure(path, client, owner, request_id, category):
    from entitlements.image_ipc import max_failure

    if category in REFUSALS:
        evidence = sha256(f'provider_refusal:{request_id}:{category}'.encode()).hexdigest()
        state = await record(path, owner, request_id, category, decision='provider_refusal', evidence=evidence)
        if state == 'decided':
            return await finish(path, owner, request_id, client_release(client))
        return state
    state = await record(path, owner, request_id, category)
    if state == 'waiting':
        await max_failure(client, owner, 'builder:' + request_id)
    return state


def client_release(client):
    async def release(owner, operation, decision, evidence):
        if decision != 'provider_refusal':
            raise ValueError('Operator compensation requires the operator tool.')
        reference = await client.find(owner, operation)
        if reference is None:
            raise ValueError('Builder reservation missing.')
        saved = await client.release(owner, reference, idempotency_key='builder-recovery:' + operation,
                                     verification=VerifiedOutcome('failed', evidence))
        if saved.state != 'released':
            raise ValueError('Builder reservation was not released.')
    return release


def authority_release(wallet):
    async def release(owner, operation, decision, evidence):
        item = await wallet.find('max', owner, generation=operation)
        if item is None or item.product != 'postcard':
            raise ValueError('Builder reservation missing.')
        outcome = 'compensated' if decision == 'operator_compensation' else 'failed'
        saved = await wallet.move('max', owner, item.id, 'released', 'builder-recovery:' + operation,
                                  VerifiedOutcome(outcome, evidence), operator=True)
        if saved.state != 'released':
            raise ValueError('Builder reservation was not released.')
    return release


@fenced
async def recover_pending(path, client, item):
    from database import postcard_generated
    from private_media import Access, Owner, media_scope

    owner, key = item['user_id'], item['request_id']
    if item['decision'] == 'provider_refusal':
        return await finish(path, owner, key, client_release(client))
    if item['status'] == 'submitting':
        evidence = await client.call(owner, 'builder_approval', request_id=key)
        if evidence is not None:
            state = await record(path, owner, key, 'unknown', decision='operator_compensation', evidence=evidence)
            if state != 'decided':
                return state
        else:
            with media_scope(Access(Owner('max', str(owner)), 'service', 'builder:' + key)):
                saved = await recover_private_result(owner, key)
            if saved is not None and await postcard_generated(key, owner, saved):
                return 'generated'
            return 'waiting'
    if item['status'] == 'awaiting_credit':
        if await postcard_generated(key, owner, item['result_url']):
            return 'generated'
        return 'waiting'

    async def release(*_):
        if not await client.call(owner, 'resume_builder_compensation', request_id=key):
            async with connect(path, 5, readonly=True) as db:
                current = await one(db, 'SELECT closed_at FROM postcard_recovery WHERE request_id=?', (key,))
            if current is None or current['closed_at'] is None:
                raise ValueError('Builder compensation requires confirmed operator evidence.')

    return await finish(path, owner, key, release)


async def recovery_pass(path, client, bot, admin_id, *, alert_after, reminder_after, after=''):
    from entitlements.image_ipc import max_failure

    now = int(time.time())
    cutoff = now - alert_after
    async with connect(path, 5) as db, transaction(db):
        await db.execute("""INSERT OR IGNORE INTO postcard_recovery(request_id,category,recorded_at)
            SELECT request_id,CASE WHEN status='awaiting_credit' THEN 'saved_result' ELSE 'unknown' END,
                CAST(strftime('%s',updated_at) AS INTEGER)
            FROM postcard_requests p WHERE status IN ('submitting','awaiting_credit') AND credit_source IS NOT 'admin'
            AND CAST(strftime('%s',updated_at) AS INTEGER)<=?
            AND NOT EXISTS (SELECT 1 FROM postcard_recovery r WHERE r.request_id=p.request_id)
            ORDER BY p.updated_at,p.request_id LIMIT 20""", (cutoff,))
    async with connect(path, 5, readonly=True) as db:
        queued = await rows(db, """SELECT r.*,p.user_id,p.status,p.result_url FROM postcard_recovery r
            JOIN postcard_requests p USING(request_id) WHERE r.closed_at IS NULL
            AND p.status IN ('submitting','awaiting_credit','reconciling')
            AND (r.decision IS NOT NULL OR r.recorded_at<=?)
            AND r.request_id>? ORDER BY r.request_id LIMIT 20""", (cutoff, after))
    for item in queued:
        owner, key = item['user_id'], item['request_id']
        try:
            outcome = await recover_pending(path, client, item)
            if outcome != 'waiting':
                continue
            if item['decision'] is None and item['status'] == 'submitting':
                await max_failure(client, owner, 'builder:' + key)
        except Exception as error:
            logger.event('request_failed', product='postcards', error=error)
        try:
            if admin_id is not None and (
                    item['notified_at'] is None or item['notified_at'] <= now - reminder_after):
                sent = await bot.send_message(user_id=admin_id, text=(
                    f'Открытка {key} ожидает проверки. Категория: {item["category"]}.'))
                if sent is not None:
                    async with connect(path, 5) as db, transaction(db):
                        await db.execute("UPDATE postcard_recovery SET notified_at=? WHERE request_id=?",
                                         (now, key))
        except Exception as error:
            logger.event('request_failed', product='postcards', error=error)
    return queued[-1]['request_id'] if len(queued) == 20 else ''


async def run_worker(path, client, bot, admin_id, *, alert_after=900, interval=60, reminder_after=86400):
    after = ''
    while True:
        try:
            after = await recovery_pass(path, client, bot, admin_id, alert_after=alert_after,
                                        reminder_after=reminder_after, after=after)
        except Exception as error:
            logger.event('request_failed', product='postcards', error=error)
        await asyncio.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', type=Path)
    parser.add_argument('register', type=Path)
    parser.add_argument('request_id')
    parser.add_argument('approval', type=Path, help='Root-only JSON containing owner and evidence.')
    args = parser.parse_args()
    if os.geteuid() != 0 or not re.fullmatch(r'[0-9a-f]{32}', args.request_id):
        parser.error('Run as an approved operator with the exact request identifier.')
    from entitlements.image_authority import ImageAuthority
    from payment_receipts.registry import verify_private_file
    from payment_receipts.split import load_profile

    verify_private_file(args.approval)
    if args.approval.stat().st_size > 8192:
        parser.error('The approval record is too large.')
    approval = json.loads(args.approval.read_bytes())
    if not isinstance(approval, dict) or set(approval) != {'owner', 'evidence'}:
        parser.error('Provide the exact approved owner and evidence.')
    profile = load_profile(args.profile)
    profile.verify_target('max')
    info = args.register.lstat()
    if (args.register.resolve(strict=True) != args.register or not args.register.is_file() or
            info.st_nlink != 1 or info.st_uid != profile.controller_uid or info.st_mode & 0o077):
        parser.error('Use the active authority-private image register.')

    async def apply():
        path, owner, key = profile.max.database, approval['owner'], args.request_id
        wallet = ImageAuthority(args.register)
        async with connect(path, 5, readonly=True) as db:
            prior = await one(db, """SELECT p.status,p.result_url,r.decision,r.evidence,r.closed_at
                FROM postcard_requests p LEFT JOIN postcard_recovery r USING(request_id)
                WHERE p.request_id=? AND p.user_id=? AND p.credit_source IS NOT 'admin'""", (key, owner))
        if prior is None:
            raise ValueError('Expected an owned paid or trial builder request.')
        checked_evidence(approval['evidence'])
        if prior['decision'] == 'operator_compensation' and prior['evidence'] != approval['evidence']:
            raise ValueError('Recovery already has a different decision.')
        if prior['closed_at'] is not None:
            return 'closed'
        if prior['decision'] == 'provider_refusal':
            return await finish(path, owner, key, authority_release(wallet))
        if prior['status'] not in ('submitting', 'reconciling') or prior['result_url'] is not None:
            return 'result_or_state_changed'
        if prior['status'] == 'reconciling' and await wallet.resume_builder_compensation(path, owner, key):
            return await finish(path, owner, key, authority_release(wallet))
        await wallet.approve_builder_compensation(owner, key, approval['evidence'])
        state = await record(path, owner, key, 'unknown', decision='operator_compensation',
                             evidence=approval['evidence'])
        if state == 'decided':
            return await finish(path, owner, key, authority_release(wallet))
        return state

    print(json.dumps({'state': asyncio.run(apply())}))


if __name__ == '__main__':
    main()
