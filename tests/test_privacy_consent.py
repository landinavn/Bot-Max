from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import os
from pathlib import Path
import socket
import sqlite3
import stat
import subprocess
import sys
from threading import Barrier
from uuid import uuid4

import pytest

from privacy import DocumentRegistry, PrivacyRepository, PrivacyService, PrivacySettings
from privacy.documents import DocumentStatus
from privacy.errors import (
    DocumentConflict, DocumentUnavailable, IdempotencyConflict, InvalidPrivacyInput,
    PrivacyAccessDenied, RegistryUnavailable, RegistryVersionError,
)
from privacy.models import Action, Actor, Evidence, Permission, Product, Purpose, Scope, ScopeKind
from privacy.requirements import Input, PRODUCT_RULES, Stage, TechnicalCheck


def key():
    return str(uuid4())


@pytest.fixture
def path(tmp_path):
    directory = tmp_path / 'private'
    directory.mkdir(mode=0o700)
    return directory / 'privacy.sqlite3'


@pytest.fixture
def repository(path):
    return PrivacyRepository.initialize(path)


@pytest.fixture
def service(repository):
    return PrivacyService(repository)


def active(repository, kind, version='1', language='ru'):
    documents = DocumentRegistry(repository)
    draft = documents.register_draft(kind, version, language, f'TEST — exact text {version}\r\n ')
    documents.approve(draft.reference.document_id)
    return documents.activate(draft.reference.document_id)


def test_exact_document_and_distinct_actions(repository, service):
    actor = Actor.from_max(100)
    for kind, scope, action in (
        (Permission.PERSONAL_DATA, Scope(), Action.GRANT),
        (Permission.TERMS, Scope(), Action.ACCEPT),
        (Permission.THIRD_PARTY_PHOTO, Scope(ScopeKind.ORDER, Product.CARTOON, key()), Action.ATTEST),
        (Permission.CHILD_REPRESENTATIVE, Scope(ScopeKind.ORDER, Product.DED_MOROZ, key()), Action.ATTEST),
    ):
        document = active(repository, kind)
        assert document.reference.sha256 == sha256(document.text.encode('utf-8')).hexdigest()
        assert document.created_at <= document.approved_at <= document.effective_at
        assert service.current_document(kind) == document
        assert not service.has_permission(actor, kind, scope)
        event = service.confirm(actor, kind, scope, document.reference, key())
        assert event.document == document.reference and event.action is action
        assert event.occurred_at.utcoffset() == timedelta(0)
        assert event.evidence is Evidence.MAX_EXPLICIT_ACTION
        assert service.has_permission(actor, kind, scope)
    assert len(service.history(actor, limit=2)) == 2
    cursor = service.history(actor, limit=2)[-1].event_id
    assert len(service.history(actor, before_event_id=cursor)) == 2


def test_decline_and_revoke_marketing_are_independent(repository, service):
    actor = Actor.from_max(100)
    scope = Scope()
    marketing = active(repository, Permission.MARKETING)
    terms = active(repository, Permission.TERMS)
    service.confirm(actor, terms.kind, scope, terms.reference, key())
    assert not service.allows_marketing_messages(actor)
    assert service.decline(actor, marketing.kind, scope, marketing.reference, key()).action is Action.DECLINE
    assert not service.allows_promotional_offers(actor)
    service.confirm(actor, marketing.kind, scope, marketing.reference, key())
    assert service.allows_marketing_messages(actor)
    assert service.allows_promotional_offers(actor)
    with pytest.raises(InvalidPrivacyInput):
        service.confirm(actor, marketing.kind, Scope(ScopeKind.PRODUCT, Product.SONG), marketing.reference, key())
    assert service.revoke(actor, marketing.kind, scope, marketing.reference, key()).action is Action.REVOKE
    assert not service.allows_marketing_messages(actor)
    assert service.has_permission(actor, terms.kind, scope)
    with pytest.raises(InvalidPrivacyInput):
        service.revoke(actor, terms.kind, scope, terms.reference, key())


def test_reconfirmation_policy_and_retired_document_withdrawal(repository, service):
    actor = Actor.from_max(100)
    kind, scope = Permission.PERSONAL_DATA, Scope()
    strict = PrivacyService(repository, require_current=(kind,))
    first = active(repository, kind)
    first_request = key()
    original = strict.confirm(actor, kind, scope, first.reference, first_request)
    second = active(repository, kind, '2')
    assert strict.confirm(actor, kind, scope, first.reference, first_request) == original
    assert DocumentRegistry(repository).get(first.reference.document_id).status is DocumentStatus.RETIRED
    assert service.has_permission(actor, kind, scope)
    assert not strict.has_permission(actor, kind, scope)
    assert strict.needs_reconfirmation(actor, kind, scope)
    strict.revoke(actor, kind, scope, first.reference, key())
    assert not service.has_permission(actor, kind, scope)
    assert not strict.needs_reconfirmation(actor, kind, scope)
    strict.confirm(actor, kind, scope, second.reference, key())
    with pytest.raises(DocumentUnavailable):
        strict.revoke(actor, kind, scope, first.reference, key())
    assert strict.has_permission(actor, kind, scope)
    assert not strict.needs_reconfirmation(actor, kind, scope)
    DocumentRegistry(repository).retire(second.reference.document_id)
    assert not service.has_permission(actor, kind, scope)
    strict.revoke(actor, kind, scope, second.reference, key())


def test_forged_or_inactive_document_references_never_create_events(repository, service):
    actor, scope = Actor.from_max(100), Scope()
    doc = active(repository, Permission.PERSONAL_DATA)
    with pytest.raises(DocumentUnavailable):
        service.confirm(actor, doc.kind, scope, replace(doc.reference, version='2'), key())
    with pytest.raises(DocumentUnavailable):
        service.confirm(actor, doc.kind, scope, replace(doc.reference, sha256='0' * 64), key())
    with pytest.raises(DocumentUnavailable):
        service.confirm(actor, Permission.PHOTO, scope, doc.reference, key())
    documents = DocumentRegistry(repository)
    draft = documents.register_draft(doc.kind, '2', 'ru', 'TEST draft')
    for status in (DocumentStatus.DRAFT, DocumentStatus.APPROVED):
        assert documents.get(draft.reference.document_id).status == status
        with pytest.raises(DocumentUnavailable):
            service.confirm(actor, doc.kind, scope, draft.reference, key())
        if status is DocumentStatus.DRAFT:
            with pytest.raises(DocumentConflict):
                documents.activate(draft.reference.document_id)
            documents.approve(draft.reference.document_id)
    assert service.history(actor) == ()


def test_document_versions_and_event_history_are_immutable(repository, service):
    doc = active(repository, Permission.PHOTO)
    documents = DocumentRegistry(repository)
    actor = Actor.from_max(100)
    event = service.confirm(actor, doc.kind, Scope(), doc.reference, key())
    with pytest.raises(DocumentConflict):
        documents.register_draft(doc.kind, doc.reference.version, doc.language, 'TEST revision')
    with closing(sqlite3.connect(repository.path)) as db:
        for sql in (
            "UPDATE documents SET body = 'TEST replacement'",
            'DELETE FROM documents',
            "UPDATE consent_events SET action = 'revoke'",
            'DELETE FROM consent_events',
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)
    assert documents.get(doc.reference.document_id) == doc
    assert service.history(actor) == (event,)


def test_subject_isolation_and_linking_contract(repository, service):
    from private_media import Access, Owner

    source = Actor.from_max(100)
    other = Actor.from_max(101)
    account = Actor.from_web('00000000-0000-4000-8000-000000000100')
    document = active(repository, Permission.PERSONAL_DATA)
    scope = Scope()
    for access in (
        Access(Owner(source.subject.namespace, source.subject.identifier)),
        Access(Owner(account.subject.namespace, account.subject.identifier)),
    ):
        assert access.owner.identifier
    service.confirm(source, document.kind, scope, document.reference, key())
    for call in (
        lambda: service.confirm(other, document.kind, scope, document.reference, key(), subject=source.subject),
        lambda: service.decline(other, document.kind, scope, document.reference, key(), subject=source.subject),
        lambda: service.revoke(other, document.kind, scope, document.reference, key(), subject=source.subject),
        lambda: service.has_permission(other, document.kind, scope, subject=source.subject),
        lambda: service.history(other, subject=source.subject),
    ):
        with pytest.raises(PrivacyAccessDenied):
            call()
    # Simulated account association, as returned by a future trusted identity adapter.
    account_links = {source.subject.identifier: account.subject.identifier}
    web_actor = Actor.from_web(account_links[source.subject.identifier])
    assert service.history(web_actor) == ()
    assert not service.has_permission(web_actor, document.kind, scope)
    service.confirm(web_actor, document.kind, scope, document.reference, key())
    assert service.history(web_actor)[0].evidence is Evidence.WEB_EXPLICIT_ACTION
    assert len(service.history(source)) == 1
    assert service.history(other) == ()
    with pytest.raises(InvalidPrivacyInput):
        Actor.from_web(source.subject.identifier)


def test_order_material_product_and_global_scopes_are_exact(repository, service):
    actor = Actor.from_max(100)
    order_a, order_b, item_a, item_b = key(), key(), key(), key()
    material = Scope(ScopeKind.MATERIAL, Product.POSTCARDS, order_a, item_a)
    other_scopes = (
        replace(material, material_id=item_b), replace(material, order_id=order_b),
        replace(material, product=Product.PHOTOSESSION),
    )
    doc = active(repository, Permission.PORTFOLIO)
    service.confirm(actor, doc.kind, material, doc.reference, key())
    assert service.allows_portfolio_publication(actor, material)
    assert not any(service.allows_portfolio_publication(actor, scope) for scope in other_scopes)
    photo = active(repository, Permission.PHOTO)
    for scope in (Scope(), Scope(ScopeKind.PRODUCT, Product.POSTCARDS),
                  Scope(ScopeKind.ORDER, Product.POSTCARDS, order_a)):
        service.confirm(actor, photo.kind, scope, photo.reference, key())
        assert service.has_permission(actor, photo.kind, scope)
        assert not service.has_permission(actor, photo.kind, material)
        assert not service.has_permission(actor, photo.kind, replace(scope, order_id=order_b)
                                          if scope.kind is ScopeKind.ORDER else other_scopes[0])


def test_analytics_purposes_are_independent(repository, service):
    web = Actor.from_web(key())
    max_actor = Actor.from_max(100)
    doc = active(repository, Permission.ANALYTICS)
    scope = Scope(purpose=Purpose.BROWSER_ANALYTICS)
    service.confirm(web, doc.kind, scope, doc.reference, key())
    assert service.allows_browser_analytics(web)
    assert not service.allows_offline_conversions(web)
    with pytest.raises(PrivacyAccessDenied):
        service.confirm(max_actor, doc.kind, scope, doc.reference, key())
    with pytest.raises(InvalidPrivacyInput):
        service.confirm(web, doc.kind, Scope(), doc.reference, key())
    service.confirm(max_actor, doc.kind, Scope(purpose=Purpose.OFFLINE_CONVERSIONS), doc.reference, key())
    assert service.allows_offline_conversions(max_actor)


def test_concurrent_idempotency_and_payload_conflict(repository, service):
    actor = Actor.from_max(100)
    doc = active(repository, Permission.MARKETING)
    request = key()
    ready = Barrier(8)

    def confirm():
        ready.wait(timeout=5)
        return service.confirm(actor, doc.kind, Scope(), doc.reference, request)

    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda _: confirm(), range(8)))
    assert all(event == results[0] for event in results)
    assert service.history(actor) == (results[0],)
    with pytest.raises(IdempotencyConflict):
        service.decline(actor, doc.kind, Scope(), doc.reference, request)
    other = Actor.from_max(101)
    assert service.confirm(other, doc.kind, Scope(), doc.reference, request).event_id != results[0].event_id


def test_concurrent_conflicting_actions_are_serialized(repository, service):
    doc = active(repository, Permission.PHOTO)
    actor = Actor.from_max(100)
    ready = Barrier(2)
    request = key()

    def compete(record):
        ready.wait(timeout=5)
        try:
            return record(actor, doc.kind, Scope(), doc.reference, request)
        except IdempotencyConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(compete, (service.confirm, service.decline)))
    winner, = (event for event in results if event is not None)
    assert service.history(actor) == (winner,)
    assert service.has_permission(actor, doc.kind, Scope()) == (winner.action is Action.GRANT)


def test_history_survives_new_process(repository, service):
    doc = active(repository, Permission.PHOTO)
    event = service.confirm(Actor.from_max(100), doc.kind, Scope(), doc.reference, key())
    code = """from pathlib import Path
import sys
from privacy import PrivacyRepository, PrivacyService
from privacy.models import Actor
service = PrivacyService(PrivacyRepository(Path(sys.argv[1])))
print(service.history(Actor.from_max(100))[0].event_id)
"""
    result = subprocess.run([sys.executable, '-c', code, str(repository.path)], capture_output=True,
                            text=True, check=True, timeout=10)
    assert result.stdout.strip() == str(event.event_id)


def test_missing_and_damaged_registry_are_not_recreated(path, repository):
    for damage in (None, b'not a database', b''):
        path.unlink()
        if damage is not None:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as file:
                file.write(damage)
        with pytest.raises(RegistryUnavailable):
            PrivacyRepository(path)
        assert path.read_bytes() == damage if damage is not None else not path.exists()
        if damage is None:
            path.touch(mode=0o600)
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository.initialize(path)
    assert repository.path == path


def test_wrong_schema_version_fails_even_for_open_service(repository, service):
    with closing(sqlite3.connect(repository.path)) as db:
        db.execute('PRAGMA user_version = 999')
    with pytest.raises(RegistryVersionError):
        service.history(Actor.from_max(100))
    with pytest.raises(RegistryVersionError):
        PrivacyRepository(repository.path)


def test_owner_only_files_during_write_and_reject_unsafe_paths(repository):
    path = repository.path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with repository._transaction(write=True) as db:
        db.execute('PRAGMA user_version = 1')
        journal = Path(str(path) + '-journal')
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600
        assert db.execute('PRAGMA temp_store').fetchone() == (2,)
    assert not journal.exists()
    path.chmod(0o644)
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository(path)
    path.chmod(0o600)
    link = path.with_name('alias.sqlite3')
    link.symlink_to(path)
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository(link)
    journal.symlink_to(path)
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository(path)
    journal.unlink()
    path.parent.chmod(0o755)
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository(path)


def test_no_sensitive_evidence_or_logs(repository, service, caplog):
    actor = Actor.from_max(198765401)
    doc = active(repository, Permission.PHOTO)
    untrusted = 'TEST secret text https://example.invalid/?token=secret'
    with pytest.raises(InvalidPrivacyInput) as error:
        service.confirm(actor, doc.kind, Scope(), doc.reference, untrusted)
    assert untrusted not in str(error.value)
    service.confirm(actor, doc.kind, Scope(), doc.reference, key())
    assert actor.subject.identifier not in repr(service.history(actor))
    assert untrusted not in repository.path.read_bytes().decode('utf-8', errors='ignore')
    assert not caplog.records


def test_existing_users_and_ledger_are_untouched_without_network(repository, service, tmp_path, monkeypatch):
    def deny_network(*args, **kwargs):
        pytest.fail('Consent core opened a network connection')

    monkeypatch.setattr(socket.socket, 'connect', deny_network)
    monkeypatch.setattr(socket.socket, 'connect_ex', deny_network)
    ledger = tmp_path / 'synthetic-ledger.sqlite3'
    with closing(sqlite3.connect(ledger)) as db, db:
        db.executescript(
            'CREATE TABLE users (id INTEGER PRIMARY KEY, credits INT); INSERT INTO users VALUES (100, 7);'
            'CREATE TABLE ledger (id INTEGER PRIMARY KEY, amount INT); INSERT INTO ledger VALUES (1, 500);'
        )
    initial = ledger.read_bytes()
    actor = Actor.from_max(100)
    doc = active(repository, Permission.MARKETING)
    assert service.history(actor) == ()
    assert not service.allows_marketing_messages(actor)
    service.decline(actor, doc.kind, Scope(), doc.reference, key())
    assert ledger.read_bytes() == initial


def test_flags_default_off_and_pilot_is_explicit(path):
    actor = Actor.from_max(100)
    defaults = PrivacySettings.from_env({})
    assert not defaults.enforces(actor) and defaults.open_registry() is None
    env = {'PRIVACY_ENABLED': 'true', 'PRIVACY_ENFORCEMENT': 'true',
           'PRIVACY_REGISTRY': str(path), 'PRIVACY_PILOT_USER_ID': '100'}
    settings = PrivacySettings.from_env(env)
    assert settings.enforces(actor)
    assert not settings.enforces(Actor.from_max(101))
    assert not settings.enforces(Actor.from_web(key()))
    with pytest.raises(RegistryUnavailable):
        settings.open_registry()
    assert not path.exists()
    result = subprocess.run(
        [sys.executable, '-c', 'import bot; import sys; assert "privacy" not in sys.modules'],
        env={**os.environ, 'PRIVACY_REGISTRY': str(path), 'PRIVACY_ENABLED': 'false'},
        check=True, capture_output=True, timeout=10,
    )
    assert result.stdout == b''
    assert not path.exists()


def test_product_matrix_separates_inputs_proposals_and_security_policy(service):
    import media_policy

    assert set(PRODUCT_RULES) == set(Product) == media_policy.PRODUCTS
    assert {product for product, rule in PRODUCT_RULES.items() if rule.private_media_blocked} == (
        media_policy.PRODUCTS - media_policy.SUPPORTED
    )
    for product, rule in PRODUCT_RULES.items():
        for stage in Stage:
            requirements = service.requirements(product, rule.possible_inputs, stage, external_ai=True)
            assert requirements.legally_approved == frozenset()
            assert TechnicalCheck.SUBJECT_AND_RESOURCE_OWNERSHIP in requirements.technical
            assert TechnicalCheck.PROVIDER_AND_PRIVATE_MEDIA_POLICY in requirements.technical
    requirements = service.requirements(
        Product.DED_MOROZ, frozenset({Input.THIRD_PARTY_PHOTO, Input.MULTIPLE_PEOPLE, Input.CHILD_DETAILS}),
        Stage.BEFORE_PAID_GENERATION, external_ai=True,
    )
    assert requirements.private_media_blocked
    assert requirements.proposed == {
        Permission.PERSONAL_DATA, Permission.PHOTO, Permission.THIRD_PARTY_PHOTO,
        Permission.CHILD_REPRESENTATIVE, Permission.TERMS,
    }
    with pytest.raises(InvalidPrivacyInput):
        service.requirements(Product.SONG, frozenset({Input.OWN_PHOTO}), Stage.BEFORE_COLLECTION)
