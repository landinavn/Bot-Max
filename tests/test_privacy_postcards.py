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
from privacy.product_gate import ApprovedPolicy, ProductGate
from privacy.repository import PostcardPilotRepository
from privacy.requirements import Stage
from test_privacy_gates import apply, publish_document
from test_privacy_max import ACTOR, PILOT, max_event, payloads, sdk_bot, texts


_ALL = frozenset({Permission.PERSONAL_DATA, Permission.PHOTO})
_STAGES = (Stage.BEFORE_COLLECTION, Stage.BEFORE_INGEST, Stage.BEFORE_PROVIDER,
           Stage.BEFORE_PAID_OPERATION, Stage.BEFORE_NEW_RETRY)


class FixtureFinance:
    def __init__(self):
        self.balance = 1
        self.trial_used = False
        self.paid_order = {'state': 'paid'}
        self.available = AsyncMock(side_effect=lambda actor: actor == ACTOR and self.balance > 0)
        self.settle = AsyncMock(side_effect=self._debit)

    async def _debit(self, actor, operation):
        assert actor == ACTOR and len(operation) == 64
        assert self.balance == 1
        self.balance -= 1
        self.trial_used = True
        return True


@pytest.fixture
def route(tmp_path, credit_db):
    repo = PostcardPilotRepository.initialize(tmp_path / 'privacy.sqlite3')
    docs = {permission: publish_document(repo, permission) for permission in
            (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.MARKETING, Permission.TERMS)}
    finance = FixtureFinance()
    provider = AsyncMock(return_value='TEST-result')
    ingest = AsyncMock(return_value=b'TEST-fixture')
    deliver = AsyncMock()
    policy = ApprovedPolicy(Product.POSTCARDS, tuple((stage, _ALL | {Permission.TERMS}
                              if stage is Stage.BEFORE_PAID_OPERATION else _ALL) for stage in _STAGES), synthetic=True)
    pilot = PostcardPilot(repo, ACTOR, key=b'TEST-secret' * 4, policy_for=lambda _: policy, ingest=ingest,
                          provider=provider, finance=finance, deliver=deliver)
    dispatcher = Dispatcher(storage=MemoryContext, event_isolation=SimpleEventIsolation())
    dispatcher.include_routers(create_router(postcard_privacy_pilot=pilot))
    return SimpleNamespace(repo=repo, docs=docs, finance=finance, pilot=pilot, dispatcher=dispatcher,
                           bot=sdk_bot(), provider=provider, ingest=ingest, deliver=deliver, policy=policy)


async def click(route, key, **kwargs):
    await route.dispatcher.handle(max_event(route.bot, key, **kwargs))


async def message(route, text='', *, attachment=False):
    await route.dispatcher.handle(max_event(route.bot, text=text, attachment=attachment))


async def choose(route, *, consent=True):
    await click(route, 'mode_ny')
    await click(route, 'pc:kind:own')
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
    assert route.finance.balance == 1 and not route.finance.trial_used
    route.provider.assert_not_called()
    assert route.finance.paid_order == {'state': 'paid'}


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
    assert route.finance.balance == 0 and route.finance.trial_used
    route.deliver.assert_awaited_once_with(ACTOR, 'TEST-result')
    draft = route.pilot._draft
    service = PrivacyService(route.repo)
    apply(service, ACTOR, route.docs[Permission.PHOTO], scope=draft.scope, method='revoke')
    await click(route, 'pc:deliver')
    assert route.deliver.await_count == 2
    assert route.finance.settle.await_count == 1
    assert route.provider.await_count == 1
    assert route.finance.paid_order == {'state': 'paid'}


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
    draft = route.pilot._draft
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
    current_scope = route.pilot._draft.scope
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
    assert route.finance.balance == 1 and route.finance.paid_order == {'state': 'paid'}
    assert not route.finance.trial_used
    route.finance.settle.assert_not_called()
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
