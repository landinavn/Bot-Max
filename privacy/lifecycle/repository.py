"""Explicit TEST registries, durable request receipts and independent recovery evidence."""
from dataclasses import dataclass, field
from hashlib import sha256
import json

from privacy.errors import IdempotencyConflict, RegistryUnavailable
from privacy.models import Namespace, Subject, validate_uuid
from privacy.repository import DispatchRepository, PrivacyRepository
from privacy.schema import DISPATCH_SCHEMA, SCHEMA

from .models import Category, Kind, Outcome, Receipt, Scope, Selection, State
from .inventory import TestInventory


_LIFECYCLE_SCHEMA = """
CREATE TABLE lifecycle_requests (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    material_ref TEXT,
    policy_version TEXT,
    expiry_only INTEGER NOT NULL DEFAULT 0 CHECK(expiry_only IN (0, 1)),
    state TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX lifecycle_by_subject ON lifecycle_requests(namespace, subject_ref, id);

CREATE TABLE lifecycle_events (
    id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL REFERENCES lifecycle_requests(id),
    principal TEXT NOT NULL,
    command_key TEXT NOT NULL,
    binding TEXT NOT NULL,
    operation TEXT NOT NULL,
    state TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    task_id INTEGER,
    outcome TEXT,
    proof_ref TEXT,
    UNIQUE(principal, command_key)
) STRICT;
CREATE INDEX lifecycle_history ON lifecycle_events(request_id, id);
CREATE TRIGGER lifecycle_events_no_update BEFORE UPDATE ON lifecycle_events
BEGIN SELECT RAISE(ABORT, 'immutable lifecycle event'); END;
CREATE TRIGGER lifecycle_events_no_delete BEFORE DELETE ON lifecycle_events
BEGIN SELECT RAISE(ABORT, 'immutable lifecycle event'); END;

CREATE TABLE lifecycle_tasks (
    request_id TEXT NOT NULL REFERENCES lifecycle_requests(id),
    task_id INTEGER NOT NULL,
    metadata TEXT NOT NULL,
    outcome TEXT NOT NULL,
    PRIMARY KEY(request_id, task_id)
) STRICT;
"""

_WITNESS_SCHEMA = """
CREATE TABLE registry_identity (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    registry_id TEXT NOT NULL
) STRICT;
CREATE TABLE lifecycle_witness (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    source_registry TEXT NOT NULL,
    command TEXT NOT NULL,
    namespace TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    request_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    material_ref TEXT,
    outcome TEXT NOT NULL,
    proof_ref TEXT,
    occurred_at TEXT NOT NULL,
    UNIQUE(source_registry, command)
) STRICT;
CREATE INDEX lifecycle_witness_material ON lifecycle_witness(source_registry, material_ref, outcome);
CREATE INDEX lifecycle_witness_subject ON lifecycle_witness(source_registry, namespace, subject_ref, outcome, scope);
CREATE TRIGGER lifecycle_witness_no_update BEFORE UPDATE ON lifecycle_witness
BEGIN SELECT RAISE(ABORT, 'immutable lifecycle witness'); END;
CREATE TRIGGER lifecycle_witness_no_delete BEFORE DELETE ON lifecycle_witness
BEGIN SELECT RAISE(ABORT, 'immutable lifecycle witness'); END;
"""


def encode(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'), sort_keys=True)


def fingerprint(*parts):
    return sha256(encode(parts).encode('ascii')).hexdigest()


def event_replay(db, principal, key, binding):
    row = db.execute('SELECT request_id, state, binding FROM lifecycle_events WHERE principal=? AND command_key=?',
                     (principal, key)).fetchone()
    if row is None:
        return None
    if row[2] != binding:
        raise IdempotencyConflict('Lifecycle key is already bound to a different action.')
    return Receipt(row[0], State(row[1]), replayed=True)


def append_event(db, request_id, principal, key, binding, operation, state, now,
                 *, task_id=None, outcome=None, proof_ref=None):
    db.execute(
        '''INSERT INTO lifecycle_events
           (request_id,principal,command_key,binding,operation,state,occurred_at,task_id,outcome,proof_ref)
           VALUES (?,?,?,?,?,?,?,?,?,?)''',
        (request_id, principal, key, binding, operation, state, now, task_id, outcome, proof_ref),
    )


def read_request(db, request_id):
    row = db.execute(
        '''SELECT namespace,subject_ref,kind,scope,material_ref,policy_version,state,created_at,expiry_only
           FROM lifecycle_requests WHERE id=?''', (request_id,),
    ).fetchone()
    if row is None:
        return None
    return Request(request_id, Subject(Namespace(row[0]), row[1]),
                   Selection(Kind(row[2]), Scope(row[3]), row[4]), row[5], State(row[6]), row[7], bool(row[8]))


@dataclass(frozen=True)
class Request:
    id: str = field(repr=False)
    subject: Subject
    selection: Selection
    policy_version: str | None
    state: State
    created_at: str
    expiry_only: bool = False


class SyntheticLifecycleRepository(DispatchRepository):
    """A distinct application ID. A working registry cannot be opened here."""

    application_id = 0x50524C31
    schema_version = 1
    schema = SCHEMA + DISPATCH_SCHEMA + _LIFECYCLE_SCHEMA


@dataclass(frozen=True)
class Checkpoint:
    identity: str
    sequence: int

    def __post_init__(self):
        validate_uuid(self.identity)
        if type(self.sequence) is not int or self.sequence < 0:
            raise RegistryUnavailable('Invalid independent lifecycle checkpoint.')


@dataclass(frozen=True)
class RecoveryView:
    available: TestInventory
    held: frozenset[str] = field(repr=False)
    suppressed: frozenset[str] = field(repr=False)


class SyntheticWitnessRepository(PrivacyRepository):
    """A separate TEST authority, stored and retained independently of backups."""

    application_id = 0x5052574C
    schema_version = 1
    schema = _WITNESS_SCHEMA

    def _check_contents(self, db):
        # There are no consent documents in the independent evidence store.
        pass

    @staticmethod
    def _checkpoint(db):
        identity = db.execute('SELECT registry_id FROM registry_identity').fetchone()[0]
        sequence = db.execute('SELECT COALESCE(MAX(sequence), 0) FROM lifecycle_witness').fetchone()[0]
        return Checkpoint(identity, sequence)

    def checkpoint(self, expected=None):
        with self._transaction() as db:
            return self._checkpoint(db) if expected is None else self._require_checkpoint(db, expected)

    @classmethod
    def _require_checkpoint(cls, db, expected):
        current = cls._checkpoint(db)
        if (not isinstance(expected, Checkpoint) or expected.identity != current.identity
                or expected.sequence > current.sequence):
            raise RegistryUnavailable('Independent lifecycle evidence is missing or stale.')
        return current

    def record(self, expected, source, command, request, selection, outcome, now, proof_ref=None):
        with self._transaction(write=True) as db:
            current = self._require_checkpoint(db, expected)
            # Outcome proofs and mark identities must have been checked at the service boundary.
            values = (request.subject.namespace, request.subject.identifier, request.id, selection.scope,
                      selection.material_ref, outcome, proof_ref, now)
            stored = db.execute(
                '''SELECT namespace,subject_ref,request_id,scope,material_ref,outcome,proof_ref
                   FROM lifecycle_witness WHERE source_registry=? AND command=?''', (source, command),
            ).fetchone()
            if stored is not None:
                if stored != values[:-1]:
                    raise IdempotencyConflict('Independent lifecycle evidence has a conflicting action.')
                return current
            cursor = db.execute(
                '''INSERT INTO lifecycle_witness
                   (source_registry,command,namespace,subject_ref,request_id,scope,material_ref,outcome,proof_ref,occurred_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)''', (source, command, *values),
            )
            return Checkpoint(current.identity, cursor.lastrowid)

    def recover(self, expected, source, inventory):
        """Apply tombstones/holds before exposing any recovered TEST projection."""
        shown, held, suppressed = [], set(), set()
        with self._transaction() as db:
            self._require_checkpoint(db, expected)
            for material in inventory.materials:
                if db.execute(
                    '''SELECT 1 FROM lifecycle_witness WHERE source_registry=? AND material_ref=?
                       AND outcome=? LIMIT 1''',
                    (source, material.ref, Outcome.VERIFIED_TEST_REMOVAL),
                ).fetchone():
                    suppressed.add(material.ref)
                    continue
                # A material hold survives missing or changed owner metadata after restore.
                reference_hold = db.execute(
                    '''SELECT 1 FROM lifecycle_witness WHERE source_registry=? AND material_ref=?
                       AND outcome=? LIMIT 1''', (source, material.ref, Outcome.RESTRICTED),
                ).fetchone()
                owner = material.owner
                category_scope = next((scope for scope in (Scope.WORKS, Scope.SOURCE_PHOTOS)
                                       if scope.includes(material.category)), None)
                subject_hold = owner and db.execute(
                    '''SELECT 1 FROM lifecycle_witness WHERE source_registry=? AND namespace=? AND subject_ref=?
                       AND scope IN (?,?) AND outcome=? LIMIT 1''',
                    (source, owner.namespace, owner.identifier, Scope.SUBJECT, category_scope, Outcome.RESTRICTED),
                ).fetchone()
                if reference_hold or subject_hold:
                    held.add(material.ref)
                shown.append(material)
        return RecoveryView(TestInventory(tuple(shown)), frozenset(held), frozenset(suppressed))
