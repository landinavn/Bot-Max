import asyncio
from dataclasses import replace
from datetime import date
import sqlite3

import httpx
import pytest

from auth.email_sender import FakeEmailSender
from web_api.app import create_app
from web_api.public_stats import INGRESS, ORIGIN, PublicStats, create_collector, validate_event
from test_web_auth_api import client, env, login

HEADERS = {'Origin': ORIGIN, 'Sec-Fetch-Site': 'same-origin'}
OPEN = {'event': 'open', 'page': 'ded-moroz', 'source': 'yandex_paid', 'campaign': 'ded_moroz_2026', 'target': ''}
CLICK = {**OPEN, 'event': 'max', 'target': 'ded-moroz'}
REPORT = '/api/v1/admin/site-stats'


async def test_ingress_aggregates_concurrent_events_and_never_stores_request_details(tmp_path):
    path = tmp_path / 'counts.db'
    app = create_collector(path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=('203.0.113.42', 1234)), base_url=ORIGIN,
    ) as collector:
        incoming = {**HEADERS, 'Referer': ORIGIN + '/?yclid=12345678', 'User-Agent': 'synthetic-fingerprint',
                    'Cookie': 'synthetic=alice@example.test'}
        replies = await asyncio.gather(*(collector.post(INGRESS, headers=incoming, json=OPEN) for _ in range(12)))
        assert all(r.status_code == 204 and 'set-cookie' not in r.headers for r in replies)
        assert (await collector.post(INGRESS, headers=HEADERS, json=CLICK)).status_code == 204
        assert (await collector.get(INGRESS)).status_code == 405
        assert (await collector.post(INGRESS, json=OPEN)).status_code == 403
        assert (await collector.post(INGRESS, json=OPEN, headers={**HEADERS, 'Sec-Fetch-Site': 'cross-site'})).status_code == 403
        assert (await collector.post(INGRESS, json=OPEN, headers={**HEADERS, 'Origin': 'https://other.invalid'})).status_code == 403
        assert (await collector.post(INGRESS + '?yclid=12345678', json=OPEN, headers=HEADERS)).status_code == 400
        for payload in ({**OPEN, 'yclid': '12345678'}, {**OPEN, 'campaign': 'alice_12345678'},
                        {**OPEN, 'page': '/account/12345678'}, {**OPEN, 'source': 'yandex_organic'},
                        {**OPEN, 'page': ['ded-moroz']}, {**CLICK, 'target': 'personal-name'}):
            assert (await collector.post(INGRESS, json=payload, headers=HEADERS)).status_code == 400
        body_headers = {**HEADERS, 'Content-Type': 'application/json'}
        assert (await collector.post(INGRESS, content=b'x' * 257, headers=body_headers)).status_code == 413
        assert (await collector.post(INGRESS, content=b'{"event":"open","event":"max"}', headers=body_headers)).status_code == 400
        assert (await collector.post(INGRESS, content=b'abc', headers=HEADERS)).status_code == 415
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT event,count(*),sum(count) FROM public_counts GROUP BY event').fetchall() == [
            ('max', 1, 1), ('open', 1, 12),
        ]
    for value in (b'203.0.113.42', b'12345678', b'synthetic-fingerprint', b'alice@example.test'):
        assert value not in path.read_bytes()


def test_reports_use_moscow_periods_and_bounded_retention(tmp_path, monkeypatch):
    monkeypatch.setattr('web_api.public_stats.moscow_today', lambda: date(2026, 12, 7))
    store = PublicStats(tmp_path / 'counts.db')
    store.initialize()
    for event in (OPEN, CLICK, CLICK):
        store.record(validate_event(event))
    with sqlite3.connect(store.path) as db:
        db.execute("INSERT INTO public_counts VALUES ('2026-12-06','home','internal','none','','open',1)")
        db.execute("INSERT INTO public_counts VALUES ('2026-01-03','home','internal','none','','open',99)")
    result = store.report(date(2026, 12, 1), date(2026, 12, 7), 'week')
    assert result['total'] == {'opens': 2, 'max_clicks': 2, 'click_rate': 1}
    assert result['periods'] == [{'key': '2026-11-30', 'opens': 1, 'max_clicks': 0, 'click_rate': 0},
                                 {'key': '2026-12-07', 'opens': 1, 'max_clicks': 2, 'click_rate': 2}]
    for group, key in [('services','ded-moroz'), ('sources','yandex_paid'), ('campaigns','ded_moroz_2026')]:
        assert {'key': key, 'opens': 1, 'max_clicks': 2, 'click_rate': 2} in result[group]
    assert result['destinations'] == [{'key': 'ded-moroz', 'opens': 0, 'max_clicks': 2, 'click_rate': None}]
    assert store.report(date(2026, 12, 1), date(2026, 12, 7), 'month')['periods'][0]['key'] == '2026-12-01'
    assert store.report(date(2026, 12, 1), date(2026, 12, 1), 'day')['total']['click_rate'] is None
    store.prune()
    with sqlite3.connect(store.path) as db:
        assert not db.execute("SELECT 1 FROM public_counts WHERE day='2026-01-03'").fetchone()
    with pytest.raises(ValueError):
        store.report(date(2026, 1, 3), date(2026, 12, 7), 'day')


def test_initialization_refuses_existing_unrelated_db(tmp_path):
    path = tmp_path / 'existing.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE orders (id TEXT)')
    before = path.read_bytes()
    with pytest.raises(sqlite3.DatabaseError):
        PublicStats(path).initialize()
    assert path.read_bytes() == before


async def test_report_requires_named_signed_in_reader_with_commerce_off(env, tmp_path):
    settings, sender, clock, _app = env
    async with client(env) as initial:
        auth, _, _ = await login(initial, env, 'reader@example.test')
        actor = auth.json()['account']['id']
        token = initial.cookies.get(settings.session_cookie)
        assert (await initial.get(REPORT)).status_code == 404
    store = PublicStats(tmp_path / 'counts.db')
    store.initialize()
    store.record(validate_event(OPEN))
    with pytest.raises(ValueError):
        replace(settings, public_stats_database=settings.database, public_stats_readers=(actor,))
    configured = replace(settings, public_stats_database=store.path, public_stats_readers=(actor,))
    sender = FakeEmailSender()
    enabled = configured, sender, clock, create_app(configured, sender=sender, clock=clock)
    before = store.path.read_bytes()
    async with client(enabled) as operator, client(enabled) as other:
        assert (await other.get(REPORT)).status_code == 401
        await login(other, enabled, 'other@example.test')
        assert (await other.get(REPORT)).status_code == 404
        operator.cookies.set(settings.session_cookie, token, domain='app.wish-bot.ru')
        response = await operator.get(REPORT + '?period=month')
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        assert response.json()['total']['opens'] == 1
        for query in ('?period=day&period=week', '?unknown=1', '?start=2026-12-01&end=2000-01-01'):
            assert (await operator.get(REPORT + query)).status_code == 422
        assert (await operator.post(INGRESS, json=OPEN, headers=HEADERS)).status_code == 404
        assert (await operator.get('/api/v1/admin/commerce')).status_code == 404
    assert store.path.read_bytes() == before


async def test_owner_socket_report_accepts_local_host_and_reads_only(tmp_path):
    from web_api.public_stats_report import create_report

    store = PublicStats(tmp_path / 'counts.db')
    store.initialize()
    store.record(validate_event(OPEN))
    before = store.path.read_bytes()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_report(store.path)),
                                 base_url='http://127.0.0.1:4189') as report:
        response = await report.get('/?period=month')
        assert response.status_code == 200 and 'Дед Мороз' in response.text
        assert response.headers['cache-control'] == 'no-store'
        assert 'noindex' in response.headers['x-robots-tag']
        assert (await report.get('/', headers={'Host': 'app.wish-bot.ru'})).status_code == 403
        assert (await report.get('/', headers={'Sec-Fetch-Site': 'cross-site'})).status_code == 403
        assert (await report.get('/?period=day&period=week')).status_code == 400
        assert (await report.post('/')).status_code == 405
    assert store.path.read_bytes() == before
