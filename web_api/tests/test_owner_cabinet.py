"""Owner profile exercises production factories and local AUTH with a synthetic TLS mailbox."""

from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
import re
import socket
import socketserver
import sqlite3
import ssl
import subprocess
from threading import Thread
import time
from uuid import uuid4

import httpx
import pytest

from privacy.documents import DocumentRegistry
from privacy.models import Permission
from privacy.repository import WorkingPrivacyRepository
from web_api.owner_cabinet import configured_cabinet, owner_app


ORIGIN = 'https://app.wish-bot.ru'
OWNER = 'owner@example.test'
GUEST = 'guest@example.test'


class MailHandler(socketserver.StreamRequestHandler):
    def setup(self):
        super().setup()
        self.request.settimeout(3)

    def handle(self):
        def reply(data):
            self.wfile.write(data + b'\r\n')

        reply(b'220 localhost isolated SMTP')
        lines = None
        while raw := self.rfile.readline():
            if lines is not None:
                if raw == b'.\r\n':
                    self.server.messages.append(BytesParser(policy=policy.default).parsebytes(b''.join(lines)))
                    lines = None
                    reply(b'250 Accepted')
                else:
                    lines.append(raw)
            elif raw.upper().startswith(b'EHLO'):
                reply(b'250 localhost')
            elif raw.startswith((b'mail FROM:', b'rcpt TO:')):
                reply(b'250 OK')
            elif raw == b'data\r\n':
                lines = []
                reply(b'354 Send')
            else:
                reply(b'500 Unsupported command')


@contextmanager
def mailbox(folder):
    certificate, key = folder / 'smtp.pem', folder / 'smtp.key'
    subprocess.run(('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost',
                    '-keyout', str(key), '-out', str(certificate)), check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    with socketserver.TCPServer(('127.0.0.1', 0), MailHandler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.messages = []
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server, certificate
        finally:
            server.shutdown()
            thread.join()


def configure(folder, setter, port, cert):
    folder.mkdir(mode=0o700)
    for name, value in {
        'WEB_API_DATABASE': folder / 'accounts.sqlite3',
        'WEB_PRIVACY_REGISTRY': folder / 'privacy.sqlite3',
        'WEB_API_AUTH_SECRET': 'a' * 64, 'WEB_PRIVACY_ENABLED': 'true', 'BOTMAX_OWNER_DATA_ROOT': folder,
        'BOTMAX_CLOSED_SMTP_RECIPIENTS': OWNER + ',' + GUEST, 'BOTMAX_CLOSED_ADMIN_EMAILS': OWNER,
        'SMTP_HOST': 'localhost', 'SMTP_PORT': port, 'SMTP_FROM_EMAIL': 'sender@example.test',
        'SMTP_TLS_MODE': 'tls', 'SSL_CERT_FILE': cert,
    }.items():
        setter(name, str(value))


def activate_test_documents(folder):
    repo = WorkingPrivacyRepository(folder / 'privacy.sqlite3')
    from hashlib import sha256
    content = 'Изолированная проверка точного текста рабочей редакции.'
    DocumentRegistry(repo).install_approved([
        (kind, 'owner-verification-1', 'ru', sha256(content.encode()).hexdigest(), content)
        for kind in Permission
    ], activate=True)


def last_code(server):
    return re.search(r'Ваш код для входа: (\d{6})', server.messages[-1].get_content())[1]


@pytest.mark.asyncio
async def test_real_owner_registration_sessions_permissions_and_no_commerce(tmp_path, monkeypatch):
    folder = tmp_path / 'data'
    monkeypatch.setattr(socket, 'getfqdn', lambda: 'client.example.test')
    with mailbox(tmp_path) as (smtp, cert):
        configure(folder, monkeypatch.setenv, smtp.server_address[1], cert)
        await configured_cabinet().prepare()
        pending = owner_app()
        with pytest.raises(ValueError, match='Activate'):
            async with pending.router.lifespan_context(pending):
                pass
        activate_test_documents(folder)
        app = owner_app()
        now = int(time.time()) - 300
        app.state.auth.clock = app.state.auth.repository.clock = lambda: now

        async def token(client):
            return {'Origin': ORIGIN, 'X-CSRF-Token': (await client.get('/api/v1/auth/csrf')).json()['csrf_token']}

        async def request(client, email):
            return await client.post('/api/v1/auth/email/request', json={'email': email}, headers=await token(client))

        async def login(client, email):
            challenge = await request(client, email)
            assert challenge.status_code == 200
            assert str(smtp.messages[-1]['To']) == email
            result = await client.post('/api/v1/auth/email/verify', headers=await token(client), json={
                'challenge_id': challenge.json()['challenge_id'], 'code': last_code(smtp),
            })
            assert result.status_code == 200, result.text
            assert 'HttpOnly' in result.headers['set-cookie'] and 'Secure' in result.headers['set-cookie']
            return result.json()['account']['id']

        def client(peer):
            return httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=app, client=(peer, 1)))

        async with (app.router.lifespan_context(app), client('203.0.113.1') as one,
                    client('203.0.113.2') as two, client('203.0.113.3') as guest):
            assert (await one.get('/api/v1/health/ready')).status_code == 200
            assert (await one.get('/api/v1/auth/privacy-notice')).json()['version'] == 'owner-verification-1'
            assert (await one.get('/api/v1/account/orders')).status_code == 401
            unknown = await request(one, 'other@example.test')
            assert unknown.status_code == 200 and not smtp.messages
            assert (await one.post('/api/v1/auth/email/verify', headers=await token(one), json={
                'challenge_id': unknown.json()['challenge_id'], 'code': '123456',
            })).status_code == 400
            owner_id = await login(one, OWNER)
            now += 60
            assert await login(two, OWNER) == owner_id
            guest_id = await login(guest, GUEST)
            assert owner_id != guest_id
            assert (await one.get('/api/v1/admin/owner-cabinet')).json() == {'accounts': 2, 'orders': 0, 'works': 0}
            assert (await guest.get('/api/v1/admin/owner-cabinet')).status_code == 404
            assert (await one.get('/api/v1/account/orders')).json()['items'] == []
            assert (await one.get('/api/v1/account/works')).json()['items'] == []
            assert (await one.get('/api/v1/account/entitlements')).json()['shared_images'] is None
            assert (await one.get('/api/v1/account/orders/' + str(uuid4()))).status_code == 404
            assert (await one.get('/api/v1/account/works/' + str(uuid4()) + '/content')).status_code == 404
            for path in ('/api/v1/commerce/packages', '/api/v1/account/image-balance', '/__account-test/inbox'):
                assert (await one.get(path)).status_code == 404
            assert (await one.get('/api/v1/account/max-link/status')).status_code == 503
            documents = (await one.get('/api/v1/account/privacy/documents')).json()['documents']
            document = next(item for item in documents if item['permission'] == 'marketing_messages')
            reference = {name: document[name] for name in ('id', 'version', 'sha256')}
            for action, destination in (('grant', 'decision'), ('revoke', 'withdraw')):
                challenge = await one.post('/api/v1/account/privacy/challenge', headers=await token(one), json={
                    'permission': 'marketing_messages', 'action': action, 'document': reference,
                })
                assert challenge.status_code == 200, challenge.text
                decision = await one.post('/api/v1/account/privacy/' + destination, headers=await token(one),
                                          json={'challenge': challenge.json()['challenge']})
                assert decision.status_code == 200 and decision.json()['receipt']['document']['version'] == reference['version']
            assert (await one.post('/api/v1/auth/logout', headers=await token(one), json={})).status_code == 200
            assert (await two.get('/api/v1/me')).status_code == 200
            now += 60
            assert await login(one, OWNER) == owner_id
            assert (await two.post('/api/v1/auth/logout-all', headers=await token(two), json={})).status_code == 200
            assert (await one.get('/api/v1/me')).status_code == 401
            assert (await two.get('/api/v1/me')).status_code == 401
            assert (await guest.get('/api/v1/me')).status_code == 200
            app.state.owner_cabinet.approved = frozenset({OWNER})
            assert (await guest.get('/api/v1/me')).status_code == 401
        with sqlite3.connect(folder / 'accounts.sqlite3') as db:
            assert db.execute('SELECT count(*) FROM auth_challenges WHERE email=?', ('other@example.test',)).fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM sqlite_schema WHERE name IN ('users','payment_orders')").fetchone() == (0,)


@pytest.mark.asyncio
async def test_separate_reader_only_gets_account_database(tmp_path, monkeypatch):
    folder = tmp_path / 'data'
    configure(folder, monkeypatch.setenv, 465, tmp_path / 'unused')
    await configured_cabinet().prepare()
    accounts, privacy = folder / 'accounts.sqlite3', folder / 'privacy.sqlite3'
    reader_group = folder.stat().st_gid
    if not reader_group:
        pytest.skip('Use a regular group for the isolated reader test')
    folder.chmod(0o710)
    accounts.chmod(0o640)
    with pytest.raises(ValueError, match='data directory'):
        configured_cabinet()
    monkeypatch.setenv('BOTMAX_OWNER_ACCOUNT_READER_GID', str(reader_group))
    with pytest.raises(ValueError, match='private subdirectory'):
        configured_cabinet()
    folder.chmod(0o700)
    assert configured_cabinet().settings.database == accounts
    privacy.chmod(0o640)
    with pytest.raises(ValueError, match='private Web-local'):
        configured_cabinet()
