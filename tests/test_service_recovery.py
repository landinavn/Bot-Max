import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from maxapi import Dispatcher
from maxapi.context import MemoryContext
from maxapi.exceptions.max import MaxApiError
from maxapi.types import BotStarted, PhotoAttachmentPayload
import pytest

from config import Config
from emergency_hold import EmergencyHoldMiddleware
import image_service
import postcard_recovery_db as ledger
import private_media as media
import service_recovery as recovery
from test_emergency_hold import emergency, make_callback, make_message
from test_private_media import private_env
from test_sales_stats import deliver_webhook, sales_payments


@pytest.fixture
def recovery_config(private_env, monkeypatch):
    config, s3, _, _ = private_env
    registry = config.private_media_registry
    from media_registry import initialize_fresh_registry
    initialize_fresh_registry(registry)
    config = replace(config, private_media_enabled=False, private_media_products=frozenset({'postcards'}),
                     private_media_profile='yandex-v1', private_media_yandex_controls_verified=True,
                     private_media_bucket='wish-bot-private-media', image_model='test', image_api_key='test')
    monkeypatch.setattr(Config, 'from_env', classmethod(lambda cls:config))
    for key, value in {
        'BOTMAX_EMERGENCY_HOLD':'false', 'BOTMAX_SELECTIVE_RECOVERY':'true', 'BOTMAX_RECOVERY_PRODUCTS':'postcards',
        'BOTMAX_POSTCARDS_MAX_DELIVERY_VERIFIED':'true', 'BOTMAX_POSTCARDS_PROVIDER_APPROVED':'true',
        'PRIVATE_MEDIA_PRODUCTS':'postcards', 'BOTMAX_POSTCARDS_CONSENT_URL':'https://example.test/privacy',
        'BOTMAX_POSTCARDS_CONSENT_VERSION':'v1', 'BOTMAX_POSTCARDS_MAX_MEDIA_HOSTS':'files.max.example',
    }.items():
        monkeypatch.setenv(key, value)
    return config


def max_bot():
    return SimpleNamespace(send_callback=AsyncMock(return_value=object()), send_message=AsyncMock(return_value=object()))


def callback(bot, payload):
    event = make_callback(bot, payload)
    event.message = make_message(bot, '').message
    return event


@pytest.mark.parametrize('kind', ['message', 'started', 'callback'])
async def test_real_maxapi_dispatcher_routes_hold_and_logs_403(emergency, kind, caplog):
    bot = max_bot()
    bot.send_message.side_effect = MaxApiError(403, {'code':'access.denied', 'details':'synthetic-secret'})
    if kind == 'callback':
        event = callback(bot, 'cat_cards')
    elif kind == 'started':
        event = BotStarted.model_construct(bot=bot, timestamp=0, chat_id=42, user=SimpleNamespace(user_id=101,is_bot=False))
    else:
        event = make_message(bot, '/start some-legacy-payment-payload')
    dp = Dispatcher(storage=MemoryContext, use_create_task=False)
    dp.register_outer_middleware(EmergencyHoldMiddleware(None))
    assert event.get_ids()[1] == 101
    try:
        await dp.handle(event)
    finally:
        await dp.shutdown()
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs['user_id'] == 101
    assert '"http_status": 403' in caplog.text and '"stage": "hold_notice"' in caplog.text
    assert 'synthetic-secret' not in caplog.text and 'some-legacy-payment-payload' not in caplog.text


async def test_hold_callback_refusal_is_not_followed_by_a_send(emergency):
    bot = max_bot()
    bot.send_callback.side_effect = MaxApiError(403, {'code':'access.denied'})
    downstream = AsyncMock()
    await EmergencyHoldMiddleware(None)(downstream, callback(bot,'cat_cards'), {})
    bot.send_message.assert_not_called()
    downstream.assert_not_called()


async def test_unverified_route_restores_menu_and_rejects_checkout(recovery_config, credit_db, monkeypatch, sales_payments):
    monkeypatch.setenv('BOTMAX_POSTCARDS_MAX_DELIVERY_VERIFIED', 'false')
    gate = recovery.ServiceRecoveryMiddleware(recovery_config)
    bot = max_bot()
    context = MemoryContext(chat_id=42, user_id=101)
    downstream = AsyncMock()
    await gate(downstream, make_message(bot, '/start dm_paid_sensitive'), {'_memory_context':context})
    assert bot.send_message.await_args.kwargs['attachments']
    await gate(downstream, callback(bot, 'buy_1'), {'_memory_context':context})
    downstream.assert_not_called()
    with pytest.raises(media.MediaUnavailable):
        await sales_payments.create_payment_link(101, 1)
    sales_payments._request_payment_link.assert_not_called()


async def test_credit_sale_and_old_payment_keep_existing_idempotency(recovery_config, credit_db, sales_payments, monkeypatch):
    async def preflight(*args, **kwargs):
        pass
    monkeypatch.setattr('media_policy.ensure_available', preflight)
    await sales_payments.create_payment_link(101, 3)
    issued = sales_payments._request_payment_link.await_args.args[0]['order_id']
    order = await credit_db.get_payment_order(issued)
    assert (await deliver_webhook(sales_payments, order)).status == 200
    assert (await deliver_webhook(sales_payments, order)).status == 200
    assert (await credit_db.get_user(101))['balance'] == 3
    with pytest.raises(media.MediaUnavailable):
        await sales_payments.create_payment_link(101, order_id='photo_old', amount=490, description='test')
    with pytest.raises(media.MediaUnavailable):
        await credit_db.create_photo_order('photo_new', 101)
    sales_payments._request_payment_link.assert_awaited_once()


async def test_claim_blocks_duplicates_and_revoked_consent(recovery_config, credit_db):
    await credit_db.add_credits(101, 2)
    v, url = recovery.consent()
    for operation in ('one','two'):
        await ledger.accept(operation, 101, 'mode_ny', v, url)
    claims = await asyncio.gather(*(ledger.claim(op,101,'mode_ny',v,url) for op in ('one','two')))
    assert sorted(claims) == [False, True]
    await ledger.revoke(101)
    assert not await ledger.claim('two', 101, 'mode_ny', v, url)
    assert (await credit_db.get_user(101))['balance'] == 2
    assert not await ledger.saved(101)


@pytest.mark.parametrize('template', ['mode_ny', 'stage_stars', 'luxury_tree', 'grand_staircase'])
async def test_403_after_generation_preserves_owned_result_and_single_debit(recovery_config, credit_db, monkeypatch, tmp_path, template):
    await credit_db.add_credits(101, 2)
    gate = recovery.ServiceRecoveryMiddleware(recovery_config)
    context = MemoryContext(chat_id=42, user_id=101)
    bot = max_bot()
    downstream = AsyncMock()
    session_data = {'_memory_context':context}

    async def preflight(*args, **kwargs):
        pass
    monkeypatch.setattr('media_policy.ensure_available', preflight)
    async def retain(url):
        recovery.require_reviewed_generation()
        return media.PREFIX+'e'*32
    keep = AsyncMock(side_effect=retain)
    monkeypatch.setattr(media, 'retain_image_url', keep)
    result_ref = media.PREFIX+'f'*32
    generate = AsyncMock(return_value=[result_ref])
    if template in recovery.TEMPLATES:
        from hashlib import sha256
        import install_newyear_references as installer
        from test_newyear_cards import photo_bytes
        style = photo_bytes('blue')
        (tmp_path / f'{template}.png').write_bytes(style)
        monkeypatch.setenv('NEWYEAR_CARD_REFERENCES_DIR', str(tmp_path))
        monkeypatch.setitem(installer.ORIGINALS, template, ('fixture.png', sha256(style).hexdigest()))
        monkeypatch.setattr(image_service, 'generate_newyear_card', generate)
    else:
        monkeypatch.setattr(image_service, 'generate_postcards', generate)
    monkeypatch.setattr(media, 'upload_for_max', AsyncMock(return_value=object()))
    photo = SimpleNamespace(type='image',payload=PhotoAttachmentPayload(url='https://files.max.example/photo', token='test', photo_id=1))
    await gate(downstream, callback(bot,'resume_card:choose:'+template), session_data)
    session = (await context.get_data())[recovery.RESUME_SESSION]
    await gate(downstream, make_message(bot, '', attachments=[photo]), session_data)
    keep.assert_not_called()
    await gate(downstream, callback(bot,'resume_card:consent:'+session['operation']), session_data)
    foreign = SimpleNamespace(type='image',payload=PhotoAttachmentPayload(url='https://unapproved.example/photo', token='test', photo_id=2))
    await gate(downstream, make_message(bot, '', attachments=[foreign]), session_data)
    keep.assert_not_called()
    bot.send_message.side_effect = MaxApiError(403, {'code':'access.denied'})
    await gate(downstream, make_message(bot, '', attachments=[photo]), session_data)
    keep.assert_not_called()
    assert (await credit_db.get_user(101))['balance'] == 2

    async def send(**kwargs):
        assert 'https://files.max.example' not in str(kwargs)
        if kwargs['text'] == 'Ваша открытка готова.':
            raise MaxApiError(403, {'code':'access.denied'})
        return object()
    bot.send_message.side_effect = send
    for _ in range(2):
        await gate(downstream, make_message(bot, '', attachments=[photo]), session_data)
    generate.assert_awaited_once()
    assert await ledger.saved(101) == [result_ref]
    assert await ledger.saved(102) == []
    assert (await credit_db.get_user(101))['balance'] == 1
    assert not await ledger.complete(session['operation'], 101, result_ref, 'gen_ny')
    await gate(downstream, make_message(bot, '/postcards_saved'), session_data)
    button = bot.send_message.await_args.kwargs['attachments'][0].payload.buttons[0][0]
    assert button.payload == 'private_media_download:'+'f'*32
    downstream.assert_not_called()


async def test_maxapi_polling_fetches_and_dispatches_start_without_switching_transport(emergency):
    dispatcher = Dispatcher(storage=MemoryContext, use_create_task=False)
    dispatcher.register_outer_middleware(EmergencyHoldMiddleware(None))
    raw = {'marker': 17, 'updates': [{'update_type':'message_created','timestamp':1,'message':{
        'timestamp':1,'recipient':{'chat_id':42,'chat_type':'dialog'},
        'sender':{'user_id':101,'first_name':'Synthetic','is_bot':False},
        'body':{'mid':'m1','seq':1,'text':'/start'},
    }}]}
    async def send(**kwargs):
        dispatcher.polling = False
        raise MaxApiError(403, {'code':'access.denied'})
    bot = SimpleNamespace(auto_check_subscriptions=True, auto_requests=True, marker_updates=None, commands=[],
                          get_subscriptions=AsyncMock(return_value=SimpleNamespace(subscriptions=[])),
                          get_me=AsyncMock(return_value=SimpleNamespace(username='bot',first_name='Test',user_id=9)),
                          get_updates=AsyncMock(return_value=raw), get_chat_by_id=AsyncMock(return_value=None),
                          send_message=AsyncMock(side_effect=send))
    await asyncio.wait_for(dispatcher.start_polling(bot), timeout=1)
    bot.get_updates.assert_awaited_once_with(marker=None)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs['user_id'] == 101
    assert bot.marker_updates == 17
