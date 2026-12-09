"""Exercise the shared HeyGen and rendering adapters without external requests."""

import json
from uuid import uuid4

from botocore.exceptions import ClientError
import httpx
import pytest
import respx

from config import Config
from ded_moroz import Settings, tagged_text
from ded_moroz_sales import MAX_SPEECH_SECONDS
from heygen import HeyGenAdapter
from private_media import PrivateMedia
from test_ded_moroz_render import ff
from test_web_account_data import client, error, login
from test_web_fulfillment import FIXTURE, ROOT, pay, scopes
from test_web_postcard_commerce import positive_terms
from test_web_service_orders import personal_data
from web.fixtures.account_server import make_preview
from web_api.commerce.ded_moroz_review import DedMorozReview
from web_api.commerce.max_ded_moroz import MaxDedMorozProvider, plan


class SpeechBucket:
    def __init__(self):
        self.objects = {}
        self.links = []

    def get_bucket_acl(self, *, Bucket):
        assert Bucket == 'synthetic-private'
        actor = {'Type': 'CanonicalUser', 'ID': 'owner'}
        return {'Owner': actor, 'Grants': [{'Grantee': actor}]}

    def get_bucket_policy(self, *, Bucket):
        return {'Policy': '{"Statement":[]}'}

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({'Error': {'Code': 'NoSuchKey'}}, 'HeadObject')
        return self.objects[Key]

    def put_object(self, *, Bucket, Key, Body, ContentType, Metadata, CacheControl, ContentDisposition):
        assert Bucket == 'synthetic-private' and ContentType == 'audio/mpeg' and CacheControl == 'private, no-store'
        self.objects[Key] = {'ContentLength': len(Body), 'ContentType': ContentType, 'Metadata': Metadata}

    def generate_presigned_url(self, action, *, Params, ExpiresIn, HttpMethod):
        assert action == 'get_object' and HttpMethod == 'GET' and ExpiresIn == 300 and Params['Key'] in self.objects
        link = 'https://private.example.test/' + Params['Key'] + '?X-Amz-Signature=synthetic'
        self.links.append(link)
        return link


def details(product):
    if product == 'ded_single':
        return {'children': [{'name': 'Маша','age':7,'facts':'любишь рисовать'}],
                'ded_achievement':'научилась плавать','ded_quality':'очень добрая','ded_task':'помогать маме'}
    return {'children': [{'name':'Маша','age':7,'facts':'любишь рисовать','gender':'девочка','wish':'ярких красок'},
                         {'name':'Лёша','age':8,'facts':'любишь плавать','gender':'мальчик','wish':'новых побед'}],
            'ded_common':'помогаете друг другу'}


@pytest.mark.parametrize('product,uncertain', [('ded_single', False), ('ded_family', False), ('ded_family', True)])
async def test_ded_moroz_pays_once_and_approves_exact_version(tmp_path, monkeypatch, product, uncertain):
    now = [1796385600]
    sample = (FIXTURE / 'test-tone.mp3').read_bytes()
    video = tmp_path / 'fixture.mp4'
    ff('-f','lavfi','-i','color=c=black:s=320x180:r=30:d=1.5','-c:v','libx264','-pix_fmt','yuv420p',video)
    music = tmp_path/'audio'
    music.mkdir()
    for name in ('ny_music.mp3','jingle_bells.mp3'):
        (music/name).write_bytes(sample)
    long_audio = tmp_path/'long.mp3'
    if product == 'ded_single':
        ff('-f','lavfi','-i','sine=frequency=440:duration=74','-c:a','libmp3lame',long_audio)
    spoken, rendered = [], []
    audio_short, audio_long = 'https://audio.example.test/short.mp3', 'https://audio.example.test/long.mp3'
    preview_url = 'https://video.example.test/greeting.mp4'
    voice = 'a' * 32

    def wire(request):
        if request.url.path == '/v3/models/audio/voices/' + voice:
            return httpx.Response(200, json={'data': {'voice_id': voice, 'status': 'ACTIVE', 'mode': 'instant'}})
        if request.url.path == '/v3/models/audio/tts':
            spoken.append(json.loads(request.content)['text'])
            return httpx.Response(200, json={'data': {'audio_url': audio_long if len(spoken) == 1 and product == 'ded_single' else audio_short}})
        if request.url.path == '/v3/videos':
            rendered.append(json.loads(request.content))
            if uncertain:
                raise httpx.ReadTimeout('synthetic unknown video submission')
            return httpx.Response(200, json={'data': {'video_id': 'synthetic-task'}})
        assert request.url.path == '/v3/videos/synthetic-task'
        return httpx.Response(200, json={'data': {'status': 'completed', 'video_url': preview_url}})

    async def verify_host(url):
        assert url in (audio_short, audio_long)

    monkeypatch.setattr('multstudio.assets.public_url', verify_host)
    config = Config('synthetic',tmp_path/'unused',private_media_enabled=True,private_media_storage_verified=True,
                    private_media_registry=tmp_path/'private-ded.sqlite3', private_media_bucket='synthetic-private',
                    private_media_principals=frozenset({'owner'}))
    bucket = SpeechBucket()
    provider = MaxDedMorozProvider(config, Settings(tmp_path,tmp_path,'synthetic',voice,'existing-avatar',
        speech_speed=1,echo_delay_ms=0,echo_decay=0,pitch_semitones=0), source_hosts=('private.example.test',),
        audio_hosts=('audio.example.test',),video_hosts=('video.example.test',),storage=PrivateMedia(config,client=bucket),
        client=HeyGenAdapter('synthetic',httpx.MockTransport(wire)))
    workspace = tmp_path / 'web'
    workspace.mkdir(mode=0o700)
    app = await make_preview(workspace, upload_enabled=True, clock=lambda:now[0])
    service = app.state.commerce.fulfillment
    service.ded = DedMorozReview(service, provider)
    assert MAX_SPEECH_SECONDS == 73
    with respx.mock(assert_all_called=False) as requests:
        requests.get(audio_short).respond(200,content=sample)
        requests.get(preview_url).respond(200,content=video.read_bytes())
        if long_audio.exists():
            requests.get(audio_long).respond(200,content=long_audio.read_bytes())
        async with client(app) as c, client(app) as other:
            _, headers = await login(c, app, 'empty@example.test')
            _, other_headers = await login(other, app, 'guest@example.test')
            await positive_terms(c, headers)
            await personal_data(c, headers)
            created = await c.post(ROOT,headers=headers,json={'idempotency_key':str(uuid4()),'product':product,
                'offer':product,'subject':'child','theme':'default'})
            assert created.status_code == 200, created.text
            data = created.json()
            assert data['ded_review'] and data['required_photos'] == int(product == 'ded_single')
            path = ROOT + '/' + data['id']
            review = path + '/ded-review'
            await scopes(c, headers, path)
            if product == 'ded_single':
                received = await c.post(path + '/photo/1',headers={**headers,'Content-Type':'image/webp'},
                                        content=(FIXTURE/'winter.webp').read_bytes())
                assert received.status_code == 200, received.text
            brief = details(product)
            result = await c.post(path + '/submit',headers=headers,json=brief)
            assert result.status_code == 200, result.text
            assert (await c.get(review)).json()['script'] and not spoken and not rendered
            checkout = await pay(c,headers,path)
            assert await service.tick()
            now[0] += 4
            assert await service.tick()
            take = (await c.get(review)).json()['takes'][0]
            assert take['state'] == 'speech_ready', take
            assert spoken == [tagged_text(plan(product, brief)['details'])] and not rendered
            error(await other.get(review + '/1/audio'), 404, 'not_found')
            preview = await c.get(review + '/1/audio',headers={'Range':'bytes=0-63'})
            assert preview.status_code == 206 and len(preview.content) == 64
            if product == 'ded_single':
                assert take['duration'] > 73
                error(await c.post(review + '/1/approve',headers=headers,json={'checksum':take['checksum']}),
                      409, 'ded_approval_unavailable')
                corrected = {**brief, 'ded_task':'читать'}
                assert (await c.post(review+'/1/revise',headers=headers,json=corrected)).status_code == 200
                assert (await c.post(review+'/1/revise',headers=headers,json=corrected)).status_code == 200
                now[0] += 4
                assert await service.tick()
                take = (await c.get(review)).json()['takes'][1]
                assert take['state'] == 'speech_ready' and take['duration'] < 73 and len(spoken) == 2
            approve = review + f"/{take['revision']}/approve"
            error(await other.post(approve,headers=other_headers,json={'checksum':take['checksum']}),404,'not_found')
            assert (await c.post(approve,headers=headers,json={'checksum':take['checksum']})).status_code == 200
            assert (await c.post(approve,headers=headers,json={'checksum':take['checksum']})).status_code == 200
            assert not rendered
            now[0] += 4
            assert await service.tick()
            now[0] += 4
            await service.tick()
            assert len(rendered) == 1 and rendered[0]['audio_url'] == bucket.links[0]
            current = (await c.get(path)).json()
            assert current['checkout']['id'] == checkout['id']
            if uncertain:
                assert current['slots'][0]['state'] == 'held'
                assert not await service.tick()
            else:
                assert current['stage'] == 'ready', current
                download = '/api/v1/account/works/' + current['slots'][0]['work'] + '/download'
                assert (await c.get(download)).headers['content-type'] == 'video/mp4'
                error(await other.get(download),404,'not_found')
                assert not await service.tick()
