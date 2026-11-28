from contextlib import asynccontextmanager
import csv
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from privacy import DocumentRegistry, PrivacyService
from privacy import analytics_gate, marketing_gate
from privacy.analytics_gate import OfflineConversion
from privacy.gate_settings import GateMode, GatePolicy
from privacy.marketing_gate import MessageKind
from privacy.models import Actor, Permission, Purpose, Scope
from privacy.pilot_repository import PilotRepository
from privacy.repository import PrivacyRepository, WorkingPrivacyRepository
from privacy.working_owner import WorkingRegistryOwner, owner_for


USER = 45701
MAX = Actor.from_max(USER)
OFFLINE = Scope(purpose=Purpose.OFFLINE_CONVERSIONS)
BROWSER = Scope(purpose=Purpose.BROWSER_ANALYTICS)


def on_owner(repository, function, *args):
    owner = owner_for(repository.path)
    if owner is not None:
        return owner.executor.submit(function, *args).result(timeout=10)
    return function(*args)


def publish_document(repository, permission, version='1'):
    return on_owner(repository, _publish_document, repository, permission, version)


def _publish_document(repository, permission, version):
    documents = DocumentRegistry(repository)
    draft = documents.register_draft(permission, version, 'ru', 'TEST — synthetic approval fixture')
    documents.approve(draft.reference.document_id)
    return documents.activate(draft.reference.document_id)


def apply(service, actor, doc, scope=Scope(), *, method='confirm'):
    return on_owner(service._repository, getattr(service, method), actor, doc.kind, scope, doc.reference, str(uuid4()))


@pytest.fixture
def working(tmp_path, monkeypatch):
    root = tmp_path / 'working'
    root.mkdir(mode=0o700)
    path = root / 'privacy.sqlite3'
    for key, value in {
        'PRIVACY_ENABLED': 'true',
        'PRIVACY_ENFORCEMENT': 'false',
        'PRIVACY_PILOT_USER_ID': str(USER),
        'PRIVACY_WORKING_REGISTRY': str(path),
        'PRIVACY_GATE_MODE': 'pilot',
        'PRIVACY_GATE_CHANNELS': 'marketing,analytics',
        'PRIVACY_MARKETING_ENFORCEMENT': 'true',
        'PRIVACY_ANALYTICS_ENFORCEMENT': 'true',
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv('PRIVACY_REGISTRY', raising=False)
    from privacy.activation_fence import arm
    fence_root = tmp_path / 'activation'
    fence_root.mkdir(mode=0o700)
    monkeypatch.setattr('privacy.activation_fence.FENCE_ROOT', fence_root)
    registry = WorkingPrivacyRepository.initialize(path)
    arm('marketing', registry)
    arm('analytics', registry)
    return registry


@pytest.fixture
def owned_working(working):
    from privacy.activation_fence import FENCE_ROOT

    (FENCE_ROOT / 'registry-owner').mkdir(mode=0o700)
    with WorkingRegistryOwner(working.path):
        yield working


async def test_marketing_checks_current_version_refusal_revocation_and_user(owned_working):
    working = owned_working
    service = PrivacyService(working)
    doc = publish_document(working, Permission.MARKETING)
    check = marketing_gate.allows_max_message
    assert not await check(USER, MessageKind.MARKETING)
    apply(service, MAX, doc, method='decline')
    assert not await check(USER, MessageKind.MARKETING)
    apply(service, MAX, doc)
    assert await check(USER, MessageKind.MARKETING)
    assert not await check(USER + 1, MessageKind.MARKETING)
    assert not await check(USER, MessageKind.UNKNOWN)
    assert not await check(USER, 'marketing')
    new = publish_document(working, Permission.MARKETING, version='2')
    assert not await check(USER, MessageKind.MARKETING)
    apply(service, MAX, new)
    assert await check(USER, MessageKind.MARKETING)
    apply(service, MAX, new, method='revoke')
    assert not await check(USER, MessageKind.MARKETING)
    working.path.unlink()
    assert not await check(USER, MessageKind.MARKETING)
    assert await check(USER, MessageKind.TRANSACTIONAL)
    assert await check(USER, MessageKind.SERVICE)


async def test_mode_hold_fails_closed_and_incompatible_config_cannot_allow(owned_working, monkeypatch):
    working = owned_working
    doc = publish_document(working, Permission.MARKETING)
    apply(PrivacyService(working), MAX, doc)
    for key, invalid in (
        ('PRIVACY_PILOT_USER_ID', ''), ('PRIVACY_WORKING_REGISTRY', 'relative'),
        ('PRIVACY_ENABLED', 'false'), ('PRIVACY_ENFORCEMENT', 'true'),
        ('PRIVACY_GATE_MODE', 'global'), ('PRIVACY_GATE_MODE', 'off'),
        ('PRIVACY_MARKETING_ENFORCEMENT', 'perhaps'),
        ('PRIVACY_REGISTRY', str(working.path)),
    ):
        with monkeypatch.context() as patch:
            patch.setenv(key, invalid)
            assert not await marketing_gate.allows_max_message(USER, MessageKind.MARKETING)
    monkeypatch.setenv('PRIVACY_MARKETING_ENFORCEMENT', 'false')
    assert not await marketing_gate.allows_max_message(USER, MessageKind.MARKETING)
    assert GatePolicy.from_env('ANALYTICS').mode is GateMode.PILOT
    monkeypatch.setenv('PRIVACY_ANALYTICS_ENFORCEMENT', 'false')
    monkeypatch.setenv('PRIVACY_GATE_MODE', 'hold')
    assert not await marketing_gate.allows_max_message(USER, MessageKind.MARKETING)
    assert GatePolicy.from_env('ANALYTICS').mode is GateMode.HOLD


async def test_copy_of_synthetic_pilot_is_not_a_working_authority(tmp_path, owned_working, monkeypatch):
    working = owned_working
    from test_privacy_max import snapshot

    private = tmp_path / 'test-registry'
    private.mkdir(mode=0o700)
    path = private / 'privacy.sqlite3'
    PrivacyRepository.initialize(path)
    pilot = PilotRepository.prepare_empty(path)
    doc = publish_document(pilot, Permission.MARKETING)
    apply(PrivacyService(pilot), MAX, doc)
    assert PrivacyService(pilot).allows_marketing_messages(MAX)
    assert not marketing_gate.permitted(pilot, MAX, MessageKind.MARKETING)
    copy = tmp_path / 'working' / 'copy.sqlite3'
    snapshot(path, copy)
    copy.with_name(copy.name + '.required').write_bytes(path.with_name(path.name + '.required').read_bytes())
    copy.with_name(copy.name + '.required').chmod(0o600)
    monkeypatch.setenv('PRIVACY_WORKING_REGISTRY', str(copy))
    assert not await marketing_gate.allows_max_message(USER, MessageKind.MARKETING)


def test_namespaces_and_analytics_purposes_are_independent(working):
    web = Actor.from_web(str(uuid4()))
    service = PrivacyService(working)
    analytics = publish_document(working, Permission.ANALYTICS)
    marketing = publish_document(working, Permission.MARKETING)
    apply(service, MAX, marketing)
    assert not analytics_gate.permitted(working, MAX, Purpose.OFFLINE_CONVERSIONS)
    assert not marketing_gate.permitted(working, web, MessageKind.MARKETING)
    apply(service, web, analytics, BROWSER)
    assert analytics_gate.permitted(working, web, Purpose.BROWSER_ANALYTICS)
    assert not analytics_gate.permitted(working, web, Purpose.OFFLINE_CONVERSIONS)
    assert not analytics_gate.permitted(working, MAX, Purpose.BROWSER_ANALYTICS)
    assert not analytics_gate.permitted(working, MAX, Purpose.OFFLINE_CONVERSIONS)
    apply(service, MAX, analytics, OFFLINE)
    apply(service, MAX, marketing, method='revoke')
    assert analytics_gate.permitted(working, MAX, Purpose.OFFLINE_CONVERSIONS)
    assert not marketing_gate.permitted(working, MAX, MessageKind.MARKETING)
    assert analytics_gate.permitted(working, web, Purpose.BROWSER_ANALYTICS)


async def test_existing_video_referral_rechecks_after_segmentation_and_retry(owned_working):
    working = owned_working
    from video_delivery import send_video_share

    bot = SimpleNamespace(send_message=AsyncMock(return_value=object()))
    doc = publish_document(working, Permission.MARKETING)
    service = PrivacyService(working)
    apply(service, MAX, doc)
    recipients = [USER, USER + 1]
    assert await send_video_share(bot, recipients[0])
    apply(service, MAX, doc, method='revoke')
    assert not await send_video_share(bot, recipients[0])
    assert not await send_video_share(bot, recipients[1])
    bot.send_message.assert_awaited_once()


async def test_repeat_offer_preserves_existing_storage_and_never_marks_denied_sent(working, monkeypatch):
    import promo_service

    claim = AsyncMock(return_value=True)
    release = AsyncMock()
    mark = AsyncMock()
    monkeypatch.setattr(promo_service, 'claim_repeat_offer', claim)
    monkeypatch.setattr(promo_service, 'release_repeat_offer', release)
    monkeypatch.setattr(promo_service, 'mark_repeat_offer_sent', mark)
    fake = SimpleNamespace(send_message=AsyncMock(return_value=object()))
    offer = {'user_id': USER, 'category': 'photo', 'delivery_key': 'TEST-promo'}
    before = dict(offer)
    assert not await promo_service.deliver_repeat_offer(fake, offer)
    assert offer == before
    release.assert_awaited_once_with(before['delivery_key'])
    mark.assert_not_awaited()
    fake.send_message.assert_not_awaited()


async def test_transactional_status_and_recovery_do_not_consult_marketing(working, monkeypatch):
    # These are explicitly server-owned classes. MODE/HOLD and an absent registry
    # must not impede the support and refund transport.
    monkeypatch.setenv('PRIVACY_GATE_MODE', 'hold')
    working.path.unlink()
    assert await marketing_gate.allows_max_message(USER, MessageKind.TRANSACTIONAL)
    assert await marketing_gate.allows_max_message(USER, MessageKind.SERVICE)
    assert not await marketing_gate.allows_max_message(USER, MessageKind.UNKNOWN)


def test_typed_export_rejects_extra_fields_and_noncanonical_inputs():
    fixture = dict(user_id=USER, stored_user_id=USER, goal='bot_generation', date_time=1799999999)
    event = OfflineConversion.build(**fixture, yclid='123456')
    assert event.csv_rows() == (['Target', 'DateTime', 'UserId', 'Yclid'],
                               ['bot_generation', 1799999999, str(USER), '123456'])
    for payload in ('TEST-child-name', 'user@example.invalid', 'http://example.invalid/TEST', '1' * 33):
        assert OfflineConversion.build(**fixture, yclid=payload).csv_rows()[0] == ['Target', 'DateTime', 'UserId']
    for key, invalid in (('goal', 'TEST-private-prompt'), ('stored_user_id', USER + 1), ('date_time', '1')):
        assert OfflineConversion.build(**{**fixture, key: invalid}, yclid='123') is None
    with pytest.raises(TypeError):
        OfflineConversion.build(**fixture, yclid=None, photo='TEST-image')


class MetrikaTransport:
    def __init__(self):
        self.requests = []

    @asynccontextmanager
    async def open(self, **_):
        yield self

    @asynccontextmanager
    async def post(self, url, **options):
        self.requests.append((url, options))
        yield SimpleNamespace(status=200)


async def test_offline_send_rechecks_revocation_and_csv_ignores_other_db_fields(owned_working, monkeypatch):
    working = owned_working
    import metrika_service

    auth = publish_document(working, Permission.ANALYTICS)
    service = PrivacyService(working)
    apply(service, MAX, auth, OFFLINE)
    config = SimpleNamespace(yandex_metrika_counter_id='17', yandex_metrika_oauth_token='TEST-oauth')
    monkeypatch.setattr(metrika_service.Config, 'from_env', lambda: config)
    fake = MetrikaTransport()
    monkeypatch.setattr(metrika_service.aiohttp, 'ClientSession', fake.open)
    row = {'user_id': USER, 'yclid': '01234', 'prompt': 'TEST prompt', 'child': 'TEST private'}
    monkeypatch.setattr(metrika_service, 'get_user', AsyncMock(return_value=row))
    await metrika_service.send_offline_conversion(USER)
    _, params = fake.requests[0]
    encoded = params['data']._fields[0][2]
    csv_rows = list(csv.reader(io.StringIO(encoded.decode())))
    assert csv_rows[0] == ['Target', 'DateTime', 'UserId', 'Yclid']
    assert csv_rows[1][2:] == [str(USER), '01234']
    assert b'TEST' not in encoded

    async def get_then_revoke(_):
        apply(service, MAX, auth, OFFLINE, method='revoke')
        return row

    monkeypatch.setattr(metrika_service, 'get_user', get_then_revoke)
    await metrika_service.send_offline_conversion(USER)
    assert len(fake.requests) == 1


async def test_flags_off_keep_legacy_and_skip_repository_access(monkeypatch):
    import metrika_service

    for name in ('PRIVACY_GATE_MODE', 'PRIVACY_GATE_CHANNELS', 'PRIVACY_MARKETING_ENFORCEMENT',
                 'PRIVACY_ANALYTICS_ENFORCEMENT'):
        monkeypatch.delenv(name, raising=False)
    repo = Mock(side_effect=AssertionError('Disabled gate opened SQLite.'))
    monkeypatch.setattr('privacy.marketing_gate.owner_for', repo)
    monkeypatch.setattr('privacy.analytics_gate.owner_for', repo)
    fake = MetrikaTransport()
    monkeypatch.setattr(metrika_service.aiohttp, 'ClientSession', fake.open)
    monkeypatch.setattr(metrika_service.Config, 'from_env', lambda: SimpleNamespace(
        yandex_metrika_counter_id=None, yandex_metrika_oauth_token=None,
    ))
    assert await marketing_gate.allows_max_message(USER, MessageKind.UNKNOWN)
    assert await marketing_gate.allows_max_message(USER, MessageKind.MARKETING)
    await metrika_service.send_offline_conversion(USER)
    assert fake.requests == []
    repo.assert_not_called()


async def test_analytics_only_selection_leaves_marketing_in_legacy_mode(working, monkeypatch):
    import privacy.activation_fence as activation
    # An installation that never armed marketing retains legacy semantics.
    other_root = activation.FENCE_ROOT.with_name('analytics-only')
    other_root.mkdir(mode=0o700)
    monkeypatch.setattr(activation, 'FENCE_ROOT', other_root)
    activation.arm('analytics', working)
    monkeypatch.setenv('PRIVACY_GATE_CHANNELS', 'analytics')
    monkeypatch.setenv('PRIVACY_MARKETING_ENFORCEMENT', 'false')
    assert GatePolicy.from_env('MARKETING').mode is GateMode.OFF
    assert GatePolicy.from_env('ANALYTICS').mode is GateMode.PILOT
    assert await marketing_gate.allows_max_message(USER + 1, MessageKind.UNKNOWN)
