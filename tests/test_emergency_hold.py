from contextlib import asynccontextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from maxapi.types import MessageCallback, MessageCreated

import bot as entrypoint
from config import Config
import emergency_hold as hold
import image_service
import legacy_photo_recovery as recovery
from media_policy import Policy, policy_scope
import private_media as media
from test_sales_stats import SALE_CASES, deliver_webhook, make_order, sales_payments


@pytest.fixture
def emergency(monkeypatch):
    monkeypatch.setenv('BOTMAX_EMERGENCY_HOLD', 'true')
    monkeypatch.delenv('BOTMAX_EMERGENCY_POSTCARD_PILOT', raising=False)


def make_callback(bot, payload):
    user = SimpleNamespace(user_id=101, is_bot=False)
    callback = SimpleNamespace(payload=payload, user=user, callback_id='test')
    return MessageCallback.model_construct(callback=callback, bot=bot, timestamp=0)


def make_message(bot, text, *, user=101, chat='dialog', attachments=None):
    message = SimpleNamespace(sender=SimpleNamespace(user_id=user, is_bot=False),
                              recipient=SimpleNamespace(chat_id=42, chat_type=chat),
                              body=SimpleNamespace(text=text, attachments=attachments))
    return MessageCreated.model_construct(message=message, bot=bot, timestamp=0)


@pytest.mark.parametrize('payload', ['buy_1', 'audio_generate', 'dm_video', 'postcard_retry',
                                    'studio_confirm', 'mother_song_start', 'private_media_download:bad'])
async def test_old_buttons_do_not_reach_handlers(emergency, payload):
    bot = SimpleNamespace(send_callback=AsyncMock(), send_message=AsyncMock())
    handler = AsyncMock()
    await hold.EmergencyHoldMiddleware(None)(handler, make_callback(bot, payload), {})
    handler.assert_not_called()
    bot.send_callback.assert_awaited_once()
    assert bot.send_message.call_args.kwargs['user_id'] == 101


async def test_only_retained_download_bypasses_hold_and_off_is_transparent(emergency, monkeypatch):
    handler = AsyncMock(return_value='normal route')
    middleware = hold.EmergencyHoldMiddleware(None)
    assert await middleware(handler, make_callback(None, 'private_media_download:'+'a'*32), {}) == 'normal route'
    monkeypatch.setenv('BOTMAX_EMERGENCY_HOLD', 'false')
    assert await middleware(handler, make_callback(None, 'buy_1'), {}) == 'normal route'
    assert handler.await_count == 2


@pytest.mark.parametrize('kind,tariff,keys', SALE_CASES)
async def test_already_issued_payment_is_still_counted_once(credit_db, sales_payments, emergency, monkeypatch, kind, tariff, keys):
    with monkeypatch.context() as setup:
        setup.setenv('BOTMAX_EMERGENCY_HOLD', 'false')
        order = await make_order(credit_db, kind, tariff)
    for _ in range(2):
        response = await deliver_webhook(sales_payments, order)
        assert response.status == 200 and response.text == 'OK'
    user = await credit_db.get_user(101)
    assert user['total_purchases'] == 1
    assert user['balance'] == (tariff if kind.startswith('credit') else 0)
    sales_payments._request_payment_link.assert_not_called()


async def test_sale_and_generation_guards_run_before_transport(sales_payments, emergency):
    config = Config(token='test', photo_path=Path('unused'))
    with pytest.raises(media.MediaUnavailable):
        await sales_payments.create_payment_link(101, 1)
    with pytest.raises(media.MediaUnavailable):
        await sales_payments.create_promo1111_payment_link(101, 'promo')
    sales_payments._request_payment_link.assert_not_called()
    with pytest.raises(media.MediaUnavailable):
        media.generation_policy(config)
    with pytest.raises(media.MediaUnavailable):
        media.mutation_policy()
    with pytest.raises(media.MediaUnavailable):
        media.provider_input('https://example.test/legacy.png', 'heygen')


async def test_start_keeps_webhook_and_skips_workers(emergency, monkeypatch, sales_payments):
    from media_lifecycle_runtime import LifecycleFenceMiddleware
    from max_subject_requests import SubjectRestrictionMiddleware

    max_bot = object()
    @asynccontextmanager
    async def open_bot(token):
        yield max_bot

    dispatcher = SimpleNamespace(register_outer_middleware=Mock(), include_routers=Mock(),
                                 start_polling=AsyncMock(), shutdown=AsyncMock())
    start_webhook = AsyncMock(return_value=SimpleNamespace(cleanup=AsyncMock()))
    monkeypatch.setattr(entrypoint, 'configure_logging', Mock())
    monkeypatch.setattr(entrypoint.Config, 'from_env', lambda: replace(sales_payments.config, admin_user_id=101))
    monkeypatch.setattr(entrypoint, 'create_max_bot', open_bot)
    monkeypatch.setattr(entrypoint, 'Dispatcher', lambda **kw: dispatcher)
    monkeypatch.setattr(entrypoint, 'init_db', AsyncMock())
    monkeypatch.setattr(entrypoint, 'create_router', Mock())
    monkeypatch.setattr(entrypoint, 'configure_studio', AsyncMock())
    monkeypatch.setattr(entrypoint, 'start_webhook_server', start_webhook)
    worker_names = ('PaidAudioWorker', 'PaidMusicalWorker', 'PaidPhotoWorker', 'PaidCartoonWorker',
                    'PromoOfferWorker', 'PaidAnimationWorker')
    for name in (*worker_names, 'PaymentIncidentWorker'):
        monkeypatch.setattr(entrypoint, name, Mock(return_value=SimpleNamespace(run=AsyncMock())))
    await entrypoint.main()
    dispatcher.start_polling.assert_awaited_once_with(max_bot)
    middleware = [call.args[0] for call in dispatcher.register_outer_middleware.call_args_list]
    assert isinstance(middleware[0], LifecycleFenceMiddleware)
    assert isinstance(middleware[1], SubjectRestrictionMiddleware)
    assert isinstance(middleware[2], hold.EmergencyHoldMiddleware)
    assert sum(isinstance(item, hold.EmergencyHoldMiddleware) for item in middleware) == 1
    assert start_webhook.await_args.kwargs == {'audio_worker': None, 'musical_worker': None}
    entrypoint.configure_studio.assert_not_called()
    for name in worker_names:
        getattr(entrypoint, name).return_value.run.assert_not_called()


@pytest.fixture
def pilot_config(emergency, tmp_path, monkeypatch):
    registry = tmp_path / 'media.sqlite3'
    registry.touch(mode=0o600)
    monkeypatch.setenv('BOTMAX_EMERGENCY_POSTCARD_PILOT', 'true')
    return Config(token='test', photo_path=Path('unused'), admin_user_id=101, private_media_pilot_user_id=101,
                  private_media_products=frozenset({'postcards'}), private_media_storage_verified=True,
                  private_media_profile='yandex-v1', private_media_yandex_controls_verified=True,
                  private_media_bucket='wish-bot-private-media', private_media_registry=registry)


@pytest.mark.parametrize('user,chat,attachments', [(102,'dialog',None), (101,'chat',None), (101,'dialog',[object()])])
async def test_pilot_rejects_other_user_group_and_upload(pilot_config, monkeypatch, user, chat, attachments):
    runner = AsyncMock()
    monkeypatch.setattr(hold, 'run_postcard_pilot', runner)
    bot = SimpleNamespace(send_message=AsyncMock())
    event = make_message(bot, hold.PILOT_COMMAND, user=user, chat=chat, attachments=attachments)
    handler = AsyncMock()
    await hold.EmergencyHoldMiddleware(pilot_config)(handler, event, {})
    handler.assert_not_called()
    runner.assert_not_called()


async def test_pilot_scope_only_allows_private_postcard_and_claims_before_generation(pilot_config, monkeypatch):
    import media_policy
    source_ref = media.PREFIX+'e'*32
    result_ref = media.PREFIX+'f'*32
    async def policy(*args):
        return Policy('postcards', 'private', 'max', '101', 'emergency-postcard-pilot')
    def store(config, data, mime, *, purpose):
        hold.require_generation_open()
        assert data.startswith(b'\x89PNG\r\n\x1a\n') and mime == 'image/png'
        return source_ref
    async def generate(source, mode, text):
        hold.require_generation_open()
        assert source == source_ref
        with pytest.raises(media.MediaUnavailable):
            media.mutation_policy()
        with policy_scope(Policy('photosession', 'private', 'max', '101', 'other')):
            with pytest.raises(media.MediaUnavailable):
                hold.require_generation_open()
        return [result_ref]

    monkeypatch.setattr(media_policy, 'bind_operation', policy)
    monkeypatch.setattr(media, 'store_bytes', store)
    monkeypatch.setattr(image_service, 'generate_postcards', AsyncMock(side_effect=generate))
    upload = AsyncMock(return_value=object())
    monkeypatch.setattr(media, 'upload_for_max', upload)
    max_bot = SimpleNamespace(send_message=AsyncMock(return_value=object()))
    event = make_message(max_bot, hold.PILOT_COMMAND)
    await hold.EmergencyHoldMiddleware(pilot_config)(AsyncMock(), event, {})
    upload.assert_awaited_once()
    assert upload.call_args.args[1] == result_ref
    assert upload.call_args.kwargs['destination_user'] == 101
    with pytest.raises(FileExistsError):
        await hold.run_postcard_pilot(max_bot, pilot_config, 101)
    image_service.generate_postcards.assert_awaited_once()
    with pytest.raises(media.MediaUnavailable):
        hold.require_generation_open()


async def test_signed_legacy_verify_and_one_owner_delivery(tmp_path, monkeypatch):
    data = hold._fixture()
    key = 'vision-boards/'+'a'*32+'.png'
    bucket = 'vision-board-bot-images'
    database = tmp_path / 'orders.sqlite3'
    registry_dir = tmp_path / 'registry'
    registry_dir.mkdir(mode=0o700)
    registry = registry_dir / 'private.sqlite3'
    registry.touch(mode=0o600)
    config = Config(token='test', photo_path=Path('unused'), storage_bucket=bucket, private_media_registry=registry)
    with sqlite3.connect(database) as db:
        db.executescript('''CREATE TABLE photo_orders (order_id,status,user_id);
                            CREATE TABLE photo_results (order_id,slot,delivered,image_url);''')
        db.execute("INSERT INTO photo_orders VALUES ('order','paid',101)")
        for slot, delivered in ((1,1),(2,0)):
            db.execute('INSERT INTO photo_results VALUES (?,?,?,?)',
                       ('order', slot, delivered, f'https://storage.yandexcloud.net/{bucket}/{key}'))
    s3 = SimpleNamespace(head_object=Mock(return_value={'ContentLength':len(data), 'ContentType':'image/png'}),
                         get_object=Mock(side_effect=lambda **kw: {'Body':BytesIO(data)}), close=Mock())
    monkeypatch.setattr(recovery, 'signed_legacy_sdk', Mock(return_value=s3))
    max_bot = SimpleNamespace(upload_media=AsyncMock(return_value=SimpleNamespace(payload=SimpleNamespace(token='mock'))),
                              send_message=AsyncMock(return_value=object()))
    @asynccontextmanager
    async def open_bot(token):
        yield max_bot
    import max_client
    monkeypatch.setattr(max_client, 'create_max_bot', open_bot)
    with pytest.raises(media.MediaUnavailable):
        await recovery.recover(config, database, 'order', 2, deliver=True)
    s3.head_object.assert_not_called()
    assert await recovery.recover(config, database, 'order', 1) == 'authorized_legacy_read_ok'
    s3.head_object.assert_called_once_with(Bucket=bucket, Key=key)
    max_bot.upload_media.assert_not_called()
    assert await recovery.recover(config, database, 'order', 1, deliver=True) == 'legacy_photo_delivery_confirmed'
    assert max_bot.send_message.await_args.kwargs['user_id'] == 101
    with pytest.raises(FileExistsError):
        await recovery.recover(config, database, 'order', 1, deliver=True)
    max_bot.send_message.assert_awaited_once()


def test_provisions_empty_separate_registry_and_refuses_existing(tmp_path):
    from media_registry import VERSION, initialize_fresh_registry, registry_connection
    directory = tmp_path / 'restricted'
    directory.mkdir(mode=0o700)
    path = directory / 'registry.sqlite3'
    initialize_fresh_registry(path)
    marker = path.with_suffix('.sqlite3.required')
    assert path.stat().st_mode & 0o777 == 0o600
    assert marker.stat().st_mode & 0o777 == 0o600
    with registry_connection(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == VERSION
        assert db.execute('SELECT count(*) FROM media_objects').fetchone()[0] == 0
    with pytest.raises(media.MediaUnavailable):
        initialize_fresh_registry(path)


async def test_bad_signature_during_hold_never_updates_order(credit_db, sales_payments, emergency, monkeypatch):
    with monkeypatch.context() as setup:
        setup.setenv('BOTMAX_EMERGENCY_HOLD', 'false')
        order = await make_order(credit_db, 'credit', 1)
    response = await deliver_webhook(sales_payments, order, signature='invalid')
    assert response.status == 403
    assert (await credit_db.get_payment_order(order['order_id']))['status'] == 'pending'


async def test_emergency_blocks_new_order_before_sqlite(credit_db, emergency):
    with pytest.raises(media.MediaUnavailable):
        await credit_db.create_photo_order('photo_no_order', 101, 590)
    assert await credit_db.get_photo_order('photo_no_order') is None


@pytest.mark.parametrize('kind', ['animation', 'ded_moroz'])
async def test_other_existing_orders_keep_payment_idempotency(credit_db, sales_payments, emergency, monkeypatch, kind):
    with monkeypatch.context() as setup:
        setup.setenv('BOTMAX_EMERGENCY_HOLD', 'false')
        if kind == 'animation':
            order = await credit_db.create_animation_order(101, 'one')
            get_order = credit_db.get_animation_order
        else:
            import ded_moroz_sales
            setup.setattr(ded_moroz_sales, 'enabled', lambda: True)
            setup.setattr(ded_moroz_sales, 'price_at', lambda: 149000)
            order = await ded_moroz_sales.checkout(101)
            get_order = ded_moroz_sales.payment
    for _ in range(2):
        assert (await deliver_webhook(sales_payments, order)).status == 200
    assert (await get_order(order['order_id']))['status'] == 'paid'
    user = await credit_db.get_user(101)
    assert user['total_purchases'] == 1 and user['balance'] == 0


async def test_uncertain_pilot_result_stays_blocked_across_calls(pilot_config, monkeypatch):
    import media_policy
    policy = Policy('postcards', 'private', 'max', '101', 'emergency-postcard-pilot')
    monkeypatch.setattr(media_policy, 'bind_operation', AsyncMock(return_value=policy))
    monkeypatch.setattr(media, 'store_bytes', Mock(return_value=media.PREFIX+'e'*32))
    generator = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(image_service, 'generate_postcards', generator)
    with pytest.raises(TimeoutError):
        await hold.run_postcard_pilot(None, pilot_config, 101)
    with pytest.raises(FileExistsError):
        await hold.run_postcard_pilot(None, pilot_config, 101)
    generator.assert_awaited_once()
    assert not hold.pilot_ready(replace(pilot_config, private_media_enabled=True), 101)
