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
        event = service.confirm(actor, kind, scope, document.reference, key()).event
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
    assert service.decline(actor, marketing.kind, scope, marketing.reference, key()).event.action is Action.DECLINE
    assert not service.allows_promotional_offers(actor)
    service.confirm(actor, marketing.kind, scope, marketing.reference, key())
    assert service.allows_marketing_messages(actor)
    assert service.allows_promotional_offers(actor)
    with pytest.raises(InvalidPrivacyInput):
        service.confirm(actor, marketing.kind, Scope(ScopeKind.PRODUCT, Product.SONG), marketing.reference, key())
    assert service.revoke(actor, marketing.kind, scope, marketing.reference, key()).event.action is Action.REVOKE
    assert not service.allows_marketing_messages(actor)
    assert service.has_permission(actor, terms.kind, scope)
    with pytest.raises(InvalidPrivacyInput):
        service.revoke(actor, terms.kind, scope, terms.reference, key())


def test_reconfirmation_policy_and_retired_document_withdrawal(repository, service):
    actor = Actor.from_max(100)
    kind, scope = Permission.PERSONAL_DATA, Scope()
    strict = service
    carry_forward = PrivacyService(repository, allow_previous=(kind,))
    first = active(repository, kind)
    first_request = key()
    original = strict.confirm(actor, kind, scope, first.reference, first_request)
    second = active(repository, kind, '2')
    replay = strict.confirm(actor, kind, scope, first.reference, first_request)
    assert replay.replayed and replay.event == original.event
    assert DocumentRegistry(repository).get(first.reference.document_id).status is DocumentStatus.RETIRED
    assert carry_forward.has_permission(actor, kind, scope)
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
    event = service.confirm(actor, doc.kind, Scope(), doc.reference, key()).event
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
    assert sum(not result.replayed for result in results) == 1
    assert all(result.event == results[0].event for result in results)
    assert service.history(actor) == (results[0].event,)
    with pytest.raises(IdempotencyConflict):
        service.decline(actor, doc.kind, Scope(), doc.reference, request)
    other = Actor.from_max(101)
    assert service.confirm(other, doc.kind, Scope(), doc.reference, request).event.event_id != results[0].event.event_id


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
    winner, = (result.event for result in results if result is not None)
    assert service.history(actor) == (winner,)
    assert service.has_permission(actor, doc.kind, Scope()) == (winner.action is Action.GRANT)


def test_history_survives_new_process(repository, service):
    doc = active(repository, Permission.PHOTO)
    event = service.confirm(Actor.from_max(100), doc.kind, Scope(), doc.reference, key()).event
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
        db.execute('PRAGMA user_version = 2')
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


def test_anchor_survives_registry_loss_and_prevents_reinitialization(path, repository, service):
    actor = Actor.from_max(100)
    doc = active(repository, Permission.PHOTO)
    service.confirm(actor, doc.kind, Scope(), doc.reference, key())
    anchor = path.with_name(path.name + '.required')
    before = anchor.read_bytes()
    path.unlink()
    with pytest.raises(RegistryUnavailable, match='missing'):
        service.has_permission(actor, doc.kind, Scope())
    with pytest.raises(RegistryUnavailable, match='already exists'):
        PrivacyRepository.initialize(path)
    assert anchor.read_bytes() == before
    assert not path.exists()


def test_partial_initialization_keeps_anchor(path, monkeypatch):
    import privacy.repository as storage

    def interrupted(_):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(storage, '_connect', interrupted)
        with pytest.raises(RegistryUnavailable):
            PrivacyRepository.initialize(path)
    anchor = path.with_name(path.name + '.required')
    assert anchor.is_file() and path.stat().st_size == 0
    with pytest.raises(RegistryUnavailable, match='partially initialized'):
        PrivacyRepository(path)
    with pytest.raises(RegistryUnavailable, match='already exists'):
        PrivacyRepository.initialize(path)
    anchor.write_bytes(b'privacy-registry-v1 ')
    with pytest.raises(RegistryUnavailable, match='partial'):
        PrivacyRepository(path)


@pytest.mark.parametrize('replacement', [
    ('consent_events_no_update',
     '''CREATE TRIGGER consent_events_no_update BEFORE UPDATE ON consent_events BEGIN SELECT 1; END;''',
     'TRIGGER'),
    ('active_documents', 'CREATE INDEX active_documents ON documents (kind, language)', 'INDEX'),
    ('consent_state', 'CREATE INDEX consent_state ON consent_events (id)', 'INDEX'),
])
def test_reject_same_name_schema_substitution(repository, service, replacement):
    name, ddl, kind = replacement
    with closing(sqlite3.connect(repository.path)) as db:
        db.executescript(f'DROP {kind} {name}; {ddl}')
    with pytest.raises(RegistryUnavailable, match='schema'):
        service.history(Actor.from_max(100))
    with pytest.raises(RegistryUnavailable, match='schema'):
        PrivacyRepository(repository.path)


def test_anchor_and_db_files_are_private_and_location_isolated(path, repository, tmp_path):
    anchor = path.with_name(path.name + '.required')
    assert stat.S_IMODE(anchor.stat().st_mode) == 0o600
    anchor.chmod(0o640)
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository(path)
    anchor.chmod(0o600)
    for original in (anchor, path):
        alias = path.with_name('hardlink')
        os.link(original, alias)
        with pytest.raises(RegistryUnavailable):
            PrivacyRepository(path)
        alias.unlink()
    moved = anchor.with_name('saved-anchor')
    anchor.rename(moved)
    anchor.symlink_to(moved)
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository(path)
    anchor.unlink()
    moved.rename(anchor)
    public = tmp_path / 'web-root'
    public.mkdir(mode=0o700)
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository.initialize(public / path.name, web_roots=(public,))
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository(path, web_roots=(tmp_path,))
    with pytest.raises(RegistryUnavailable):
        PrivacyRepository.initialize(path.with_name('database.sqlite3'))
    assert list(public.iterdir()) == []


def test_restore_matching_synthetic_backup_checks_integrity(repository, service):
    actor = Actor.from_max(100)
    doc = active(repository, Permission.PHOTO)
    event = service.confirm(actor, doc.kind, Scope(), doc.reference, key()).event
    path = repository.path
    backup = path.with_name('verified-backup.sqlite3')
    backup.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
    lost = path.with_name('unavailable.sqlite3')
    path.rename(lost)
    other = PrivacyRepository.initialize(path.with_name('other.sqlite3')).path
    other.rename(path)
    with pytest.raises(RegistryUnavailable, match='does not match'):
        PrivacyRepository(path)
    backup.replace(path)
    assert PrivacyService(PrivacyRepository(path)).history(actor) == (event,)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('PRAGMA ignore_check_constraints = ON')
        db.execute("UPDATE documents SET status = 'invalid'")
    with pytest.raises(RegistryUnavailable, match='integrity'):
        PrivacyRepository(path)


def test_replayed_confirmation_after_revocation_is_only_a_receipt(repository, service):
    actor = Actor.from_max(100)
    doc = active(repository, Permission.PHOTO)
    original = service.confirm(actor, doc.kind, Scope(), doc.reference, key())
    service.revoke(actor, doc.kind, Scope(), doc.reference, key())
    result = service.confirm(actor, doc.kind, Scope(), doc.reference, original.event.request_id)
    assert not original.replayed and result.replayed and result.event == original.event
    with pytest.raises(TypeError):
        bool(result)
    assert not service.has_permission(actor, doc.kind, Scope())
    assert len(service.history(actor)) == 2


def test_challenge_is_bound_and_one_use(repository, service):
    from privacy.errors import ChallengeUnavailable

    actor = Actor.from_max(100)
    doc = active(repository, Permission.PHOTO)
    other = active(repository, Permission.PHOTO, language='en')
    scope = Scope(ScopeKind.PRODUCT, Product.POSTCARDS)
    challenge = service.issue_challenge(actor, doc.kind, scope, doc.reference, Action.GRANT)
    for bound_actor, bound_scope, bound_document, bound_action in (
        (Actor.from_max(101), scope, doc.reference, Action.GRANT),
        (Actor.from_web(key()), scope, doc.reference, Action.GRANT),
        (actor, Scope(), doc.reference, Action.GRANT),
        (actor, scope, other.reference, Action.GRANT),
        (actor, scope, replace(doc.reference, sha256='0' * 64), Action.GRANT),
        (actor, scope, doc.reference, Action.DECLINE),
    ):
        with pytest.raises(ChallengeUnavailable):
            service.consume_challenge(bound_actor, challenge.token, doc.kind,
                                      bound_scope, bound_document, bound_action)
    result = service.consume_challenge(actor, challenge.token, doc.kind, scope, doc.reference, Action.GRANT)
    assert not result.replayed
    service.revoke(actor, doc.kind, scope, doc.reference, key())
    retry = service.consume_challenge(actor, challenge.token, doc.kind, scope, doc.reference, Action.GRANT)
    assert retry.replayed and retry.event == result.event
    assert challenge.token.encode() not in repository.path.read_bytes()
    assert challenge.token != result.event.request_id
    assert not service.has_permission(actor, doc.kind, scope)


def test_expired_and_superseded_challenges(repository, service, monkeypatch):
    from datetime import datetime, timezone

    from privacy.errors import ChallengeUnavailable

    actor = Actor.from_max(100)
    first = active(repository, Permission.PHOTO)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr('privacy.service._now', lambda: now)
    for ttl in (0, 601, True):
        with pytest.raises(InvalidPrivacyInput):
            service.issue_challenge(actor, first.kind, Scope(), first.reference, Action.GRANT, ttl_seconds=ttl)
    expiring = service.issue_challenge(actor, first.kind, Scope(), first.reference, Action.GRANT, ttl_seconds=1)
    superseded = service.issue_challenge(actor, first.kind, Scope(), first.reference, Action.GRANT)
    now = expiring.expires_at
    with pytest.raises(ChallengeUnavailable):
        service.consume_challenge(actor, expiring.token, first.kind, Scope(), first.reference, Action.GRANT)
    active(repository, Permission.PHOTO, '2')
    with pytest.raises(DocumentUnavailable):
        service.consume_challenge(actor, superseded.token, first.kind, Scope(), first.reference, Action.GRANT)
    assert service.history(actor) == ()


def test_parallel_challenge_consumption_is_atomic(repository, service):
    actor = Actor.from_web(key())
    doc = active(repository, Permission.PHOTO)
    scope = Scope()
    challenge = service.issue_challenge(actor, doc.kind, scope, doc.reference, Action.GRANT)
    ready = Barrier(4)

    def consume(_):
        ready.wait(timeout=5)
        return service.consume_challenge(actor, challenge.token, doc.kind, scope, doc.reference, Action.GRANT)

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(consume, range(4)))
    assert sum(not result.replayed for result in results) == 1
    assert all(result.event == results[0].event for result in results)
    assert service.history(actor) == (results[0].event,)


def test_concurrent_confirmation_and_revocation_always_ends_with_denial(repository, service):
    from privacy.errors import ChallengeUnavailable

    actor = Actor.from_max(100)
    doc = active(repository, Permission.PHOTO)
    scope = Scope(ScopeKind.ORDER, Product.POSTCARDS, key())
    challenge = service.issue_challenge(actor, doc.kind, scope, doc.reference, Action.GRANT)
    withdrawal = service.issue_challenge(actor, doc.kind, Scope(), doc.reference, Action.REVOKE)
    ready = Barrier(2)

    def consume(token, target, action):
        ready.wait(timeout=5)
        return service.consume_challenge(actor, token, doc.kind, target, doc.reference, action)

    with ThreadPoolExecutor(max_workers=2) as workers:
        grant = workers.submit(consume, challenge.token, scope, Action.GRANT)
        revoke = workers.submit(consume, withdrawal.token, Scope(), Action.REVOKE)
        assert revoke.result().event.action is Action.REVOKE
        if grant.exception() is not None:
            assert isinstance(grant.exception(), ChallengeUnavailable)
    assert not service.has_permission(actor, doc.kind, scope)
    assert service.history(actor)[0].action is Action.REVOKE


def test_global_revoke_blocks_local_grants_and_parent_regrant_never_revives_history(repository, service):
    actor = Actor.from_max(100)
    doc = active(repository, Permission.PHOTO)
    global_scope = Scope()
    product = Scope(ScopeKind.PRODUCT, Product.POSTCARDS)
    order = Scope(ScopeKind.ORDER, Product.POSTCARDS, key())
    material = Scope(ScopeKind.MATERIAL, Product.POSTCARDS, order.order_id, key())
    other_product = Scope(ScopeKind.PRODUCT, Product.PHOTOSESSION)
    for scope in (product, order, material, other_product):
        service.confirm(actor, doc.kind, scope, doc.reference, key())
        assert service.has_permission(actor, doc.kind, scope)
    current = active(repository, doc.kind, '2')
    carry_forward = PrivacyService(repository, allow_previous=(doc.kind,))
    assert carry_forward.has_permission(actor, doc.kind, material)
    service.revoke(actor, doc.kind, global_scope, doc.reference, key())
    for scope in (product, order, material, other_product):
        assert not carry_forward.has_permission(actor, doc.kind, scope)
        with pytest.raises(PrivacyAccessDenied):
            service.confirm(actor, doc.kind, scope, current.reference, key())
    service.confirm(actor, doc.kind, global_scope, current.reference, key())
    assert service.has_permission(actor, doc.kind, global_scope)
    assert not carry_forward.has_permission(actor, doc.kind, material)
    service.confirm(actor, doc.kind, material, current.reference, key())
    assert service.has_permission(actor, doc.kind, material)
    assert not service.has_permission(actor, doc.kind, order)


def test_local_decline_and_revoke_are_scoped_to_their_subtrees(repository, service):
    actor = Actor.from_max(100)
    doc = active(repository, Permission.PHOTO)
    product = Scope(ScopeKind.PRODUCT, Product.POSTCARDS)
    order = Scope(ScopeKind.ORDER, Product.POSTCARDS, key())
    left = Scope(ScopeKind.MATERIAL, Product.POSTCARDS, order.order_id, key())
    right = replace(left, material_id=key())
    sibling = Scope(ScopeKind.ORDER, Product.POSTCARDS, key())
    for scope in (Scope(), product, order, left, right, sibling):
        service.confirm(actor, doc.kind, scope, doc.reference, key())
    service.revoke(actor, doc.kind, left, doc.reference, key())
    assert not service.has_permission(actor, doc.kind, left)
    assert service.has_permission(actor, doc.kind, right)
    assert service.has_permission(actor, doc.kind, Scope())
    service.decline(actor, doc.kind, order, doc.reference, key())
    assert not service.has_permission(actor, doc.kind, right)
    assert service.has_permission(actor, doc.kind, sibling)
    assert service.has_permission(actor, doc.kind, product)
    service.confirm(actor, doc.kind, order, doc.reference, key())
    assert not service.has_permission(actor, doc.kind, right)
    service.confirm(actor, doc.kind, right, doc.reference, key())
    assert service.has_permission(actor, doc.kind, right)


def test_terms_never_inherit_old_versions_or_treat_decline_as_revocation(repository, service):
    actor = Actor.from_max(100)
    doc = active(repository, Permission.TERMS)
    service.confirm(actor, doc.kind, Scope(), doc.reference, key())
    new = active(repository, doc.kind, '2')
    assert service.needs_reconfirmation(actor, doc.kind, Scope())
    with pytest.raises(InvalidPrivacyInput):
        PrivacyService(repository, allow_previous=(Permission.TERMS,))
    with pytest.raises(InvalidPrivacyInput):
        service.issue_challenge(actor, doc.kind, Scope(), new.reference, Action.REVOKE)
    decline = service.decline(actor, doc.kind, Scope(), new.reference, key())
    assert decline.event.action is Action.DECLINE
    assert not service.has_permission(actor, doc.kind, Scope())
    assert service.history(actor)[-1].action is Action.ACCEPT


def test_scope_mapping_accepts_known_rows_and_separates_authorities():
    from uuid import UUID

    from privacy.scope_mapping import MaterialSource, OrderSource, ScopeMapper

    mapper = ScopeMapper(b'TEST' * 8)
    actor = Actor.from_max(100).subject
    web = Actor.from_web(key()).subject
    hex_id = 'a' * 32
    ids = (
        (Product.POSTCARDS, OrderSource.PAYMENT, 'max-100-' + hex_id),
        (Product.PHOTOSESSION, OrderSource.PHOTO, 'photo_100_1720000000000000000'),
        (Product.PHOTOSESSION, OrderSource.PHOTO, 'promo_photo_100_1720000000_AaBb_-12'),
        (Product.SONG, OrderSource.AUDIO, 'audio-100-' + hex_id),
        (Product.MUSICAL_CARD, OrderSource.MUSICAL, 'music_100_' + hex_id),
        (Product.MUSICAL_CARD, OrderSource.MUSICAL, 'promo_music_card_100_1720000000_AaBb_-12'),
        (Product.CARTOON, OrderSource.CARTOON, 'cartoon_100_mother_bday_' + hex_id),
        (Product.CARTOON, OrderSource.CARTOON, 'cartoon_100_mother_bday_1720000000000000000'),
        (Product.CARTOON, OrderSource.CARTOON, 'promo_cartoon_100_1720000000_AaBb_-12'),
        (Product.ANIMATION, OrderSource.ANIMATION, 'animate_100_AbCdEf12345_-678'),
        (Product.ANIMATION, OrderSource.ANIMATION, 'animate_bonus_100_' + hex_id),
        (Product.DED_MOROZ, OrderSource.DED_MOROZ, hex_id),
        (Product.DED_MOROZ, OrderSource.DED_MOROZ_PAYMENT, 'dm_' + hex_id),
        (Product.MULTSTUDIO, OrderSource.STUDIO_JOB, hex_id),
    )
    scopes = [mapper.order(actor, *parameters) for parameters in ids]
    assert len(set(scopes)) == len(ids)
    for parameters, scope in zip(ids, scopes, strict=True):
        assert UUID(scope.order_id).version == 8
        assert mapper.order(actor, *parameters) == scope
        assert mapper.order(web, *parameters) != scope
    studio = scopes[-1]
    first = mapper.material(actor, studio, MaterialSource.PRIVATE_MEDIA, hex_id)
    assert first.order_id == studio.order_id
    assert mapper.material(actor, studio, MaterialSource.STUDIO_ASSET, hex_id) != first
    assert mapper.material(actor, scopes[1], MaterialSource.PRIVATE_MEDIA, hex_id) != first
    for bad in ('https://example.invalid/file', 'photo.png', 'scope:callback', 'some personal text'):
        with pytest.raises(InvalidPrivacyInput):
            mapper.order(actor, Product.PHOTOSESSION, OrderSource.PHOTO, bad)
        with pytest.raises(InvalidPrivacyInput):
            mapper.material(actor, studio, MaterialSource.PRIVATE_MEDIA, bad)
    with pytest.raises(InvalidPrivacyInput):
        mapper.order(actor, Product.CARTOON, OrderSource.PHOTO, ids[1][2])


def test_global_portfolio_preference_blocks_but_cannot_authorize_publication(repository, service):
    actor = Actor.from_max(100)
    doc = active(repository, Permission.PORTFOLIO)
    material = Scope(ScopeKind.MATERIAL, Product.CARTOON, key(), key())
    service.confirm(actor, doc.kind, material, doc.reference, key())
    service.revoke(actor, doc.kind, Scope(), doc.reference, key())
    assert not service.allows_portfolio_publication(actor, material)
    service.confirm(actor, doc.kind, Scope(), doc.reference, key())
    assert not service.allows_portfolio_publication(actor, Scope())
    assert not service.allows_portfolio_publication(actor, material)
    service.confirm(actor, doc.kind, material, doc.reference, key())
    assert service.allows_portfolio_publication(actor, material)
