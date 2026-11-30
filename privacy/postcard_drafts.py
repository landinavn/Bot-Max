"""Explicitly provisioned storage for synthetic drafts and fixture artifacts."""

from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from time import time
from uuid import uuid4

from .errors import PrivacyAccessDenied
from .max_adapter import Peer
from .models import Permission, Product, Scope, ScopeKind, validate_uuid
from .repository import PrivacyRepository


class Step(StrEnum):
    CHOICE = 'choice'
    DOCUMENTS = 'documents'
    PHOTO = 'photo'
    TEXT = 'text'
    PROCESSING = 'processing'
    CLOSED = 'closed'


@dataclass(frozen=True)
class Draft:
    peer: Peer
    scope: Scope
    text_operation: str
    image_operation: str
    expires: int
    step: Step
    choice: str | None
    expected: Permission | None
    material: str | None


class PostcardDraftRepository(PrivacyRepository):
    """No application database, URLs, MAX payloads, or provider SDKs."""

    application_id = 0x50524431
    schema_version = 1
    schema = """
        CREATE TABLE registry_identity (singleton INTEGER PRIMARY KEY CHECK (singleton=1), registry_id TEXT NOT NULL);
        CREATE TABLE authority (singleton INTEGER PRIMARY KEY CHECK (singleton=1), registry TEXT NOT NULL, key_digest TEXT NOT NULL);
        CREATE TABLE drafts (
            seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, owner TEXT NOT NULL, chat INTEGER NOT NULL,
            product TEXT NOT NULL CHECK (product='postcards'), material_id TEXT UNIQUE NOT NULL,
            text_operation TEXT UNIQUE NOT NULL, image_operation TEXT UNIQUE NOT NULL,
            expires INTEGER NOT NULL, step TEXT NOT NULL, choice TEXT, expected TEXT, material TEXT
        );
        CREATE INDEX draft_owner ON drafts(owner, chat, seq);
        CREATE TABLE artifacts (
            draft TEXT NOT NULL REFERENCES drafts(id), slot TEXT NOT NULL, operation TEXT NOT NULL,
            payload BLOB NOT NULL, checksum TEXT NOT NULL, PRIMARY KEY(draft,slot)
        );
        CREATE TABLE fixture_entitlements (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('promo', 'trial', 'credit', 'paid_order', 'admin'))
        );
        CREATE TABLE fixture_settlements (
            operation TEXT PRIMARY KEY, owner TEXT NOT NULL, unit TEXT NOT NULL REFERENCES fixture_entitlements(id),
            state TEXT NOT NULL CHECK (state IN ('reserved', 'result_confirmed', 'charged', 'released', 'review')),
            evidence TEXT
        );
        CREATE UNIQUE INDEX one_live_reservation ON fixture_settlements(unit) WHERE state <> 'released';
    """

    def _check_contents(self, db):
        # Fixture artifacts are checked against their bound operation on each read.
        pass

    def bind(self, registry_identity, key):
        fingerprint = sha256(key).hexdigest()
        with self._transaction(write=True) as db:
            db.execute('INSERT OR IGNORE INTO authority VALUES (1,?,?)', (registry_identity, fingerprint))
            if db.execute('SELECT registry,key_digest FROM authority').fetchone() != (registry_identity, fingerprint):
                raise PrivacyAccessDenied('Draft repository belongs to another privacy authority.')

    @staticmethod
    def _find(db, peer, draft_id=None):
        rows = db.execute(
            """SELECT id,material_id,text_operation,image_operation,expires,step,choice,expected,material
                 FROM drafts WHERE owner=? AND chat=? AND (? IS NULL OR id=?) ORDER BY seq DESC LIMIT 1""",
            (peer.actor.subject.identifier, peer.chat_id, draft_id, draft_id),
        ).fetchone()
        if rows:
            order, material, text_op, image_op, expires, step, choice, expected, binding = rows
            return Draft(peer, Scope(ScopeKind.MATERIAL, Product.POSTCARDS, order, material),
                         text_op, image_op, expires, Step(step), choice,
                         Permission(expected) if expected else None, binding)
        return None

    def find(self, peer, draft_id=None):
        if draft_id is not None:
            validate_uuid(draft_id)
        with self._transaction() as db:
            return self._find(db, peer, draft_id)

    def create(self, peer, previous=None):
        with self._transaction(write=True) as db:
            latest = self._find(db, peer)
            if (latest and latest.scope.order_id) != previous:
                return None
            order, material, text_op, image_op = (str(uuid4()) for _ in range(4))
            db.execute(
                """INSERT INTO drafts(id,owner,chat,product,material_id,text_operation,image_operation,expires,step)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (order, peer.actor.subject.identifier, peer.chat_id, Product.POSTCARDS,
                 material, text_op, image_op, int(time()) + 900, Step.CHOICE),
            )
            return self._find(db, peer, order)

    def advance(self, draft, step, *, choice=None, expected=None):
        with self._transaction(write=True) as db:
            self._assert_current(db, draft)
            db.execute('UPDATE drafts SET step=?,choice=?,expected=? WHERE id=?',
                       (step, choice or draft.choice, expected, draft.scope.order_id))
            return self._find(db, draft.peer, draft.scope.order_id)

    def bind_material(self, draft, material):
        with self._transaction(write=True) as db:
            self._assert_current(db, draft)
            db.execute('UPDATE drafts SET material=? WHERE id=?', (material, draft.scope.order_id))
            return self._find(db, draft.peer, draft.scope.order_id)

    def save_photo(self, draft, value):
        with self._transaction(write=True) as db:
            self._assert_current(db, draft)
            self._record(db, draft, 'photo', value)
            db.execute('UPDATE drafts SET step=? WHERE id=?', (Step.TEXT, draft.scope.order_id))

    def freeze_text(self, draft, value):
        with self._transaction(write=True) as db:
            self._assert_current(db, draft)
            self._record(db, draft, 'wish', value)
            db.execute('UPDATE drafts SET step=? WHERE id=?', (Step.PROCESSING, draft.scope.order_id))
            return self._find(db, draft.peer, draft.scope.order_id)

    @classmethod
    def _assert_current(cls, db, draft):
        if cls._find(db, draft.peer, draft.scope.order_id) != draft:
            raise PrivacyAccessDenied('Draft state changed concurrently.')

    @staticmethod
    def _operation(draft, slot):
        return {'photo': draft.scope.material_id, 'wish': draft.text_operation,
                'corrected': draft.text_operation, 'result': draft.image_operation}[slot]

    @classmethod
    def _checksum(cls, draft, slot, data):
        context = (f'{draft.peer.actor.subject.identifier}:{draft.peer.chat_id}:{draft.scope.product}:'
                   f'{draft.scope.order_id}:{draft.scope.material_id}:{draft.material}:'
                   f'{slot}:{cls._operation(draft, slot)}').encode('ascii')
        return sha256(context + b'\0' + data).hexdigest()

    @classmethod
    def _record(cls, db, draft, slot, value):
        if type(value) not in (bytes, str):
            raise ValueError('Expected a synthetic fixture artifact.')
        data = (b't' + value.encode('utf-8')) if isinstance(value, str) else b'b' + value
        if len(data) < 2 or len(data) > 8 * 1024 * 1024:
            raise ValueError('Empty or oversized fixture artifact.')
        checksum = cls._checksum(draft, slot, data)
        db.execute('INSERT INTO artifacts VALUES (?,?,?,?,?)',
                   (draft.scope.order_id, slot, cls._operation(draft, slot), data, checksum))

    def save_outcome(self, draft, slot, value):
        if slot not in ('corrected', 'result') or draft.step is not Step.PROCESSING:
            raise PrivacyAccessDenied('Invalid outcome slot.')
        with self._transaction(write=True) as db:
            self._assert_current(db, draft)
            self._record(db, draft, slot, value)

    def artifact(self, draft, slot):
        with self._transaction() as db:
            if not self._find(db, draft.peer, draft.scope.order_id):
                raise PrivacyAccessDenied('Artifact owner does not match.')
            row = db.execute('SELECT operation,payload,checksum FROM artifacts WHERE draft=? AND slot=?',
                             (draft.scope.order_id, slot)).fetchone()
        if row is None:
            return None
        operation, data, checksum = row
        if (operation != self._operation(draft, slot) or data[:1] not in (b't', b'b')
                or checksum != self._checksum(draft, slot, data)):
            raise PrivacyAccessDenied('Fixture artifact integrity check failed.')
        value = data[1:].decode('utf-8') if data[:1] == b't' else data[1:]
        return value, checksum
