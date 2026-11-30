"""Schema installed only by explicit registry initialization."""

APPLICATION_ID = 0x50525631
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE registry_identity (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    registry_id TEXT NOT NULL
) STRICT;

CREATE TABLE documents (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    version TEXT NOT NULL,
    language TEXT NOT NULL,
    body TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'approved', 'active', 'retired')),
    created_at TEXT NOT NULL,
    approved_at TEXT,
    effective_at TEXT,
    retired_at TEXT,
    UNIQUE (kind, version, language),
    UNIQUE (id, kind, version, sha256),
    CHECK (
        (status = 'draft' AND approved_at IS NULL AND effective_at IS NULL AND retired_at IS NULL)
        OR (status = 'approved' AND approved_at IS NOT NULL AND effective_at IS NULL AND retired_at IS NULL)
        OR (status = 'active' AND approved_at IS NOT NULL AND effective_at IS NOT NULL AND retired_at IS NULL)
        OR (status = 'retired' AND approved_at IS NOT NULL AND effective_at IS NOT NULL AND retired_at IS NOT NULL)
    )
) STRICT;
CREATE UNIQUE INDEX active_documents ON documents (kind, language) WHERE status = 'active';
CREATE TRIGGER document_content_immutable
BEFORE UPDATE OF id, kind, version, language, body, sha256, created_at ON documents
BEGIN
    SELECT RAISE(ABORT, 'immutable document');
END;
CREATE TRIGGER documents_no_delete BEFORE DELETE ON documents
BEGIN
    SELECT RAISE(ABORT, 'immutable document');
END;

CREATE TABLE consent_events (
    id INTEGER PRIMARY KEY,
    namespace TEXT NOT NULL CHECK (namespace IN ('max', 'account')),
    subject_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (
        (channel = 'max' AND namespace = 'max') OR (channel = 'web' AND namespace = 'account')
    ),
    permission TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('grant', 'accept', 'attest', 'decline', 'revoke')),
    scope TEXT NOT NULL CHECK (scope IN ('global', 'product', 'order', 'material')),
    product TEXT NOT NULL,
    order_id TEXT NOT NULL,
    material_id TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK (purpose IN ('general', 'browser_analytics', 'offline_conversions')),
    document_id TEXT NOT NULL,
    document_version TEXT NOT NULL,
    document_sha256 TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    evidence TEXT NOT NULL CHECK (
        (evidence = 'max_explicit_action' AND channel = 'max')
        OR (evidence = 'web_explicit_action' AND channel = 'web')
    ),
    request_id TEXT NOT NULL,
    UNIQUE (namespace, subject_id, request_id),
    FOREIGN KEY (document_id, permission, document_version, document_sha256)
        REFERENCES documents (id, kind, version, sha256)
) STRICT;
CREATE INDEX consent_history ON consent_events (namespace, subject_id, id DESC);
CREATE INDEX consent_state ON consent_events
    (namespace, subject_id, permission, scope, product, order_id, material_id, purpose, id DESC);
CREATE TRIGGER consent_events_no_update BEFORE UPDATE ON consent_events
BEGIN
    SELECT RAISE(ABORT, 'append-only consent journal');
END;
CREATE TRIGGER consent_events_no_delete BEFORE DELETE ON consent_events
BEGIN
    SELECT RAISE(ABORT, 'append-only consent journal');
END;
CREATE TABLE consent_challenges (
    token_hash TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    permission TEXT NOT NULL,
    action TEXT NOT NULL,
    scope TEXT NOT NULL,
    product TEXT NOT NULL,
    order_id TEXT NOT NULL,
    material_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    document_id TEXT NOT NULL,
    document_version TEXT NOT NULL,
    document_sha256 TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL CHECK (expires_at > issued_at),
    issued_after_event_id INTEGER NOT NULL CHECK (issued_after_event_id >= 0),
    request_id TEXT NOT NULL UNIQUE,
    FOREIGN KEY (document_id, permission, document_version, document_sha256)
        REFERENCES documents (id, kind, version, sha256)
) STRICT;
"""


DISPATCH_SCHEMA = """
CREATE TABLE dispatch_events (
    id INTEGER PRIMARY KEY,
    operation TEXT NOT NULL,
    binding TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'pending', 'waiting', 'authorized', 'claimed', 'blocked', 'dispatch_started',
        'sent', 'submitted', 'uncertain', 'completed', 'cancelled'
    )),
    fence TEXT,
    lease_until INTEGER,
    recorded_at INTEGER NOT NULL,
    evidence TEXT
) STRICT;
CREATE INDEX dispatch_history ON dispatch_events (operation, id DESC);
CREATE TRIGGER dispatch_events_no_update BEFORE UPDATE ON dispatch_events
BEGIN
    SELECT RAISE(ABORT, 'append-only dispatch journal');
END;
CREATE TRIGGER dispatch_events_no_delete BEFORE DELETE ON dispatch_events
BEGIN
    SELECT RAISE(ABORT, 'append-only dispatch journal');
END;
"""
