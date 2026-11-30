"""Explicit document lifecycle, with exact UTF-8 content preserved."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from hashlib import sha256
from uuid import uuid4

from .errors import DocumentConflict, DocumentUnavailable, InvalidPrivacyInput, RegistryUnavailable
from .models import DocumentRef, Permission, utc_timestamp, validate_language, validate_uuid
from .repository import PrivacyRepository


class DocumentStatus(StrEnum):
    DRAFT = 'draft'
    APPROVED = 'approved'
    ACTIVE = 'active'
    RETIRED = 'retired'


@dataclass(frozen=True)
class Document:
    reference: DocumentRef
    kind: Permission
    language: str
    text: str = field(repr=False)
    status: DocumentStatus
    created_at: datetime
    approved_at: datetime | None
    effective_at: datetime | None
    retired_at: datetime | None


class DocumentRegistry:
    """Privileged internal API. Adapters for end users must expose reads only."""

    def __init__(self, repository: PrivacyRepository):
        self._repository = repository

    def register_draft(self, kind: Permission, version: str, language: str, text: str) -> Document:
        _validate_lookup(kind, language)
        if not isinstance(text, str) or not text.strip() or '\x00' in text:
            raise InvalidPrivacyInput('Expected nonempty document text.')
        try:
            digest = sha256(text.encode('utf-8')).hexdigest()
        except UnicodeError:
            raise InvalidPrivacyInput('Invalid UTF-8 document text.') from None
        reference = DocumentRef(str(uuid4()), version, digest)
        with self._repository._transaction(write=True) as db:
            if db.execute(
                'SELECT 1 FROM documents WHERE kind = ? AND version = ? AND language = ?',
                (kind, version, language),
            ).fetchone():
                raise DocumentConflict('This document version already exists.')
            db.execute(
                '''INSERT INTO documents (id, kind, version, language, body, sha256, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'draft', ?)''',
                (reference.document_id, kind, version, language, text, digest, _now()),
            )
            return self._require(db, reference.document_id)

    def approve(self, document_id: str) -> Document:
        validate_uuid(document_id)
        with self._repository._transaction(write=True) as db:
            document = self._require(db, document_id)
            if document.status is not DocumentStatus.DRAFT:
                raise DocumentConflict('Only a draft can be approved.')
            db.execute(
                "UPDATE documents SET status = 'approved', approved_at = ? WHERE id = ?",
                (_now(), document_id),
            )
            return self._require(db, document_id)

    def activate(self, document_id: str) -> Document:
        """Activate now and retire the preceding version in one transaction."""
        validate_uuid(document_id)
        with self._repository._transaction(write=True) as db:
            document = self._require(db, document_id)
            if document.status is not DocumentStatus.APPROVED:
                raise DocumentConflict('Only an approved document can be activated.')
            now = _now()
            db.execute(
                """UPDATE documents SET status = 'retired', retired_at = ?
                   WHERE kind = ? AND language = ? AND status = 'active'""",
                (now, document.kind, document.language),
            )
            db.execute(
                "UPDATE documents SET status = 'active', effective_at = ? WHERE id = ?",
                (now, document_id),
            )
            return self._require(db, document_id)

    def retire(self, document_id: str) -> Document:
        validate_uuid(document_id)
        with self._repository._transaction(write=True) as db:
            if self._require(db, document_id).status is not DocumentStatus.ACTIVE:
                raise DocumentConflict('Only an active document can be retired.')
            db.execute(
                "UPDATE documents SET status = 'retired', retired_at = ? WHERE id = ?",
                (_now(), document_id),
            )
            return self._require(db, document_id)

    def get(self, document_id: str) -> Document:
        validate_uuid(document_id)
        with self._repository._transaction() as db:
            return self._require(db, document_id)

    def current(self, kind: Permission, language: str = 'ru') -> Document | None:
        _validate_lookup(kind, language)
        with self._repository._transaction() as db:
            return self._current(db, kind, language)

    @staticmethod
    def _current(db, kind, language):
        row = db.execute(
            "SELECT * FROM documents WHERE kind = ? AND language = ? AND status = 'active'",
            (kind, language),
        ).fetchone()
        return _document(row) if row else None

    @staticmethod
    def _require(db, document_id):
        row = db.execute('SELECT * FROM documents WHERE id = ?', (document_id,)).fetchone()
        if row is None:
            raise DocumentUnavailable('Document is unavailable.')
        return _document(row)


def _now() -> str:
    return utc_timestamp(datetime.now(timezone.utc))


def _validate_lookup(kind: Permission, language: str) -> None:
    if not isinstance(kind, Permission):
        raise InvalidPrivacyInput('Invalid document kind.')
    validate_language(language)


def _document(row) -> Document:
    identifier, kind, version, language, text, digest, status, created, approved, effective, retired = row
    try:
        if sha256(text.encode('utf-8')).hexdigest() != digest:
            raise ValueError
        return Document(
            DocumentRef(identifier, version, digest), Permission(kind), language, text, DocumentStatus(status),
            datetime.fromisoformat(created),
            datetime.fromisoformat(approved) if approved else None,
            datetime.fromisoformat(effective) if effective else None,
            datetime.fromisoformat(retired) if retired else None,
        )
    except (ValueError, TypeError):
        raise RegistryUnavailable('Privacy document integrity check failed.') from None
