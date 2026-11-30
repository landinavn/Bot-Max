from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from maxapi import Dispatcher
from maxapi.context import MemoryContext
from maxapi.context.isolation import SimpleEventIsolation

from handlers import create_router
from privacy import PrivacyService
from privacy.models import Actor, Permission, Product, Scope, ScopeKind
from privacy.postcard_pilot import PostcardPilot
from privacy.postcard_drafts import PostcardDraftRepository
from privacy.postcard_settlement import Entitlement, SettlementState, SyntheticSettlement
from privacy.product_gate import ApprovedPolicy, ProductGate
from privacy.repository import PostcardPilotRepository
from privacy.requirements import Stage
from test_privacy_gates import apply, publish_document
from test_privacy_max import ACTOR, PILOT, max_event, payloads, sdk_bot, texts


_ALL = frozenset({Permission.PERSONAL_DATA, Permission.PHOTO})
_STAGES = (Stage.BEFORE_COLLECTION, Stage.BEFORE_INGEST, Stage.BEFORE_PROVIDER,
           Stage.BEFORE_PAID_OPERATION, Stage.BEFORE_NEW_RETRY)


@pytest.fixture
def route(tmp_path, credit_db):
    repo = PostcardPilotRepository.initialize(tmp_path / 'privacy.sqlite3')
    docs = {permission: publish_document(repo, permission) for permission in
            (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.MARKETING, Permission.TERMS)}
    drafts = PostcardDraftRepository.initialize(tmp_path / 'drafts.sqlite3')
    SyntheticSettlement(drafts).issue_fixture(ACTOR, Entitlement.TRIAL)
    policy = ApprovedPolicy(Product.POSTCARDS, (
        *((stage, _ALL | {Permission.TERMS} if stage is Stage.BEFORE_PAID_OPERATION else _ALL)
          for stage in _STAGES),
        (Stage.BEFORE_TEXT_PROVIDER, frozenset({Permission.PERSONAL_DATA})),
    ), synthetic=True)
    route = SimpleNamespace(
        repo=repo, drafts=drafts, docs=docs, bot=sdk_bot(), policy=policy,
        provider=AsyncMock(return_value='TEST-result'), ingest=AsyncMock(return_value=b'TEST-fixture'),
        correct=AsyncMock(side_effect=lambda value: value), deliver=AsyncMock(),
    )
    restart(route)
    return route


def restart(route):
    route.repo = PostcardPilotRepository(route.repo.path)
    route.drafts = PostcardDraftRepository(route.drafts.path)
    route.finance = SyntheticSettlement(route.drafts)
    route.pilot = PostcardPilot(route.repo, ACTOR, key=b'TEST-secret' * 4, drafts=route.drafts,
                                policy_for=lambda _: route.policy, ingest=route.ingest, correct_text=route.correct,
                                provider=route.provider, finance=route.finance, deliver=route.deliver)
    route.dispatcher = Dispatcher(storage=MemoryContext, event_isolation=SimpleEventIsolation())
    route.dispatcher.include_routers(create_router(postcard_privacy_pilot=route.pilot))


def current(route):
    from privacy.max_adapter import verified_peer
    peer = verified_peer(max_event(route.bot, 'mode_ny'))
    return route.drafts.find(peer)


async def click(route, key, **kwargs):
    await route.dispatcher.handle(max_event(route.bot, key, **kwargs))


async def message(route, text='', *, attachment=False):
    await route.dispatcher.handle(max_event(route.bot, text=text, attachment=attachment))


async def choose(route, *, consent=True):
    await click(route, 'mode_ny')
    await click(route, payloads(route.bot)['Моя'])
    if consent:
        for _ in range(3):
            await click(route, payloads(route.bot)['Подтверждаю'])


async def test_new_postcard_gates_collection_and_premature_upload_without_debit(route):
    await choose(route, consent=False)
    await message(route, attachment=True)
    route.ingest.assert_not_called()
    assert 'не скачивалось' in texts(route.bot)[-1]
    await click(route, payloads_from_history(route.bot, 'Отказаться'))
    assert 'Согласие отклонено' in texts(route.bot)[-1]
    assert route.finance.status(current(route)) is None
    route.provider.assert_not_called()


def payloads_from_history(bot, label):
    for call in reversed(bot.send_message.await_args_list):
        for keyboard in call.kwargs['attachments']:
            for row in keyboard.payload.buttons:
                for button in row:
                    if button.text == label:
                        return button.payload
    raise AssertionError('Missing expected button')


async def test_full_fixture_workflow_settles_after_response_and_replays_delivery(route):
    await choose(route)
    assert 'Отправьте одну фотографию' in texts(route.bot)[-1]
    await message(route, attachment=True)
    assert 'Напишите' in texts(route.bot)[-1]
    await message(route, 'TEST wish')
    route.provider.assert_awaited_once_with(b'TEST-fixture', 'TEST wish')
    assert route.finance.status(current(route)) is SettlementState.CHARGED
    route.deliver.assert_awaited_once_with(ACTOR, 'TEST-result')
    draft = current(route)
    service = PrivacyService(route.repo)
    apply(service, ACTOR, route.docs[Permission.PHOTO], scope=draft.scope, method='revoke')
    await click(route, 'pc:deliver')
    assert route.deliver.await_count == 2
    assert route.provider.await_count == 1


async def test_challenge_and_bound_attachment_cannot_be_replaced(route):
    await choose(route, consent=False)
    token = payloads(route.bot)['Подтверждаю']
    await click(route, token, user_id=PILOT+1)
    await click(route, token + ':TEST-draft')
    assert not PrivacyService(route.repo).history(ACTOR)
    await click(route, token)
    for _ in range(2):
        await click(route, payloads(route.bot)['Подтверждаю'])
    await message(route, attachment=True)
    await message(route, text='TEST other input', attachment=True)
    route.ingest.assert_awaited_once()
    route.provider.assert_not_called()
    draft = current(route)
    gate = ProductGate(route.repo, route.policy)
    request = route.pilot._context(draft, Stage.BEFORE_PROVIDER)
    assert gate.allows(request)
    assert not gate.allows(replace(request, operation_id='00000000-0000-4000-8000-000000000005'))
    assert not gate.allows(replace(request, owner_verified=False))
    assert not gate.allows(replace(request, actor=Actor.from_max(PILOT+1)))
    assert not gate.allows(replace(request, product=Product.ANIMATION))
    assert not gate.allows(replace(request, scope=Scope(ScopeKind.MATERIAL, Product.POSTCARDS,
                                                       draft.scope.order_id, '00000000-0000-4000-8000-000000000005')))


@pytest.mark.parametrize('stage', ['before', 'during', 'unknown'])
async def test_revocation_and_unknown_outcomes_hold_without_retry_or_credit_loss(route, stage):
    await choose(route)
    await message(route, attachment=True)
    service = PrivacyService(route.repo)
    doc = route.docs[Permission.PHOTO]
    current_scope = current(route).scope
    if stage == 'before':
        apply(service, ACTOR, doc, current_scope, method='revoke')
    elif stage == 'unknown':
        route.provider.side_effect = TimeoutError('TEST unknown')
    else:
        async def provider(*args):
            apply(service, ACTOR, doc, current_scope, method='revoke')
            return 'TEST accepted'
        route.provider.side_effect = provider

    await message(route, 'TEST wish')
    await message(route, 'TEST retry')
    assert route.finance.status(current(route)) == (None if stage == 'before' else SettlementState.REVIEW)
    route.deliver.assert_not_called()
    assert route.provider.await_count == (0 if stage == 'before' else 1)
    with route.repo._transaction() as db:
        states = [row[0] for row in db.execute('SELECT state FROM dispatch_events ORDER BY id')]
    assert (not states if stage == 'before' else
            states[-1] == ('uncertain' if stage == 'unknown' else 'submitted'))


async def test_product_gates_do_not_use_marketing_and_are_off_by_default(route, monkeypatch):
    apply(PrivacyService(route.repo), ACTOR, route.docs[Permission.MARKETING])
    await choose(route, consent=False)
    await message(route, attachment=True)
    route.ingest.assert_not_called()

    dispatcher = Dispatcher(storage=MemoryContext, event_isolation=SimpleEventIsolation())
    dispatcher.include_routers(create_router())
    await dispatcher.handle(max_event(route.bot, 'mode_ny'))
    assert 'Отправьте одно фото' in texts(route.bot)[-1]
    monkeypatch.setenv('PRIVACY_POSTCARD_PILOT', 'true')
    await dispatcher.handle(max_event(route.bot, 'mode_ny'))
    assert 'временно недоступна' in texts(route.bot)[-1]
    await dispatcher.handle(max_event(route.bot, 'create_poster'))
    assert 'фото для плаката' in texts(route.bot)[-1]


async def test_restart_resumes_same_draft_and_does_not_accept_other_peer(route):
    await choose(route)
    await message(route, attachment=True)
    draft = current(route)
    history = PrivacyService(route.repo).history(ACTOR)
    restart(route)
    await click(route, 'pc:resume:' + draft.scope.order_id, user_id=PILOT + 1)
    route.deliver.assert_not_called()
    await click(route, 'mode_ny')
    assert 'Напишите' in texts(route.bot)[-1]
    assert current(route) == draft
    assert PrivacyService(route.repo).history(ACTOR) == history
    await message(route, 'TEST restored wish')
    route.correct.assert_awaited_once_with('TEST restored wish')
    route.provider.assert_awaited_once_with(b'TEST-fixture', 'TEST restored wish')


@pytest.mark.parametrize('part', ['text', 'photo'])
async def test_unknown_after_restart_and_expiry_retains_operation_and_allows_independent_order(route, part):
    await choose(route)
    await message(route, attachment=True)
    failing = route.correct if part == 'text' else route.provider
    failing.side_effect = TimeoutError()
    await message(route, 'TEST wish')
    old = current(route)
    with route.drafts._transaction(write=True) as db:
        db.execute('UPDATE drafts SET expires=0 WHERE id=?', (old.scope.order_id,))
    restart(route)
    await click(route, 'mode_ny')
    await click(route, 'pc:continue:' + old.scope.order_id)
    assert 'требует сверки' in texts(route.bot)[-1]
    assert failing.await_count == 1
    assert route.finance.status(old) is SettlementState.REVIEW
    await click(route, 'pc:new:' + old.scope.order_id)
    new = current(route)
    assert new.scope != old.scope and new.image_operation != old.image_operation
    assert route.drafts.find(old.peer, old.scope.order_id).image_operation == old.image_operation
    await click(route, 'pc:new:' + old.scope.order_id)
    assert current(route) == new


async def test_correction_has_its_own_authorization(route):
    route.policy = replace(route.policy, rules=tuple(
        (stage, rules) for stage, rules in route.policy.rules if stage is not Stage.BEFORE_TEXT_PROVIDER
    ))
    await choose(route)
    await message(route, attachment=True)
    await message(route, 'TEST wish')
    route.correct.assert_not_called()
    route.provider.assert_not_called()
    assert route.finance.status(current(route)) is None


async def test_revocation_between_text_and_image_stops_new_dispatch_and_releases_fixture(route):
    await choose(route)
    await message(route, attachment=True)
    draft = current(route)

    async def revoke_after_text(text):
        apply(PrivacyService(route.repo), ACTOR, route.docs[Permission.PHOTO], draft.scope, method='revoke')
        return text

    route.correct.side_effect = revoke_after_text
    await message(route, 'TEST wish')
    route.provider.assert_not_called()
    assert route.finance.status(current(route)) is SettlementState.RELEASED


class SimulatedCrash(BaseException):
    pass


@pytest.mark.parametrize('point', ['before_save', 'after_save', 'after_charge'])
async def test_crash_boundaries_recover_without_second_provider_or_charge(route, monkeypatch, point):
    await choose(route)
    await message(route, attachment=True)
    if point in ('before_save', 'after_save'):
        save = route.drafts.save_outcome

        def interrupted(draft, slot, value):
            if slot != 'result' or point == 'after_save':
                save(draft, slot, value)
            if slot == 'result':
                raise SimulatedCrash

        monkeypatch.setattr(route.drafts, 'save_outcome', interrupted)
    else:
        settle = route.finance.settle

        def interrupted(draft, proof):
            assert route.drafts.artifact(draft, 'result') is not None
            assert settle(draft, proof)
            raise SimulatedCrash

        monkeypatch.setattr(route.finance, 'settle', interrupted)
    with pytest.raises(SimulatedCrash):
        await message(route, 'TEST wish')
    draft = current(route)
    route.deliver.assert_not_called()
    restart(route)
    await click(route, 'mode_ny')
    await click(route, 'pc:result:' + draft.scope.order_id)
    await click(route, 'pc:result:' + draft.scope.order_id)
    route.provider.assert_awaited_once()
    route.correct.assert_awaited_once()
    if point == 'before_save':
        route.deliver.assert_not_called()
        assert route.finance.status(draft) is SettlementState.RESERVED
    else:
        assert route.deliver.await_count == 2
        assert route.finance.status(draft) is SettlementState.CHARGED
        with route.drafts._transaction() as db:
            assert db.execute("SELECT count(*) FROM fixture_settlements WHERE state='charged'").fetchone() == (1,)


async def test_lost_delivery_is_independently_recoverable(route):
    await choose(route)
    await message(route, attachment=True)
    route.deliver.side_effect = RuntimeError('TEST delivery unavailable')
    await message(route, 'TEST wish')
    assert route.finance.status(current(route)) is SettlementState.CHARGED
    restart(route)
    route.deliver.side_effect = None
    await click(route, 'pc:result:' + current(route).scope.order_id)
    assert route.deliver.await_count == 2
    route.provider.assert_awaited_once()


async def test_storage_error_after_provider_response_holds_entitlement(route, monkeypatch):
    await choose(route)
    await message(route, attachment=True)
    save = route.drafts.save_outcome

    def broken(draft, slot, value):
        if slot == 'result':
            raise OSError('TEST storage failure')
        save(draft, slot, value)

    monkeypatch.setattr(route.drafts, 'save_outcome', broken)
    await message(route, 'TEST wish')
    restart(route)
    draft = current(route)
    await click(route, 'pc:continue:' + draft.scope.order_id)
    assert route.finance.status(draft) is SettlementState.REVIEW
    route.deliver.assert_not_called()
    route.provider.assert_awaited_once()


async def test_integrity_error_in_saved_artifact_blocks_delivery(route):
    await choose(route)
    await message(route, attachment=True)
    await message(route, 'TEST wish')
    with route.drafts._transaction(write=True) as db:
        db.execute("UPDATE artifacts SET payload=x'7458' WHERE slot='result'")
    restart(route)
    await click(route, 'pc:result:' + current(route).scope.order_id)
    route.provider.assert_awaited_once()
    route.deliver.assert_awaited_once()


@pytest.mark.parametrize('entitlement', list(Entitlement))
def test_reservation_is_exclusive_across_connections(tmp_path, entitlement):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from privacy.max_adapter import Peer

    path = tmp_path / 'draft.sqlite3'
    store = PostcardDraftRepository.initialize(path)
    peer = Peer(ACTOR, 1234)
    first = store.create(peer)
    second = store.create(peer, previous=first.scope.order_id)
    SyntheticSettlement(store).issue_fixture(ACTOR, entitlement)
    ready = Barrier(2)

    def reserve(draft):
        finance = SyntheticSettlement(PostcardDraftRepository(path))
        ready.wait(timeout=5)
        return finance.reserve(draft)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reserve, (first, second))) == [False, True]


async def test_cancelled_coroutine_after_local_marker_never_reposts(route, monkeypatch):
    import asyncio
    from threading import Event

    await choose(route)
    await message(route, attachment=True)
    marked, release = Event(), Event()
    begin = route.pilot.workflow.journal.begin

    def delayed_marker(claim, permits):
        result = begin(claim, permits)
        marked.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(route.pilot.workflow.journal, 'begin', delayed_marker)
    task = asyncio.create_task(message(route, 'TEST cancel before transport'))
    try:
        assert await asyncio.to_thread(marked.wait, 2)
        # The marker's worker is still blocked and the asyncio loop remains responsive.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    draft = current(route)
    restart(route)
    await click(route, 'pc:continue:' + draft.scope.order_id)
    assert route.finance.status(draft) is SettlementState.RESERVED
    assert 'требует сверки' in texts(route.bot)[-1]
    route.correct.assert_not_called()
    route.provider.assert_not_called()
