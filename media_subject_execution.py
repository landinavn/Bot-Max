"""Use the existing media journal as evidence of exact, case-scoped outcomes."""
import hashlib
import json
from uuid import UUID

from media_retention import RetentionError


def case_scope(ledger, case, *, apply_at=None):
    if str(UUID(case)) != case:
        raise RetentionError('Expected an exact subject case UUID')
    with ledger._connection() as db:
        entry = db.execute('SELECT owner_digest,state,next_review FROM managed_subject_cases WHERE case_ref=?', (case,)).fetchone()
        if not entry or entry['state'] not in ('reviewing','local_outcome_recorded'):
            raise RetentionError('The subject media case requires a reviewed scope')
        if apply_at is not None and (entry['state'] != 'reviewing' or entry['next_review'] <= apply_at):
            raise RetentionError('The approval review window has ended')
        rows = db.execute("""SELECT o.ref,o.owner FROM managed_subject_case_refs r
                             JOIN managed_objects o USING(ref) WHERE r.case_ref=?""", (case,)).fetchall()
        if not rows or any(row['owner'] != entry['owner_digest'] for row in rows):
            raise RetentionError('The subject media scope no longer matches its owner')
        return frozenset(row['ref'] for row in rows)


def verified_outcome(ledger, case, *, owners=None):
    references = case_scope(ledger, case)
    with ledger._connection() as db:
        if owners is not None:
            from media_lifecycle_runtime import digest

            binding = db.execute('SELECT owner_digest FROM managed_subject_cases WHERE case_ref=?', (case,)).fetchone()
            if binding['owner_digest'] not in {digest(str(owner)) for owner in owners}:
                raise RetentionError('The media outcome belongs to another subject')
        rows = db.execute("""SELECT o.ref,e.seq,d.store,d.bytes,d.method
            FROM managed_subject_case_refs r JOIN managed_objects o USING(ref)
            JOIN managed_events e ON e.ref=o.ref JOIN managed_deletion_evidence d ON d.event=e.seq
            WHERE r.case_ref=? AND o.state='deleted' AND e.action='deleted'
                AND d.method='deleted_and_verified' ORDER BY o.ref,e.seq""", (case,)).fetchall()
    if {row['ref'] for row in rows} != references:
        raise RetentionError('The exact local deletion has not been verified')
    payload = json.dumps([case, [tuple(row) for row in rows]], separators=(',', ':'))
    return hashlib.sha256(payload.encode()).hexdigest()
