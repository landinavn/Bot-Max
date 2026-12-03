import json
from types import SimpleNamespace

import httpx
import pytest

import max_media_attachment_probe as probe


@pytest.mark.parametrize('fault', [None, 'wrong_bot', 'wrong_dialog', 'unknown_send'])
async def test_commercial_probe_uses_admin_only_and_never_resends(tmp_path, monkeypatch, fault):
    path = tmp_path / 'state' / 'session.json'
    attachments = {}
    sent = []
    sources = {}
    calls = []
    prefix = {'image': b'\x89PNG\r\n\x1a\n', 'audio': b'ID3', 'video': b'\0\0\0\x20ftyp'}

    def synthetic(directory):
        for kind, name in probe.TYPES.items():
            sources[kind] = directory / name
            sources[kind].write_bytes(prefix[kind] + bytes(60))
        return sources

    monkeypatch.setattr(probe, 'fixtures', synthetic)
    monkeypatch.setattr(probe, '_pid', lambda: 5)
    answers = iter(['SEND', 'upload.fixture.ru', 'cdn.fixture.ru', 'cdn.fixture.ru',
                    'cdn.fixture.ru', 'cdn.fixture.ru'])
    monkeypatch.setattr('builtins.input', lambda _: next(answers))

    async def no_wait(_):
        pass

    monkeypatch.setattr(probe.asyncio, 'sleep', no_wait)

    def serve(request):
        method, url = request.method, request.url
        calls.append((method, url.host, url.path))
        if url.host != 'platform-api2.max.ru':
            assert 'authorization' not in request.headers
            if url.host == 'upload.fixture.ru':
                assert method == 'POST'
                kind = url.path.removeprefix('/')
                assert sources[kind].read_bytes() in request.read()
                result = {'photos': {'photo': {'token': 'image-slot'}}} if kind == 'image' else {}
                return httpx.Response(200, json=result)
            assert url.host == 'cdn.fixture.ru' and method == 'GET'
            assert source_files_removed()
            kind = url.path.removeprefix('/')
            return httpx.Response(200, content=prefix[kind] + bytes(60), headers={'content-type': probe.MIME_TYPES[kind]})
        assert request.headers['authorization'] == 'synthetic-only-token'
        if url.path == '/me':
            return httpx.Response(200, json={'user_id': 11, 'is_bot': True,
                                           'username': 'another_bot' if fault == 'wrong_bot' else probe.BOT_USERNAME})
        if url.path == '/uploads':
            kind = url.params['type']
            assert method == 'POST' and url.params.keys() == {'type'}
            return httpx.Response(200, json={'url': 'https://upload.fixture.ru/' + kind, 'token': kind + '-slot'})
        if method == 'GET' and url.path.startswith('/videos/'):
            return httpx.Response(200, json={'urls': {'mp4_360': 'https://cdn.fixture.ru/video?opaque=synthetic'}})
        if method == 'GET' and url.path.startswith('/messages/'):
            assert source_files_removed()
            return httpx.Response(200, json=attachments[url.path.rsplit('/',1)[1]])
        assert method == 'POST' and url.path == '/messages'
        assert url.params['user_id'] == '33' and 'chat_id' not in url.params
        body = json.loads(request.read())
        assert body['notify'] is False
        mid = f'mid-{len(sent)}'
        sent.append(mid)
        if fault == 'unknown_send':
            return httpx.Response(503)
        message = {
            'sender': {'user_id': 11},
            'recipient': {'user_id': 99 if fault == 'wrong_dialog' else 33, 'chat_id': 7, 'chat_type': 'dialog'},
            'body': {'mid': mid, 'text': body['text'], 'attachments': []},
        }
        if 'link' in body:
            assert source_files_removed()
            origin = attachments[body['link']['mid']]
            message['link'] = {'type': body['link']['type'], 'sender': origin['sender'], 'chat_id': 7, 'message': origin['body']}
        else:
            assert len(body['attachments']) == 1
            inline = body['attachments'][0]
            inline['payload']['url'] = 'https://cdn.fixture.ru/' + inline['type']
            message['body']['attachments'] = [inline]
        attachments[mid] = message
        return httpx.Response(200, json={'message': message})

    def source_files_removed():
        return bool(sources) and all(not file.exists() for file in sources.values())

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve), follow_redirects=False) as http:
        bot = probe.CommercialClient(http, 'synthetic-only-token', 33)
        with probe._exclusive_session(path):
            if fault == 'wrong_bot':
                with pytest.raises(probe.ProbeError, match='commercial_bot_identity_mismatch'):
                    await probe._commercial_run(path, 5, 33, bot, http)
                assert [call[0] for call in calls] == ['GET']
            elif fault is not None:
                with pytest.raises(probe.ProbeError):
                    await probe._commercial_run(path, 5, 33, bot, http)
                assert len(sent) == 1 and source_files_removed()
                with pytest.raises(probe.ProbeError, match='previous_write_uncertain'):
                    await probe._commercial_run(path, 5, 33, bot, http)
                assert len(sent) == 1
            else:
                report = await probe._commercial_run(path, 5, 33, bot, http)
                assert report == {kind: {'after_source_removal': True, 'after_forward': True} for kind in probe.TYPES}
                assert len(sent) == 6 and source_files_removed()
                await probe._commercial_run(path, 5, 33, bot, http)
                assert len(sent) == 6
                assert 'synthetic-only-token' not in path.read_text()


async def test_wrong_administrator_stops_before_contacting_max(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, '_service_settings', lambda: (1, 33, 'synthetic-only-token', None))
    monkeypatch.setattr('builtins.input', lambda _: '44')

    def blocked(*args, **kwargs):
        pytest.fail('A wrong recipient must stop before creating the HTTP client')

    monkeypatch.setattr(probe.httpx, 'AsyncClient', blocked)
    with pytest.raises(probe.ProbeError, match='administrator_id_mismatch'):
        await probe.commercial(tmp_path / 'session.json')
