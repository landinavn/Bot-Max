"""Additive migration that preserves legacy links and minimizes retired codes."""
from .schema import DDL as LEGACY

NAME = 'link_operation_lifecycle'
DDL = {
    'account_link_operations': (LEGACY['account_link_operations']
        .replace('session_id TEXT NOT NULL', 'session_id TEXT')
        .replace('code_mac TEXT NOT NULL UNIQUE', 'code_mac TEXT UNIQUE')),
    'account_link_owner': LEGACY['account_link_owner'],
    'account_link_expiry': LEGACY['account_link_expiry'],
    'account_link_endings': '''CREATE TABLE account_link_endings (
        operation_id TEXT PRIMARY KEY REFERENCES account_link_operations(operation_id) ON DELETE RESTRICT,
        case_id TEXT NOT NULL UNIQUE,
        ended_at INTEGER NOT NULL
    )''',
    'account_link_restrictions': '''CREATE TABLE account_link_restrictions (
        account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE RESTRICT,
        case_id TEXT NOT NULL UNIQUE,
        restricted_at INTEGER NOT NULL
    )''',
    'account_privacy_cases': '''CREATE TABLE account_privacy_cases (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
        kind TEXT NOT NULL CHECK(kind IN ('delete','restrict')),
        state TEXT NOT NULL CHECK(state IN ('received','verified','restricted','reviewed','closed')),
        created_at INTEGER NOT NULL
    )''',
    'account_privacy_case_events': '''CREATE TABLE account_privacy_case_events (
        case_id TEXT NOT NULL REFERENCES account_privacy_cases(id) ON DELETE RESTRICT,
        phase TEXT NOT NULL,
        evidence TEXT NOT NULL,
        occurred_at INTEGER NOT NULL,
        PRIMARY KEY(case_id,phase)
    )''',
    'account_link_evidence': '''CREATE TABLE account_link_evidence (
        operation_id TEXT PRIMARY KEY REFERENCES account_link_operations(operation_id) ON DELETE RESTRICT,
        document_id TEXT NOT NULL,
        document_version TEXT NOT NULL,
        document_sha256 TEXT NOT NULL,
        accepted_at INTEGER NOT NULL,
        channel TEXT NOT NULL CHECK(channel='web'),
        action TEXT NOT NULL CHECK(action='accept')
    )''',
    'account_link_evidence_no_update': '''CREATE TRIGGER account_link_evidence_no_update
        BEFORE UPDATE ON account_link_evidence
        BEGIN SELECT RAISE(ABORT,'link acceptance is immutable'); END''',
}


async def upgrade(db):
    old = 'account_link_operations_previous'
    await db.execute('DROP INDEX account_link_owner')
    await db.execute('DROP INDEX account_link_expiry')
    await db.execute(f'ALTER TABLE account_link_operations RENAME TO {old}')
    for sql in DDL.values():
        await db.execute(sql)
    await db.execute(f'''INSERT INTO account_link_operations
        SELECT operation_id, account_id,
               CASE WHEN state IN ('pending','max_confirmed') THEN session_id END,
               CASE WHEN state='pending' AND max_claimed_at IS NULL THEN code_mac END,
               created_at,expires_at,CASE WHEN state='completed' THEN 0 ELSE attempts END,
               max_user_id,max_claimed_at,max_confirmed_at,completed_at,invalidated_at,reason,state
        FROM {old} ORDER BY rowid''')
    await db.execute(f'DROP TABLE {old}')
