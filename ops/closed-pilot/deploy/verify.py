"""Read-only pilot checks and delivery of the two synthetic fixtures."""

from contextlib import closing
import errno
from http.cookiejar import CookieJar
import json
from pathlib import Path
import socket
import sqlite3
import struct
import sys
import time
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, Request, build_opener


PILOT = Path('/srv/botmax-pilot')
AUTHORITY = PILOT / 'state/authority'
HOST_UI = 'http://127.0.0.1:4173'
HOOK = 'http://127.0.0.1:4287/prodamus/webhook'
CHANNELS = ('max', 'web')


def require(condition, message):
    if not condition:
        raise SystemExit(message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def opener():
    return build_opener(ProxyHandler({}), NoRedirect(), HTTPCookieProcessor(CookieJar()))


def http(client, url, expected, payload=None, headers=None):
    if payload is not None:
        headers = {'Content-Type': 'application/json', **(headers or {})}
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(url, data=data, headers=headers or {})
    try:
        response = client.open(request, timeout=12)
    except HTTPError as exc:
        response = exc
    with response:
        require(response.code == expected, f'{request.selector}: expected HTTP {expected}, received {response.code}')
        return response.read(64 * 1024)


def fixture(channel, expected, invalid=False):
    require(channel in CHANNELS, 'Unknown synthetic channel')
    path = AUTHORITY / f'fixture-{channel}.json'
    saved = json.loads(path.read_text())
    require(saved['body']['order_id'] == f'fixture-{channel}-receipt', 'Fixture receipt does not match')
    signature = '0' * 64 if invalid else saved['sign']
    result = http(opener(), HOOK, expected, saved['body'], {'Sign': signature})
    if expected == 200:
        require(result == b'OK', 'Webhook acknowledgement did not match')


def rows(path, query):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return db.execute(query).fetchall()


def state(max_state, web_state):
    expected = []
    for channel, status in zip(CHANNELS, (max_state, web_state)):
        if status != 'missing':
            expected.append((f'fixture-{channel}-receipt', channel, status))
    stored = rows(AUTHORITY / 'receipts.sqlite3', 'SELECT receipt,channel,state FROM receipts ORDER BY channel')
    require(stored == expected, 'Unexpected registry state')
    for role, status in zip(CHANNELS, (max_state, web_state)):
        path = PILOT / role / 'target.sqlite3'
        applied = int(status == 'settled')
        require(rows(path, 'SELECT count(*) FROM payment_target_events') == [(applied,)],
                f'Unexpected number of target commits for {role}')
        if role == 'max':
            require(rows(path, 'SELECT status,provider_payment_id FROM payment_orders') ==
                    [('paid', 'fixture-max-receipt') if applied else ('pending', None)],
                    'Unexpected state of the native order')
            require(rows(path, 'SELECT COALESCE(SUM(balance),0),COALESCE(SUM(total_purchases),0) FROM users') ==
                    [(3 * applied, applied)], 'Native payment was applied an unexpected number of times')
        else:
            require(rows(path, 'SELECT count(*),COALESCE(SUM(quantity),0) FROM entitlement_grants') ==
                    [(applied, 3 * applied)], 'Web grant was applied an unexpected number of times')


def peer(path, uid):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(1)
        sock.connect(path)
        _, owner, _ = struct.unpack('=iII', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        require(owner == uid, 'Unexpected payment socket owner')


def wait_peers(profile):
    raw = json.loads(Path(profile).read_text())
    endpoints = (raw['signer'], raw['max']['socket'], raw['web']['socket'])
    deadline = time.monotonic() + 15
    for endpoint in endpoints:
        while True:
            try:
                peer(endpoint['path'], endpoint['uid'])
                break
            except OSError:
                require(time.monotonic() < deadline, 'Payment role socket unavailable')
                time.sleep(.15)


def egress():
    # The caller first checks the namespace's links and routing tables.
    require({name for _, name in socket.if_nameindex()} == {'lo'}, 'Unexpected network device')
    for family, address in ((socket.AF_INET, ('192.0.2.1', 443)),
                            (socket.AF_INET6, ('2001:db8::1', 443))):
        try:
            with socket.socket(family) as sock:
                sock.settimeout(2)
                error = sock.connect_ex(address)
        except OSError as exc:
            error = exc.errno
        require(error in {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EAFNOSUPPORT, errno.EPERM, errno.EACCES},
                'An outbound connection was not rejected by local network isolation')


def cabinet():
    web = opener()
    page = http(web, HOST_UI + '/account', 200)
    require(b'<!doctype html>' in page.lower(), 'Cabinet HTML is missing')
    require(json.loads(http(web, HOST_UI + '/api/v1/health/ready', 200)) == {'status': 'ok'}, 'Cabinet is not ready')
    # A fresh synthetically authenticated browser proves the catalogue is closed.
    headers = {'Origin': HOST_UI}
    token = json.loads(http(web, HOST_UI + '/api/v1/auth/csrf', 200))
    headers['X-CSRF-Token'] = token['csrf_token']
    challenge = json.loads(http(web, HOST_UI + '/api/v1/auth/email/request', 200,
                                {'email': 'studio@example.test'}, headers))
    challenge_id = challenge['challenge_id']
    code = json.loads(http(web, HOST_UI + '/__account-test/inbox', 200, {'challenge_id': challenge_id}, headers))
    session = json.loads(http(web, HOST_UI + '/api/v1/auth/email/verify', 200,
                              {'challenge_id': challenge_id, 'code': code['code']}, headers))
    headers['X-CSRF-Token'] = session['csrf_token']
    catalogue = json.loads(http(web, HOST_UI + '/api/v1/commerce/packages', 200))
    require(catalogue['sales_open'] is False, 'Cabinet sales are enabled')
    http(web, HOST_UI + '/__account-test/payments/6b716204-5054-4798-bfcd-c4b99e3511a8', 404, {}, headers)


def main():
    operations = {
        'state': state, 'deliver': lambda channel, status: fixture(channel, int(status)),
        'bad-signature': lambda: fixture('max', 403, invalid=True),
        'wait-peers': wait_peers, 'egress': egress, 'cabinet': cabinet,
    }
    operations[sys.argv[1]](*sys.argv[2:])


if __name__ == '__main__':
    main()
