"""Additive case execution schema. Earlier requests remain readable."""
NAME = 'subject_request_execution'
DDL = {
    'account_subject_native': '''CREATE TABLE account_subject_native (
        case_id TEXT PRIMARY KEY REFERENCES account_privacy_cases(id) ON DELETE RESTRICT,
        max_user_id INTEGER NOT NULL,
        identity_sha256 TEXT NOT NULL
    )''',
    'account_subject_plans': '''CREATE TABLE account_subject_plans (
        case_id TEXT PRIMARY KEY REFERENCES account_privacy_cases(id) ON DELETE RESTRICT,
        review_due INTEGER NOT NULL,
        execute_due INTEGER NOT NULL,
        inventory_sha256 TEXT,
        obligations_sha256 TEXT,
        approval_sha256 TEXT,
        approved_at INTEGER,
        completion_sha256 TEXT,
        completed_at INTEGER,
        closed_at INTEGER
    )''',
    'account_subject_actions': '''CREATE TABLE account_subject_actions (
        case_id TEXT NOT NULL REFERENCES account_subject_plans(case_id) ON DELETE RESTRICT,
        ref TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('retain','web_auth','local_media','external','backup','max_records')),
        binding TEXT NOT NULL,
        basis_sha256 TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','requested','verified','retained')),
        evidence TEXT,
        changed_at INTEGER NOT NULL,
        PRIMARY KEY(case_id,ref),
        UNIQUE(case_id,kind,binding)
    )''',
    'account_subject_action_events': '''CREATE TABLE account_subject_action_events (
        case_id TEXT NOT NULL,
        ref TEXT NOT NULL,
        state TEXT NOT NULL,
        evidence TEXT NOT NULL,
        occurred INTEGER NOT NULL,
        PRIMARY KEY(case_id,ref,state),
        FOREIGN KEY(case_id,ref) REFERENCES account_subject_actions(case_id,ref) ON DELETE RESTRICT
    )''',
    'account_subject_action_events_no_delete': '''CREATE TRIGGER account_subject_action_events_no_delete
        BEFORE DELETE ON account_subject_action_events
        BEGIN SELECT RAISE(ABORT,'immutable subject action record'); END''',
    'account_subject_action_events_no_update': '''CREATE TRIGGER account_subject_action_events_no_update
        BEFORE UPDATE ON account_subject_action_events
        BEGIN SELECT RAISE(ABORT,'immutable subject action record'); END''',
    'account_link_minimized': '''CREATE TABLE account_link_minimized (
        operation_id TEXT PRIMARY KEY REFERENCES account_link_endings(operation_id) ON DELETE RESTRICT,
        minimized_at INTEGER NOT NULL,
        basis_sha256 TEXT NOT NULL
    )''',
}
