from io import BytesIO
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

import handlers
import image_service
import legacy_image_storage as legacy
from config import Config
from private_media import Access, MediaAccessDenied, Owner, media_scope


BUCKET = 'vision-board-bot-images'
KEY = 'vision-boards/' + 'a' * 32 + '.png'
URL = f'https://storage.yandexcloud.net/{BUCKET}/{KEY}'


@pytest.fixture
def png():
    out = BytesIO()
    Image.new('RGB', (32, 32)).save(out, format='PNG')
    return out.getvalue()


@pytest.fixture
def enabled(monkeypatch, tmp_path):
    monkeypatch.setenv('BOTMAX_LEGACY_AUTH_IMAGES', 'true')
    config = Config(token='synthetic', photo_path=tmp_path / 'unused.png', storage_bucket=BUCKET,
                    image_api_key='synthetic', image_model='test-model')
    monkeypatch.setattr(Config, 'from_env', lambda: config)
    return config


@pytest.mark.asyncio
async def test_image_write_verified_by_auth_head_without_anonymous_request(monkeypatch, enabled, png):
    sdk = Mock()
    sdk.head_object.return_value = {'ContentType': 'image/png', 'ContentLength': len(png)}
    monkeypatch.setattr(image_service, '_storage_client', Mock(return_value=sdk))
    monkeypatch.setattr(image_service, '_generate_image_bytes', AsyncMock(return_value=[png]))
    monkeypatch.setattr(image_service, 'uuid4', lambda: Mock(hex='a' * 32))

    assert await image_service.generate_vision_boards('https://max-media.example/source', 'Дом') == [URL]
    assert sdk.put_object.call_args.kwargs['Bucket'] == BUCKET
    assert sdk.put_object.call_args.kwargs['Key'] == KEY
    sdk.head_object.assert_called_once_with(Bucket=BUCKET, Key=KEY)
    sdk.close.assert_called_once()


@pytest.mark.asyncio
async def test_authenticated_head_wrong_length_stops_delivery(monkeypatch, enabled, png):
    sdk = Mock()
    sdk.head_object.return_value = {'ContentType': 'image/png', 'ContentLength': len(png) + 1}
    monkeypatch.setattr(image_service, '_storage_client', Mock(return_value=sdk))
    monkeypatch.setattr(image_service, '_generate_image_bytes', AsyncMock(return_value=[png]))

    with pytest.raises(image_service.ImageGenerationError, match='подтвердить сохранение'):
        await image_service.generate_vision_boards('https://max-media.example/source', 'Дом')
    sdk.close.assert_called_once()


@pytest.mark.asyncio
async def test_only_scoped_result_goes_from_auth_get_to_max_attachment(monkeypatch, enabled, png):
    sdk = Mock()
    sdk.head_object.return_value = {'ContentType': 'image/png', 'ContentLength': len(png)}
    stream = BytesIO(png)
    sdk.get_object.return_value = {'Body': stream}
    connect = Mock(return_value=sdk)
    monkeypatch.setattr(legacy, 'signed_legacy_sdk', connect)
    bot = Mock(upload_media=AsyncMock())
    attachment = Mock()
    attachment.payload.token = 'synthetic-media-token'
    bot.upload_media.return_value = attachment

    with pytest.raises(MediaAccessDenied):
        await image_service.upload_image_for_max(bot, URL)
    with media_scope(Access(Owner('max', '42'))):
        with pytest.raises(MediaAccessDenied):
            with legacy.owned_delivery(URL, 43):
                pytest.fail('A different owner must be refused')
        connect.assert_not_called()
        with legacy.owned_delivery(URL, 42):
            other = URL.replace('a' * 32, 'b' * 32)
            with pytest.raises(MediaAccessDenied):
                await image_service.upload_image_for_max(bot, other)
            assert await image_service.upload_image_for_max(bot, URL) is attachment
        with pytest.raises(MediaAccessDenied):
            await image_service.upload_image_for_max(bot, URL)

    sdk.get_object.assert_called_once_with(Bucket=BUCKET, Key=KEY)
    assert stream.closed
    assert bot.upload_media.await_args.args[0].buffer == png
    bot.upload_media.assert_awaited_once()
    assert URL not in str(handlers.result_keyboard(URL))


@pytest.mark.parametrize('bad_url', [URL+'?X-Amz-Signature=x', URL.replace(BUCKET, 'another-bucket'),
                                     URL.replace('/vision-boards/', '/vision-boards/../'),
                                     URL.replace('storage.yandexcloud.net', 'other.example')])
def test_image_locator_does_not_accept_other_origins_or_presigned_urls(enabled, bad_url):
    assert not legacy.uses_attachment(bad_url)


def test_off_preserves_existing_public_download_button(monkeypatch):
    monkeypatch.delenv('BOTMAX_LEGACY_AUTH_IMAGES', raising=False)
    assert not legacy.uses_attachment(URL)
    assert URL in str(handlers.result_keyboard(URL))
