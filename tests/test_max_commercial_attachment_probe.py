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
    monkeypatch.setattr(probe, '_synthetic_content', lambda kind, data: data.startswith(prefix[kind]))
    monkeypatch.setattr(probe, '_pid', lambda: 5)
    answers = iter(['SEND', 'upload.fixture.ru', 'cdn.fixture.ru'] if fault not in ('wrong_dialog', 'unknown_send')
                   else ['SEND', 'upload.fixture.ru', '7'])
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
        if url.path == '/chats/7':
            return httpx.Response(200, json={'type':'dialog','chat_id':7,'dialog_with_user':{'user_id':33}})
        if url.path == '/messages' and method == 'GET':
            return httpx.Response(200, json={'messages':list(attachments.values())})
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
        body = json.loads(request.read())
        assert body['notify'] is False
        mid = f'mid-{len(sent)}'
        sent.append(mid)
        if fault == 'unknown_send':
            return httpx.Response(503)
        message = {
            'sender': {'user_id': 11},
            'recipient': {'user_id': 99 if fault == 'wrong_dialog' else 33, 'chat_id': 7, 'chat_type': 'dialog'},
            'body': {'mid': mid, 'text': body.get('text'), 'attachments': []},
        }
        if 'link' in body:
            assert dict(url.params) == {'chat_id': '7'}
            assert set(body) == {'link', 'notify'}
            assert source_files_removed()
            origin = attachments[body['link']['mid']]
            message['link'] = {'type': body['link']['type'], 'sender': origin['sender'], 'chat_id': 7, 'message': origin['body']}
        else:
            assert url.params['user_id'] == '33' and 'chat_id' not in url.params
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
                with pytest.raises(probe.ProbeError, match='previous_write_uncertain|wrong_message_dialog'):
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


@pytest.fixture
def synthetic_media(tmp_path):
    directory = tmp_path / 'expected'
    directory.mkdir()
    return {kind: file.read_bytes() for kind, file in probe.fixtures(directory).items()}


def test_fixture_content_checks_tolerate_max_image_encoding_and_reject_other_media(synthetic_media, tmp_path):
    from io import BytesIO
    from PIL import Image

    jpeg = BytesIO()
    with Image.open(BytesIO(synthetic_media['image'])) as photo:
        photo.resize((288,192)).save(jpeg, format='JPEG', quality=70)
    assert probe._synthetic_content('image', jpeg.getvalue())
    wrong = BytesIO()
    Image.new('RGB', (192,128), '#293859').save(wrong, format='PNG')
    assert not probe._synthetic_content('image', wrong.getvalue())
    assert probe._synthetic_content('audio', synthetic_media['audio'])
    assert probe._synthetic_content('video', synthetic_media['video'])
    assert not probe._synthetic_content('audio', synthetic_media['video'])


@pytest.mark.parametrize('fault', [None, 'duplicate', 'missing', 'wrong_dialog', 'wrong_attachment'])
async def test_resume_legacy_photo_sends_only_audio_video_and_their_forwards(tmp_path, monkeypatch, synthetic_media, fault):
    path = tmp_path / 'session.json'
    run = 'a01b02c03d04'
    # This is the on-disk state left when the old script aborted before saving the photo message ID.
    probe._write(path, {'phase':'sending','admin':33,'bot_id':11,'run':run,'original':{},'forwarded':{}})
    recipient = {'chat_type':'dialog','chat_id':7,'user_id':33}
    sender = {'user_id':11}
    acknowledged_photo = {'sender':sender, 'recipient':recipient,
        'body':{'mid':'photo-from-first-run','text':probe._synthetic_text(run, 'image'),
                'attachments':[{'type':'audio' if fault == 'wrong_attachment' else 'image',
                                'payload':{'photo_id':91,'token':'different-message-token',
                                           'url':'https://cdn.fixture.ru/image'}}]}}
    if fault == 'wrong_dialog':
        acknowledged_photo['recipient'] = {**recipient, 'user_id': 44}
    history = {} if fault == 'missing' else {'photo-from-first-run':acknowledged_photo}
    if fault == 'duplicate':
        history['second-image'] = {**acknowledged_photo, 'body':{**acknowledged_photo['body'],'mid':'second-image'}}
    media_writes, forward_writes = [], []
    prompts = iter(['RESUME', '', 'cdn.fixture.ru', 'upload.fixture.ru', 'RESUME'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    monkeypatch.setattr(probe, '_pid', lambda: 5)

    async def no_wait(_):
        pass

    monkeypatch.setattr(probe.asyncio, 'sleep', no_wait)

    def serve(request):
        url = request.url
        if url.host != 'platform-api2.max.ru':
            assert 'authorization' not in request.headers
            kind = url.path.removeprefix('/')
            if request.method == 'POST':
                assert kind != 'image'
                return httpx.Response(200, json={})
            return httpx.Response(200, content=synthetic_media[kind], headers={'content-type':probe.MIME_TYPES[kind]})
        assert request.headers['authorization'] == 'synthetic-only-token'
        if url.path == '/me':
            return httpx.Response(200, json={'user_id':11,'is_bot':True,'username':probe.BOT_USERNAME})
        if url.path == '/uploads':
            kind = url.params['type']
            assert kind != 'image'
            return httpx.Response(200, json={'url':'https://upload.fixture.ru/' + kind,'token':'upload-token-'+kind})
        if url.path.startswith('/videos/'):
            assert url.path.endswith('message-token-video')
            return httpx.Response(200, json={'urls':{'mp4_360':'https://cdn.fixture.ru/video'}})
        if request.method == 'GET':
            if url.path == '/messages':
                assert url.params == httpx.QueryParams({'chat_id':7,'count':50})
                return httpx.Response(200, json={'messages':list(history.values())})
            return httpx.Response(200, json=history[url.path.rsplit('/',1)[1]])
        assert url.path == '/messages'
        data = json.loads(request.read())
        message = {'sender':sender,'recipient':recipient,
                   'body':{'text':data.get('text'),'mid':str(len(history)+1),'attachments':[]}}
        if 'link' in data:
            assert dict(url.params) == {'chat_id':'7'}
            source = data['link']['mid']
            assert source != 'photo-from-first-run'
            forward_writes.append(source)
            message['link'] = {'type':'forward','chat_id':7,'sender':sender,'message':history[source]['body']}
        elif 'attachments' in data:
            assert url.params['user_id'] == '33'
            kind = data['attachments'][0]['type']
            assert kind != 'image'
            media_writes.append(kind)
            message['body']['attachments'] = [
                {'type':kind,'payload':{'token':'message-token-'+kind,'url':'https://cdn.fixture.ru/'+kind}},
            ]
        else:
            assert url.params['user_id'] == '33'
            assert data['text'].endswith('восстановление проверки')
        history[message['body']['mid']] = message
        return httpx.Response(200, json={'message':message})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve), follow_redirects=False) as http:
        bot = probe.CommercialClient(http, 'synthetic-only-token', 33)
        if fault is not None:
            with pytest.raises(probe.ProbeError):
                await probe._commercial_run(path, 5, 33, bot, http, resume=True)
            assert not media_writes and not forward_writes
            return
        report = await probe._commercial_run(path, 5, 33, bot, http, resume=True)
        assert report['image'] == {'after_source_removal':True,'after_forward':'skipped'}
        assert report['audio'] == report['video'] == {'after_source_removal':True,'after_forward':True}
        assert media_writes == ['audio','video'] and len(forward_writes) == 2
        before = len(history)
        assert await probe._commercial_run(path, 5, 33, bot, http, resume=True) == report
        assert len(history) == before


@pytest.mark.parametrize('outcome', ['native', 'already_delivered', 'native_rejected', 'ambiguous',
                                    'missing_original', 'download_rejected', 'wrong_forward_source'])
async def test_finish_old_http_400_session_without_new_media(tmp_path, monkeypatch, synthetic_media, capsys, outcome):
    path = tmp_path / 'session.json'
    run = 'a01b02c03d04'
    originals = {kind: 'original-' + kind for kind in probe.TYPES}
    if outcome == 'missing_original':
        originals.pop('video')
    probe._write(path, {'phase':'forwarding','admin':33,'bot_id':11,'run':run,'chat':7,
                       'original':originals,'forwarded':{},'skip_image_forward':True,
                       'pending':['forwarded','audio']})
    chat = {'chat_type':'dialog','chat_id':7,'user_id':33}
    sender = {'user_id':11}
    history = {mid: {'sender':sender,'recipient':chat,'body':{
        'mid':mid,'text':probe._synthetic_text(run, kind),'attachments':[
            {'type':kind,'payload':{'token':'token-'+kind,'url':'https://cdn.fixture.ru/original/'+kind}}]}}
        for kind, mid in originals.items()}
    writes, downloads, prompts = [], [], []

    def forward(kind, *, bodyless=False, legacy=False):
        link = {**history[originals[kind]]['body']}
        link['attachments'] = [{'type':kind,'payload':{'token':'forward-token-'+kind,
                                                      'url':'https://cdn.fixture.ru/forwarded/'+kind}}]
        if outcome == 'wrong_forward_source':
            link['text'] = 'another message'
        return {'sender':sender,'recipient':chat,'timestamp':456,
                'body':None if bodyless else {'mid':'forward-'+kind,'attachments':[],
                'text':probe._synthetic_text(run, kind, forward=True) if legacy else None},
                'link':{'type':'forward','chat_id':7,'sender':sender,'message':link}}

    if outcome == 'already_delivered':
        history['forward-audio'] = forward('audio', legacy=True)
    if outcome == 'ambiguous':
        session = probe._read(path)
        session['forward_format'] = 'chat_link'
        probe._save(path, session)

    def answer(prompt):
        if 'RESUME' in prompt:
            return 'RESUME'
        prompts.append(prompt)
        if 'Сверьте хосты' in prompt:
            return 'cdn.fixture.ru'
        assert outcome == 'native_rejected' and 'Избранном' in prompt
        return 'MP3 MP4'

    monkeypatch.setattr('builtins.input', answer)
    monkeypatch.setattr(probe, '_pid', lambda: 5)

    def no_fixtures(*args):
        pytest.fail('A finish-only session cannot create new media')

    monkeypatch.setattr(probe, 'fixtures', no_fixtures)

    async def no_wait(_):
        pass

    monkeypatch.setattr(probe.asyncio, 'sleep', no_wait)

    def serve(request):
        url = request.url
        if url.host != 'platform-api2.max.ru':
            assert request.method == 'GET' and url.host == 'cdn.fixture.ru'
            assert 'authorization' not in request.headers
            downloads.append(url.path)
            if outcome == 'download_rejected':
                return httpx.Response(400, text='SENSITIVE_URL')
            kind = url.path.split('/')[-1]
            return httpx.Response(200, content=synthetic_media[kind], headers={'content-type':probe.MIME_TYPES[kind]})
        if url.path == '/me':
            return httpx.Response(200, json={'user_id':11,'is_bot':True,'username':probe.BOT_USERNAME})
        if url.path.startswith('/videos/'):
            scope = 'forwarded' if 'forward-token' in url.path else 'original'
            return httpx.Response(200, json={'urls':{'mp4_360':f'https://cdn.fixture.ru/{scope}/video'}})
        if request.method == 'GET' and url.path == '/messages':
            assert dict(url.params) == {'chat_id':'7','count':'50'}
            return httpx.Response(200, json={'messages':list(history.values())})
        if request.method == 'GET' and url.path.startswith('/messages/'):
            return httpx.Response(200, json=history[url.path.rsplit('/',1)[1]])
        assert request.method == 'POST' and url.path == '/messages' and dict(url.params) == {'chat_id':'7'}
        data = json.loads(request.read())
        kind = data['link']['mid'].removeprefix('original-')
        assert data == {'notify':False,'link':{'type':'forward','mid':originals[kind]}}
        assert {f'/original/{kind}' for kind in probe.TYPES} <= set(downloads)
        writes.append(kind)
        if outcome == 'native_rejected' and kind == 'audio':
            return httpx.Response(400, json={'code':'proto.payload','message':'SENSITIVE_BODY'})
        message = forward(kind, bodyless=kind == 'video')
        history['forward-'+kind] = message
        return httpx.Response(200, json={'message':message})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        bot = probe.CommercialClient(http, 'synthetic-only-token', 33)
        errors = {'missing_original':'all_originals_required', 'ambiguous':'previous_write_uncertain',
                  'download_rejected':'max_http_400','wrong_forward_source':'unverified_forward_source'}
        if outcome in errors:
            with pytest.raises(probe.ProbeError, match=errors[outcome]) as caught:
                await probe._commercial_run(path, 5, 33, bot, http, finish=True)
            assert writes == (['image'] if outcome == 'wrong_forward_source' else [])
            if outcome == 'download_rejected':
                assert caught.value.details == {'stage':'download_original_image','method':'GET',
                                                'http_status':400,'api_code':'cdn_http_error'}
            return
        report = await probe._commercial_run(path, 5, 33, bot, http, finish=True)
        expected = {'image':True,'audio':True,'video':True}
        if outcome == 'native_rejected':
            expected.update(audio='verified_in_max_app_by_admin', video='verified_in_max_app_by_admin')
            assert writes == ['image','audio']
            captured = capsys.readouterr().out
            assert 'forward_audio' in captured and 'proto.payload' in captured and 'SENSITIVE_BODY' not in captured
        elif outcome == 'already_delivered':
            assert writes == ['image','video']
        else:
            assert writes == ['image','audio','video']
            assert '/forwarded/video' in downloads
        assert report == {kind:{'after_source_removal':True,'after_forward':result}
                          for kind, result in expected.items()}
        first = list(writes)
        assert await probe._commercial_run(path, 5, 33, bot, http, finish=True) == report
        assert writes == first
        assert len(prompts) == (2 if outcome == 'native_rejected' else 1)


@pytest.mark.parametrize('status,body,code', [
    (400, {'code':'access.denied','message':'do not print'}, 'access.denied'),
    (400, {'code':'sensitive.user.123456'}, 'unclassified_max_error'),
    (400, {'code':['proto.payload']}, 'unclassified_max_error'),
    (400, {'code':'proto.payload','message':'x'*(probe.ERROR_BYTES+1)}, 'unclassified_max_error'),
    (200, {'success':False,'code':'not.found'}, 'not.found'),
])
async def test_api_error_reports_only_fixed_fields(status, body, code):
    def respond(request):
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        bot = probe.CommercialClient(http, 'secret', 33)
        with pytest.raises(probe.HTTPFailure) as caught:
            await bot.forward(7, 'secret-original-id', 'image')
        assert caught.value.details == {'stage':'forward_image','method':'POST','http_status':status,'api_code':code}
