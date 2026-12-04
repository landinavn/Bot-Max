"""Actual local TLS handshakes + real maxapi transport. No MAX/provider calls."""
import asyncio
import json
import socket
import ssl
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp import web
import pytest
from maxapi.enums import UploadType
from maxapi.exceptions.max import MaxApiError
from maxapi.enums.http_method import HTTPMethod
from maxapi.types import InputMediaBuffer

import max_client


@pytest.fixture(scope='module')
def certificates(tmp_path_factory):
    root=tmp_path_factory.mktemp('synthetic-local-ca')
    def run(*args):
        subprocess.run(['openssl',*map(str,args)],cwd=root,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    run('req','-x509','-newkey','rsa:2048','-nodes','-keyout','ca.key','-out','ca.pem','-days','2','-subj','/CN=SyntheticSecurityTestCA')
    (root/'index').write_text('');(root/'serial').write_text('1000\n');(root/'newcerts').mkdir()
    for name,san in [('valid','IP:127.0.0.1,DNS:localhost'),('expired','IP:127.0.0.1'),('hostname','DNS:unrelated.invalid'),
                     ('api2','DNS:platform-api2.max.ru,DNS:upload.max-sdk.test')]:
        run('req','-new','-newkey','rsa:2048','-nodes','-keyout',name+'.key','-out',name+'.csr','-subj','/CN=synthetic-local-test')
        config=f'''[ ca ]
default_ca=local
[ local ]
database=index
serial=serial
new_certs_dir=newcerts
certificate=ca.pem
private_key=ca.key
default_md=sha256
policy=policy
unique_subject=no
[ policy ]
commonName=supplied
[ leaf ]
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName={san}
'''
        (root/'ca.cnf').write_text(config)
        dates=['-startdate','20000101000000Z','-enddate','20010101000000Z'] if name=='expired' else ['-days','2']
        run('ca','-batch','-notext','-config','ca.cnf','-extensions','leaf','-in',name+'.csr','-out',name+'.pem',*dates)
    return root


async def start_https(certificates, certificate, handler):
    app=web.Application();app.router.add_route('*','/{path:.*}',handler)
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificates/(certificate+'.pem'),certificates/(certificate+'.key'))
    runner=web.AppRunner(app,access_log=None);await runner.setup()
    site=web.TCPSite(runner,'127.0.0.1',0,ssl_context=context);await site.start()
    port=site._server.sockets[0].getsockname()[1]
    return runner,f'https://127.0.0.1:{port}'


async def test_connector_uses_system_context_and_never_sdk_extra_ca(monkeypatch):
    original=ssl.create_default_context
    called=[]
    def factory():
        called.append(True);return original()
    monkeypatch.setattr(max_client.ssl,'create_default_context',factory)
    connector=max_client.MaxAPIConnector()
    try:
        assert called==[True]
        assert isinstance(connector._ssl,ssl.SSLContext)
        assert connector._ssl.verify_mode==ssl.CERT_REQUIRED
        assert connector._ssl.check_hostname is True
        assert connector._ssl.cert_store_stats()['x509_ca']>0
    finally:await connector.close()


@pytest.mark.parametrize('certificate,trust_local_ca,accepted',[
    ('valid',True,True),('valid',False,False),('expired',True,False),('hostname',True,False)])
async def test_real_tls_valid_unknown_expired_and_wrong_hostname(certificates,monkeypatch,certificate,trust_local_ca,accepted):
    received=[]
    async def handler(request):
        received.append(request.path);return web.json_response({'ok':True})
    runner,url=await start_https(certificates,certificate,handler)
    original=ssl.create_default_context
    context=original(cafile=str(certificates/'ca.pem')) if trust_local_ca else original()
    monkeypatch.setattr(max_client.ssl,'create_default_context',lambda:context)
    connector=max_client.MaxAPIConnector()
    try:
        async with aiohttp.ClientSession(connector=connector) as session:
            if accepted:
                async with session.get(url) as response:assert await response.json()=={'ok':True}
            else:
                with pytest.raises(aiohttp.ClientConnectorCertificateError):await session.get(url)
        assert received==(['/'] if accepted else [])
        assert connector.closed
    finally:
        await connector.close();await runner.cleanup()


async def test_real_sdk_poll_messages_callbacks_send_edit_upload_download_and_results(certificates,monkeypatch):
    seen=[];base=None
    message={'recipient':{'chat_id':123,'chat_type':'dialog'},'timestamp':1,
             'body':{'mid':'synthetic-mid','seq':1,'text':'synthetic greeting'}}
    async def handler(request):
        seen.append((request.method,request.path))
        if request.path=='/updates':
            return web.json_response({'marker':42,'updates':[{'update_type':'message_created','message':message},
                {'update_type':'message_callback','callback':{'callback_id':'synthetic-callback'}}]})
        if request.path=='/messages' and request.method=='POST':return web.json_response({'message':message})
        if request.path=='/messages':return web.json_response({'success':True})
        if request.path=='/uploads':return web.json_response({'url':base+'/upload','token':'synthetic-upload-token'})
        if request.path=='/upload':
            await request.read();return web.json_response({'token':'synthetic-file-token','photos':{'1':{'token':'synthetic-image-token'}}})
        if request.path=='/attachment':return web.Response(body=b'synthetic attachment',content_type='application/octet-stream')
        return web.json_response({'success':True})
    runner,base=await start_https(certificates,'valid',handler)
    context=ssl.create_default_context(cafile=str(certificates/'ca.pem'))
    monkeypatch.setattr(max_client.ssl,'create_default_context',lambda:context)
    monkeypatch.setattr(max_client,'MAX_API_URL',base)
    try:
        async with max_client.create_max_bot('synthetic-token',auto_requests=False) as bot:
            updates=await bot.get_updates(timeout=1)
            assert {u['update_type'] for u in updates['updates']}=={'message_created','message_callback'}
            await bot.send_message(user_id=123,text='synthetic greeting')
            await bot.edit_message('synthetic-mid',text='synthetic revision')
            await bot.send_callback(callback_id='synthetic-callback',notification='synthetic acknowledgement')
            for kind in (UploadType.IMAGE,UploadType.FILE,UploadType.AUDIO,UploadType.VIDEO):
                uploaded=await bot.upload_media(InputMediaBuffer(buffer=b'synthetic-media-bytes',filename='synthetic',type=kind))
                assert uploaded.payload.token
                await bot.send_message(user_id=123,attachments=[uploaded])
            assert await bot.download_bytes(base+'/attachment')==b'synthetic attachment'
            session=bot.session;connector=bot.default_connection.kwargs['connector']
            assert session is not None and not session.closed
        assert session.closed and connector.closed
        assert seen.count(('POST','/upload'))==4 and ('GET','/updates') in seen
    finally:await runner.cleanup()


async def test_session_connector_close_on_failed_setup_and_cancel(monkeypatch):
    bot=Mock();bot.set_api_url.side_effect=ValueError('synthetic setup failure');bot.close_session=AsyncMock()
    factory=Mock(return_value=bot);monkeypatch.setattr(max_client,'Bot',factory)
    with pytest.raises(ValueError):
        async with max_client.create_max_bot('synthetic'):pass
    assert factory.call_args.kwargs['default_connection'].kwargs['connector'].closed
    bot.close_session.assert_awaited_once()
    bot.reset_mock();bot.set_api_url.side_effect=None
    with pytest.raises(asyncio.CancelledError):
        async with max_client.create_max_bot('synthetic'):raise asyncio.CancelledError()
    bot.close_session.assert_awaited_once()
    assert factory.call_args.kwargs['default_connection'].kwargs['connector'].closed


@pytest.mark.parametrize('certificate,trust_local_ca',[('valid',False),('expired',True),('hostname',True)])
@pytest.mark.parametrize('operation',['poll','upload','download'])
async def test_sdk_tls_failure_rejects_api_upload_and_download_without_fallback(certificates,monkeypatch,certificate,trust_local_ca,operation):
    from maxapi.exceptions.max import MaxConnection
    from maxapi.exceptions.download_file import DownloadFileError
    received=[]
    async def handler(request):
        received.append(request.path);return web.json_response({'success':True})
    runner,url=await start_https(certificates,certificate,handler)
    context=ssl.create_default_context(cafile=str(certificates/'ca.pem')) if trust_local_ca else ssl.create_default_context()
    monkeypatch.setattr(max_client.ssl,'create_default_context',lambda:context)
    monkeypatch.setattr(max_client,'MAX_API_URL',url)
    try:
        async with max_client.create_max_bot('synthetic-token',auto_requests=False) as bot:
            # Avoid SDK backoff delays in the local test. No production retry changes.
            bot.default_connection.max_retries=0
            if operation=='poll':
                with pytest.raises(MaxConnection):await bot.get_updates(timeout=1)
            elif operation=='upload':
                with pytest.raises(aiohttp.ClientConnectorCertificateError):
                    await bot.upload_file_buffer(filename='synthetic',url=url+'/upload',buffer=b'synthetic',type=UploadType.FILE)
            else:
                with pytest.raises((DownloadFileError,aiohttp.ClientConnectorCertificateError)):
                    await bot.download_bytes(url+'/attachment')
            connector=bot.default_connection.kwargs['connector']
        assert connector.closed and received==[]
    finally:await runner.cleanup()


async def test_max_connector_rejects_plain_http_before_any_connection():
    async with max_client.MaxAPIConnector() as connector:
        async with aiohttp.ClientSession(connector=connector) as session:
            with pytest.raises(aiohttp.ClientConnectionError,match='requires HTTPS'):
                await session.get('http://127.0.0.1:1/plain')


async def test_real_sdk_api2_origin_and_tls_for_provider_upload(certificates, monkeypatch):
    seen = []
    message = {'recipient': {'chat_id': 123, 'chat_type': 'dialog'}, 'timestamp': 1,
               'body': {'mid': 'synthetic-mid', 'seq': 1, 'text': 'synthetic'}}

    async def handler(request):
        seen.append((request.host, request.method, request.path))
        if request.path == '/me':
            return web.json_response({'user_id': 1, 'first_name': 'Synthetic', 'is_bot': True})
        if request.path == '/subscriptions':
            return web.json_response({'subscriptions': []})
        if request.path == '/updates':
            return web.json_response({'marker': 42, 'updates': []})
        if request.path == '/uploads':
            return web.json_response({'url': 'https://upload.max-sdk.test/upload', 'token': 'synthetic-upload'})
        if request.path == '/upload':
            await request.read()
            return web.json_response({'token': 'synthetic-file', 'photos': {'1': {'token': 'synthetic-image'}}})
        if request.query.get('user_id') == '99':
            return web.json_response({'code': 'access.denied'}, status=403)
        return web.json_response({'message': message})

    runner, local = await start_https(certificates, 'api2', handler)
    port = int(local.rsplit(':', 1)[1])

    async def local_resolve(connector, host, port_requested, traces=None):
        assert host in {'platform-api2.max.ru', 'upload.max-sdk.test'} and port_requested == 443
        return [{'hostname': host, 'host': '127.0.0.1', 'port': port, 'family': socket.AF_INET,
                 'proto': socket.IPPROTO_TCP, 'flags': 0}]

    monkeypatch.setattr(aiohttp.TCPConnector, '_resolve_host', local_resolve)
    monkeypatch.setenv('MAX_API_CA_FILE', str(certificates/'ca.pem'))
    try:
        async with max_client.create_max_bot('synthetic-token', auto_requests=False) as bot:
            assert bot.api_url == 'https://platform-api2.max.ru'
            assert (await bot.get_me()).user_id == 1
            assert not (await bot.get_subscriptions()).subscriptions
            assert (await bot.get_updates(timeout=1))['marker'] == 42
            await bot.send_message(user_id=123, text='synthetic')
            for kind in (UploadType.IMAGE, UploadType.AUDIO, UploadType.VIDEO, UploadType.FILE):
                attachment = await bot.upload_media(InputMediaBuffer(buffer=b'synthetic', filename='fixture', type=kind))
                assert attachment.payload.token
            with pytest.raises(MaxApiError) as error:
                await bot.send_message(user_id=99, text='synthetic denied')
            assert error.value.code == 403
        api = 'platform-api2.max.ru'
        assert seen[:4] == [(api, 'GET', '/me'), (api, 'GET', '/subscriptions'),
                            (api, 'GET', '/updates'), (api, 'POST', '/messages')]
        assert seen[4:-1] == [(api, 'POST', '/uploads'), ('upload.max-sdk.test', 'POST', '/upload')] * 4
        assert seen[-1] == (api, 'POST', '/messages')
    finally:
        await runner.cleanup()


def test_extra_max_ca_preserves_system_trust_and_verification(certificates, monkeypatch):
    system = set(ssl.create_default_context().get_ca_certs(binary_form=True))
    monkeypatch.setenv('MAX_API_CA_FILE', str(certificates/'ca.pem'))
    context = max_client.create_max_tls_context()
    augmented = set(context.get_ca_certs(binary_form=True))
    assert system < augmented
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_bad_explicit_max_ca_does_not_fall_back(tmp_path, monkeypatch):
    bad = tmp_path / 'bad.pem'
    bad.write_text('invalid certificate data')
    monkeypatch.setenv('MAX_API_CA_FILE', str(bad))
    with pytest.raises(ssl.SSLError):
        max_client.create_max_tls_context()
