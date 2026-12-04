from inspect import signature
from types import SimpleNamespace

import aioresponses.core
from aiohttp import StreamReader
import pytest

import database


@pytest.fixture(scope='session', autouse=True)
def compatible_aioresponses():
    # Keep aioresponses' actual request matching, callbacks and response handling.
    # aiohttp 3.14 gives ClientResponse a stream writer and flow-control protocol.
    response = aioresponses.core.ClientResponse
    if 'stream_writer' not in signature(response).parameters:
        yield
        return

    class MockResponse(response):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, stream_writer=SimpleNamespace(output_size=0), **kwargs)

    class MockProtocol:
        connected = True
        _reading_paused = False

        def pause_reading(self):
            self._reading_paused = True

        def resume_reading(self, *, resume_parser=True):
            self._reading_paused = False

    def reader(loop):
        return StreamReader(MockProtocol(), limit=2**16, loop=loop)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(aioresponses.core, 'ClientResponse', MockResponse)
        patch.setattr(aioresponses.core, 'stream_reader_factory', reader)
        yield


@pytest.fixture
async def credit_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "users.sqlite3")
    await database.init_db()
    return database


@pytest.fixture(autouse=True)
def mock_music_composer_and_preview(monkeypatch):
    # HTTP тесты audio_service вызывают реальные функции с respx; интеграционные
    # тесты очереди/роутера не обращаются к платным моделям или Object Storage.
    from unittest.mock import AsyncMock
    import handlers
    import audio_orders
    writer = AsyncMock(side_effect=lambda notes, tags, title, **kwargs: notes)
    monkeypatch.setattr(handlers, 'write_song_lyrics', writer)
    monkeypatch.setattr(handlers, 'generate_song', AsyncMock(return_value='inline-test-job'))
    result = {'status': 'SUCCESS', 'data': {'musics': [{'audioUrl': 'https://audio.example/1.mp3', 'title': 'Один'}, {'audioUrl': 'https://audio.example/2.mp3', 'title': 'Два'}]}}
    monkeypatch.setattr(handlers, 'wait_for_song', AsyncMock(return_value=result))
    monkeypatch.setattr(handlers, 'wait_for_song_result', AsyncMock(return_value=result))
    monkeypatch.setattr(handlers, 'create_audio_preview', AsyncMock(return_value='https://preview.example/video-clip.mp3'))
    monkeypatch.setattr(handlers, 'make_protected_preview', AsyncMock(return_value='https://preview.example/clip.mp3'))
    monkeypatch.setattr(handlers, 'merge_video_and_audio', AsyncMock(side_effect=lambda video, audio: video))
    monkeypatch.setattr(audio_orders, 'write_song_lyrics', writer)
    monkeypatch.setattr(audio_orders, 'make_protected_preview', AsyncMock(return_value='https://preview.example/clip.mp3'))


@pytest.fixture(autouse=True)
def mock_metrika_upload(monkeypatch):
    # Сервис тестируется отдельно; роутер не отправляет аналитику в настоящий счётчик.
    from unittest.mock import AsyncMock
    import handlers
    monkeypatch.setattr(handlers, 'send_offline_conversion', AsyncMock())


@pytest.fixture(autouse=True)
def mock_video_people_counter(monkeypatch):
    from unittest.mock import AsyncMock
    import handlers
    import video_service
    monkeypatch.setattr(handlers, 'count_people_in_photo', AsyncMock(return_value=1))
    monkeypatch.setattr(video_service, 'count_people_in_photo', AsyncMock(return_value=1))


@pytest.fixture(autouse=True)
def mock_musical_card_media(monkeypatch):
    from unittest.mock import AsyncMock
    from maxapi.types import AttachmentUpload
    import handlers
    monkeypatch.setattr(handlers, 'create_musical_video', AsyncMock(return_value='https://video.example/musical.mp4'))
    monkeypatch.setattr(handlers, 'upload_video_for_max', AsyncMock(return_value=AttachmentUpload(type='video', payload={'token': 'musical-video-token'})))


@pytest.fixture(autouse=True)
def mock_cartoon_theme_media(monkeypatch):
    from unittest.mock import AsyncMock
    from maxapi.types import AttachmentUpload
    import handlers
    monkeypatch.setattr(handlers, 'create_cartoon_avatar_preview', AsyncMock(return_value='https://preview.example/avatar-watermarked.png'))
    monkeypatch.setattr(handlers, 'upload_audio_for_max', AsyncMock(return_value=AttachmentUpload(type='audio',payload={'token':'song-preview-token'})))
    monkeypatch.setattr(handlers, 'create_video_task', AsyncMock(return_value='cartoon-kling-job'))
    monkeypatch.setattr(handlers, 'poll_video_task', AsyncMock(return_value='https://video.example/cartoon-kling.mp4'))


@pytest.fixture(autouse=True)
def outside_black_friday_by_default(monkeypatch):
    # Existing tariff regressions describe ordinary prices. Campaign tests set their own time.
    import black_friday
    monkeypatch.setattr(black_friday, 'now', lambda: black_friday.END)
