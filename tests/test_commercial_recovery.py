import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from botocore.exceptions import ClientError
from maxapi import Dispatcher
from maxapi.context import MemoryContext
from maxapi.types import AttachmentUpload
import pytest

import commercial_recovery as recovery
from config import Config
import database
import handlers
import image_service
import legacy_media
import photo_slot_recovery
from private_media import Access, MediaAccessDenied, MediaProviderBlocked, MediaScopeMiddleware, MediaUnavailable, Owner, media_scope
from service_recovery import ServiceRecoveryMiddleware
from test_emergency_hold import make_message
from test_service_recovery import callback
from test_sales_stats import deliver_webhook, sales_payments


class ClosedS3:
    def __init__(self):
        self.objects = {}
        self.reads = 0

    def put_object(self, *, Bucket, Key, Body, ContentType, Metadata, IfNoneMatch):
        assert Bucket == legacy_media.BUCKET and IfNoneMatch == '*'
        if Key in self.objects:
            raise ClientError({'ResponseMetadata': {'HTTPStatusCode': 412}}, 'PutObject')
        self.objects[Key] = (Body.read(), ContentType, Metadata)

    def head_object(self, *, Bucket, Key):
        assert Bucket == legacy_media.BUCKET
        if Key not in self.objects:
            raise ClientError({'Error': {'Code': '404'}}, 'HeadObject')
        data, mime, meta = self.objects[Key]
        return {'ETag': 'test-etag', 'ContentLength': len(data), 'ContentType': mime, 'Metadata': meta}

    def get_object(self, *, Bucket, Key, IfMatch):
        assert Bucket == legacy_media.BUCKET and IfMatch == 'test-etag'
        self.reads += 1
        return {'Body': BytesIO(self.objects[Key][0])}

    def close(self):
        pass


@pytest.fixture
def live(monkeypatch, tmp_path):
    monkeypatch.setenv(recovery.SETTING, 'postcards,vision_board,photosession,song,musical_card,custom_order')
    monkeypatch.setenv('BOTMAX_SELECTIVE_RECOVERY', 'true')
    monkeypatch.setenv('PRIVATE_MEDIA_REGISTRY', str(tmp_path / 'unused-private-registry'))
    config = Config(token='synthetic', photo_path=tmp_path / 'welcome.png', storage_bucket=legacy_media.BUCKET,
                    storage_access_key_id='synthetic', storage_secret_access_key='synthetic-key',
                    image_api_key='model-key', image_model='test-model')
    monkeypatch.setattr(Config, 'from_env', lambda: config)
    store = ClosedS3()
    monkeypatch.setattr(legacy_media, 'signed_legacy_sdk', lambda _: store)
    recovery.validate(config)
    return config, store


def actor(user):
    return media_scope(Access(Owner('max', str(user))))


def png_bytes():
    output = BytesIO()
    Image.new('RGB', (32, 32)).save(output, 'PNG')
    return output.getvalue()


def bot_fixture():
    return SimpleNamespace(me=SimpleNamespace(username='test_bot'), send_callback=AsyncMock(return_value=object()),
                           send_message=AsyncMock(return_value=object()),
                           upload_media=AsyncMock(return_value=AttachmentUpload(type='image', payload={'token': 'image'})))


async def test_original_welcome_trial_stats_and_product_pause(live, credit_db, monkeypatch, tmp_path):
    monkeypatch.setattr(handlers, 'EXAMPLES_DIR', tmp_path)
    (tmp_path / handlers.MAIN_SCREEN_IMAGE).write_bytes(png_bytes())
    dp = Dispatcher(storage=MemoryContext, use_create_task=False)
    dp.register_outer_middleware(ServiceRecoveryMiddleware(live[0]))
    dp.register_outer_middleware(MediaScopeMiddleware())
    dp.register_outer_middleware(recovery.CommercialMiddleware())
    dp.include_routers(handlers.create_router(admin_user_id=101))
    bot = bot_fixture()
    try:
        await dp.handle(make_message(bot, '/start'))
        await dp.handle(make_message(bot, '/start'))
        assert (await credit_db.get_user(101))['balance'] == 1
        assert bot.upload_media.await_count == 2
        assert 'Аудиопесни' in str(bot.send_message.await_args_list)
        await dp.handle(callback(bot, 'animation_buy:1'))
        assert bot.send_callback.await_args.kwargs['notification'] == recovery.NOTICE
        await dp.handle(make_message(bot, '/stats'))
        assert 'Сгенерировано 0, Покупок 0' in str(bot.send_message.await_args_list)
    finally:
        await dp.shutdown()


async def test_closed_bucket_image_from_generation_to_max_and_owner_only_download(live, monkeypatch):
    _, store = live
    png = png_bytes()
    render = AsyncMock(return_value=[png])
    monkeypatch.setattr(image_service, '_generate_image_bytes', render)
    bot = bot_fixture()
    with actor(101):
        result, = await image_service.generate_vision_boards('https://files.max.example/photo.png', 'Дом')
        assert legacy_media.is_bucket_url(result)
        assert await image_service.upload_image_for_max(bot, result) is bot.upload_media.return_value
        token = legacy_media.download_payload(result)
        assert urlsplit(result).netloc not in token
        await legacy_media.deliver(bot, 101, token)
    with actor(102):
        with pytest.raises(MediaAccessDenied):
            await image_service.upload_image_for_max(bot, result)
        with pytest.raises(MediaAccessDenied):
            await legacy_media.deliver(bot, 102, token)
    assert store.reads == 2
    assert bot.send_message.await_args.kwargs['user_id'] == 101
    assert 'storage.yandexcloud' not in str(bot.send_message.await_args)
    render.assert_awaited_once()


async def test_historical_review_authorizes_only_exact_owner(live, monkeypatch, tmp_path):
    _, store = live
    key = 'vision-boards/' + 'a' * 32 + '.png'
    store.objects[key] = (png_bytes(), 'image/png', {})
    url = legacy_media.locator(live[0], key)
    with actor(101), pytest.raises(MediaAccessDenied):
        await legacy_media.read_image(url, 10000)
    approval = tmp_path / 'review.json'
    approval.write_text('{"' + key + '": "101"}')
    approval.chmod(0o600)
    monkeypatch.setenv('BOTMAX_LEGACY_REVIEWED_OBJECTS', str(approval))
    with actor(101):
        assert await legacy_media.read_image(url, 10000) == png_bytes()
    with actor(102), pytest.raises(MediaAccessDenied):
        await legacy_media.read_image(url, 10000)
    assert store.reads == 1


async def test_verified_provider_get_signature_is_bounded_and_input_owner_checked(live, monkeypatch):
    from legacy_photo_recovery import signed_legacy_sdk
    config, store = live
    key = 'vision-boards/' + 'a' * 32 + '.png'
    with actor(101):
        body = png_bytes()
        legacy_media.put_owned(store, config, key, body=BytesIO(body), mime='image/png', size=len(body))
        url = legacy_media.locator(config, key)
        with pytest.raises(MediaProviderBlocked):
            await legacy_media.vendor_input(url, 'piapi-kling')
    monkeypatch.setenv(recovery.PROVIDER_SETTING, 'piapi-kling=300')
    with signed_legacy_client(config, signed_legacy_sdk) as sdk:
        monkeypatch.setattr(store, 'generate_presigned_url', sdk.generate_presigned_url, raising=False)
        with actor(101):
            signed = await legacy_media.vendor_input(url, 'piapi-kling')
        with actor(102), pytest.raises(MediaAccessDenied):
            await legacy_media.vendor_input(url, 'piapi-kling')
    query = parse_qs(urlsplit(signed).query)
    assert query['X-Amz-Expires'] == ['300']
    assert query['X-Amz-Algorithm'] == ['AWS4-HMAC-SHA256']
    assert query['X-Amz-Signature']
    assert '?' not in url


def signed_legacy_client(config, sdk_factory):
    from contextlib import closing
    return closing(sdk_factory(config))


def test_configuration_enables_one_product_without_enabling_other_workers(live, monkeypatch):
    monkeypatch.setenv(recovery.SETTING, 'animation')
    with pytest.raises(ValueError, match='TTL'):
        recovery.validate(live[0])
    monkeypatch.setenv(recovery.PROVIDER_SETTING, 'piapi-kling=300')
    recovery.validate(live[0])
    assert recovery.allowed('animation') and not recovery.allowed('cartoon')
    assert not recovery.credits_available()
    with pytest.raises(MediaUnavailable):
        recovery.require_invoice('photo_order')
    assert recovery.event_product('song_review:approve', {'cartoon_flow': True}) == 'cartoon'
    assert recovery.event_product('avatar_ok_1', {}) == 'cartoon'
    assert recovery.event_product('', {'animation_order_id': 'synthetic'}) == 'animation'


async def test_packages_and_already_issued_payment_are_independent(live, credit_db, sales_payments, monkeypatch):
    await sales_payments.create_payment_link(101, 3)
    key = sales_payments._request_payment_link.await_args.args[0]['order_id']
    order = await credit_db.get_payment_order(key)
    monkeypatch.setenv(recovery.SETTING, '')
    with pytest.raises(MediaUnavailable):
        await sales_payments.create_payment_link(101, 3)
    assert (await deliver_webhook(sales_payments, order)).status == 200
    assert (await deliver_webhook(sales_payments, order)).status == 200
    assert (await database.get_user(101))['balance'] == 3


async def test_paid_photo_reserves_once_and_reuses_uploaded_frame(live, credit_db, monkeypatch):
    config, store = live
    order_id = 'photo_synthetic'
    await database.create_photo_order(order_id, 101)
    await database.mark_photo_paid(order_id, 'synthetic-provider-payment')
    png = png_bytes()

    async def lost_response(*args, **kwargs):
        key = photo_slot_recovery.current_key()
        legacy_media.put_owned(store, config, key, body=BytesIO(png), mime='image/png', size=len(png))
        raise TimeoutError('simulated restart after write')

    generator = AsyncMock(side_effect=lost_response)
    with actor(101):
        with pytest.raises(TimeoutError):
            await photo_slot_recovery.generate_once(generator, order_id, 101, 1, 'photo', 'prompt')
        result = await photo_slot_recovery.generate_once(generator, order_id, 101, 1, 'photo', 'prompt')
        assert await legacy_media.read_image(result, 10000) == png
    with actor(102), pytest.raises(MediaAccessDenied):
        await photo_slot_recovery.generate_once(generator, order_id, 102, 1, 'photo', 'prompt')
    generator.assert_awaited_once()
    assert len(store.objects) == 1


async def test_paid_slot_concurrent_unknown_submission_is_never_repeated(live, credit_db):
    order_id = 'photo_synthetic'
    await database.create_photo_order(order_id, 101)
    await database.mark_photo_paid(order_id, 'synthetic-provider-payment')
    results = await asyncio.gather(*(photo_slot_recovery.claim(order_id, 101, 2) for _ in range(3)))
    assert len({key for _, key in results}) == 1
    assert sum(created for created, _ in results) == 1


async def test_musical_order_paid_webhook_then_owned_result_survives_max_failure(live, credit_db, sales_payments):
    from musical_orders import PaidMusicalWorker

    config, store = live
    order_id = 'music_paid'
    card_key = 'vision-boards/card.png'
    audio_key = 'audio-previews/full.mp3'
    clip = b'ID3 synthetic audio'
    card = png_bytes()
    with actor(101):
        legacy_media.put_owned(store, config, card_key, body=BytesIO(card), mime='image/png', size=len(card))
        legacy_media.put_owned(store, config, audio_key, body=BytesIO(clip), mime='audio/mpeg', size=len(clip))
    await database.create_musical_order(order_id, 101, legacy_media.locator(config, card_key),
                                        legacy_media.locator(config, audio_key), 'direct')
    order = await database.get_musical_order(order_id)
    assert (await deliver_webhook(sales_payments, order)).status == 200
    assert (await deliver_webhook(sales_payments, order)).status == 200
    final_key = 'videos/result.mp4'

    async def render(image, audio):
        assert await legacy_media.read_image(image, 10000) == card
        video = b'mocked mp4'
        legacy_media.put_owned(store, config, final_key, body=BytesIO(video), mime='video/mp4', size=len(video))
        return legacy_media.locator(config, final_key)

    bot = bot_fixture()
    bot.upload_media.side_effect = [RuntimeError('Transient upload refusal'),
                                    AttachmentUpload(type='video', payload={'token': 'result'})]
    renderer = AsyncMock(side_effect=render)
    worker = PaidMusicalWorker(bot, renderer=renderer)
    await worker.process(order_id)
    assert (await database.get_musical_order(order_id))['result_url'] == legacy_media.locator(config, final_key)
    await database.update_musical_order(order_id, next_attempt_at=0)
    await worker.process(order_id)
    renderer.assert_awaited_once()
    assert (await database.get_musical_order(order_id))['delivered'] == 1
    assert 'storage.yandexcloud' not in str(bot.send_message.await_args_list)


async def test_studio_publishes_to_distinct_key_and_reuses_checksum(live, tmp_path):
    from multstudio.assets import Assets

    config, store = live
    assets = Assets(tmp_path, config)
    png = png_bytes()
    with actor(101):
        relative, checksum = await assets.write(png, 'png', job_id='1' * 32, name='image.png')
        url = await assets.publish(relative)
        assert url == await assets.publish(relative)
        assert await legacy_media.read_image(url, 10000) == png
    with actor(102), pytest.raises(MediaAccessDenied):
        await legacy_media.read_image(url, 10000)
    [(key, (_, _, metadata))] = list(store.objects.items())
    assert key.startswith('studio/recovery/')
    assert metadata['botmax-sha256'] == checksum


async def test_vendor_posts_use_only_verified_temporary_values(live, monkeypatch):
    import httpx
    from multstudio.adapters import KlingAdapter
    from legacy_photo_recovery import signed_legacy_sdk

    config, store = live
    monkeypatch.setenv(recovery.PROVIDER_SETTING, 'piapi-kling-avatar=300')
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(200, json={'data': {'task_id': 'synthetic-task'}})

    with actor(101), signed_legacy_client(config, signed_legacy_sdk) as sdk:
        monkeypatch.setattr(store, 'generate_presigned_url', sdk.generate_presigned_url, raising=False)
        for key, body, mime in [('studio/character.png', png_bytes(), 'image/png'),
                                ('studio/speech.mp3', b'ID3 sample', 'audio/mpeg')]:
            legacy_media.put_owned(store, config, key, body=BytesIO(body), mime=mime, size=len(body))
        image = legacy_media.locator(config, 'studio/character.png')
        audio = legacy_media.locator(config, 'studio/speech.mp3')
        adapter = KlingAdapter('synthetic', transport=httpx.MockTransport(reply))
        assert await adapter.avatar(image, audio, 'Тест без внешнего запроса') == 'synthetic-task'
    import json
    body = json.loads(requests[0].content)['input']
    assert body['image_url'].startswith(image + '?')
    assert body['local_dubbing_url'].startswith(audio + '?')
    assert len(requests) == 1


async def test_custom_material_is_a_checked_attachment_to_staff(live, credit_db, monkeypatch):
    config, store = live
    png = png_bytes()
    photo_key = 'legacy-inputs/custom.png'
    with actor(101):
        legacy_media.put_owned(store, config, photo_key, body=BytesIO(png), mime='image/png', size=len(png))
    ref = legacy_media.locator(config, photo_key)
    bot = bot_fixture()
    dp = Dispatcher(storage=MemoryContext, use_create_task=False)
    dp.register_outer_middleware(MediaScopeMiddleware())
    dp.register_outer_middleware(recovery.CommercialMiddleware())
    router = handlers.create_router(admin_user_id=700)
    dp.include_routers(router)
    context = MemoryContext(chat_id=42, user_id=101)
    await context.set_state(handlers.PosterStates.waiting_for_custom_deadline)
    await context.update_data(custom_occasion='Юбилей', custom_contact='Синтетический контакт',
                              custom_names='Вымышленный персонаж', custom_idea='Синтетический сюжет',
                              custom_materials=[{'url': ref}])
    try:
        event = callback(bot, 'custom_deadline_1')
        action = next(route.func_event for route in router.event_handlers if route.func_event.__name__ == 'custom_submit')
        with actor(101):
            await action(event, context)
        bot.upload_media.assert_awaited_once()
        assert any(call.kwargs.get('user_id') == 700 for call in bot.send_message.await_args_list)
        assert 'storage.yandexcloud' not in str(bot.send_message.await_args_list)
        assert not await context.get_data()
    finally:
        await dp.shutdown()


async def test_readonly_queue_and_provider_lookup_use_saved_id(live, credit_db, monkeypatch):
    from commercial_recovery_check import lookup, queues
    import audio_service

    await database.create_audio_order('audio-test', 101, 'fun', 'other', 'details', None, 'lyrics', 'style', 'title')
    await database.mark_audio_paid('audio-test', 'synthetic-provider-audio')
    await database.update_audio_order('audio-test', submit_started=1, job_id='saved-task-id')
    read_status = AsyncMock(return_value={'status': 'SUCCESS', 'stored': 'do not print'})
    monkeypatch.setattr(audio_service, 'fetch_song', read_status)
    result = await lookup(live[0], database.DATABASE_PATH, 'song', 'audio-test')
    assert result == {'tasks': [{'provider': 'ttapi', 'state': 'success'}], 'paid_requests': 0}
    read_status.assert_awaited_once_with('saved-task-id')
    assert queues(database.DATABASE_PATH)['song_task_saved'] == 1
    assert (await database.get_audio_order('audio-test'))['job_id'] == 'saved-task-id'


@pytest.mark.parametrize('invalid', ['wrong_owner', 'conflicting_keys', 'empty_owner'])
async def test_legacy_owner_metadata_does_not_fall_back_to_reviewed_on_invalid_tag(live, tmp_path, monkeypatch, invalid):
    config, store = live
    key = 'vision-boards/sample.png'
    data = png_bytes()
    with actor(102):
        legacy_media.put_owned(store, config, key, body=BytesIO(data), mime='image/png', size=len(data))
    stored = store.objects[key][2]['botmax-owner']
    metadata = {'BotMax-Owner': stored}
    if invalid == 'conflicting_keys':
        metadata['botmax-owner'] = legacy_media._owner_tag(config, '101', key)
    elif invalid == 'empty_owner':
        metadata['BotMax-Owner'] = None
    store.objects[key] = (data, 'image/png', metadata)
    manifest = tmp_path / 'approved.json'
    manifest.write_text('{"' + key + '": "101"}')
    manifest.chmod(0o600)
    monkeypatch.setenv('BOTMAX_LEGACY_REVIEWED_OBJECTS', str(manifest))
    with actor(101), pytest.raises(MediaAccessDenied):
        await legacy_media.read_image(legacy_media.locator(config, key), 10000)
    assert store.reads == 0
