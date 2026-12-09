from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from max_web_attribution import DESTINATIONS, LABELS, MOSCOW, parse, report
from test_handlers import bot_started_event, call_handler, create_router, message_event, ready_context
from web_api.public_stats import PublicStats


@pytest.mark.parametrize('bad', [
    'site_yandex_paid--dm_paid_another', 'site_direct--ded-moroz--123', 'site_yandex_paid--ded-moroz?yclid=123',
    'site_unknown--ded-moroz', 'site_direct--general--', 'site_other--custom-order--bad', 'site_direct--general?other=x',
])
def test_site_payload_has_only_known_categories_and_destinations(bad):
    assert parse(bad) is None
    for source in LABELS:
        for destination in DESTINATIONS:
            parsed = parse(f'site_{source}--{destination}')
            assert (parsed.source, parsed.destination, parsed.yclid) == (source, destination, None)


@pytest.mark.parametrize('destination', ['ded-moroz', 'ded-moroz-family'])
async def test_paid_source_routes_to_exact_santa_service_and_preserves_legacy_source(credit_db, monkeypatch, destination):
    import ded_moroz_family
    import ded_moroz_sales

    personal = AsyncMock()
    family = AsyncMock()
    monkeypatch.setattr(ded_moroz_sales, 'offer', personal)
    monkeypatch.setattr(ded_moroz_family, 'entry', family)
    await credit_db.record_first_start(456, 'vk_music')
    router = create_router(admin_user_id=999)
    context = await ready_context()
    now = int(datetime.now(MOSCOW).timestamp() * 1000)
    event = bot_started_event(f'site_yandex_paid--{destination}--12345', timestamp=now)
    await call_handler(router, 'bot_started', event, context)
    user = await credit_db.get_user(456)
    assert user['source'] == 'vk_music' and user['yclid'] == '12345'
    assert user['first_start_source'] == 'unmarked'
    assert (family.await_count, personal.await_count) == ((1, 0) if destination.endswith('family') else (0, 1))
    # A replay or a launch without advertising consent must not duplicate history or erase a prior click ID.
    await call_handler(router, 'bot_started', event, context)
    await call_handler(router, 'bot_started', bot_started_event(f'site_yandex_paid--{destination}', timestamp=now + 1), context)
    assert (await credit_db.get_user(456))['yclid'] == '12345'
    snapshot = await report(credit_db.DATABASE_PATH, 999)
    assert snapshot['max']['yandex_paid']['returning_users'] == 1
    assert snapshot['max']['yandex_paid']['repeat_starts'] == 2


@pytest.mark.parametrize('destination,fragment', [
    ('postcards', 'открытк'), ('vision-board', 'карт'), ('photosessions', 'фотосесси'),
    ('photosessions-new-year', 'Вы выбрали стиль'), ('musical-postcards', 'Создаем музыкальную открытку'),
    ('songs', 'Создадим вашу личную песню'), ('animation', 'Оживление фотографий'),
    ('cartoons', 'Создаем короткий мультфильм'), ('multstudio', 'Эксклюзивный заказ'), ('custom-order', 'Эксклюзивный заказ'),
])
async def test_bot_started_reuses_the_existing_product_menu(credit_db, destination, fragment):
    event = bot_started_event(f'site_yandex_organic--{destination}')
    await call_handler(create_router(admin_user_id=999), 'bot_started', event, await ready_context())
    replies = '\n'.join(call.kwargs['text'] or '' for call in event.bot.send_message.await_args_list)
    assert fragment.casefold() in replies.casefold()
    assert (await credit_db.get_user(456))['first_start_source'] == 'site_yandex_organic'


async def test_funnel_reads_existing_aggregates_and_attributes_each_invoice_once(credit_db, tmp_path, monkeypatch):
    today = datetime.now(MOSCOW).date()
    first = datetime.combine(today - timedelta(days=1), datetime.min.time(), tzinfo=MOSCOW) + timedelta(hours=12)
    source_db = tmp_path / 'site_counts.sqlite3'
    stats = PublicStats(source_db)
    stats.initialize()
    stats.record(('ded-moroz', 'yandex_paid', 'ded_moroz_2026', '', 'open'))
    stats.record(('ded-moroz', 'yandex_paid', 'ded_moroz_2026', 'ded-moroz', 'max'))
    stats.record(('home', 'email', 'none', '', 'open'))
    monkeypatch.setenv('WISH_PUBLIC_STATS_DATABASE', str(source_db))
    original = source_db.read_bytes()

    async def launch(user, source, minute):
        when = first + timedelta(minutes=minute)
        await credit_db.record_first_start(user, f'site_{source}--ded-moroz', timestamp_ms=int(when.timestamp() * 1000))

    await launch(101, 'yandex_paid', 10)
    await launch(101, 'yandex_paid', 10)
    await launch(101, 'google_organic', 45)
    await credit_db.record_first_start(102, 'youtube', timestamp_ms=int(first.timestamp() * 1000))
    await launch(102, 'direct', 10)
    await launch(102, 'google_organic', 15)
    await launch(999, 'other', 10)

    def moment(minutes):
        return (first + timedelta(minutes=minutes)).isoformat()

    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        await db.executemany("""INSERT INTO payment_orders
            (order_id,user_id,credits,amount_kopecks,product_name,status,provider_payment_id,created_at,paid_at)
            VALUES (?,?,1,9900,'synthetic',?,?,?,?)""", [
            ('before-site', 101, 'paid', 'receipt-old', moment(5), moment(50)),
            ('site-paid', 101, 'paid', 'receipt-1', moment(15), moment(50)),
            ('site-search', 101, 'paid', 'receipt-2', moment(48), moment(50)),
            ('unpaid', 102, 'pending', None, moment(48), None),
            ('outside-window', 102, 'paid', 'receipt-future', moment(1600), moment(6500)),
            ('admin', 999, 'paid', 'receipt-admin', moment(20), moment(50)),
        ])
        await db.execute("""INSERT INTO ded_moroz_payments
            (order_id,user_id,amount_kopecks,product_name,package_id,status,provider_payment_id,created_at,paid_at)
            VALUES ('santa',102,149000,'synthetic','test','paid','receipt-santa',?,?)""", (moment(16), moment(50)))
        await db.commit()
    result = await report(credit_db.DATABASE_PATH, 999, today=today)
    assert source_db.read_bytes() == original
    assert result['site']['total']['opens'] == 2 and result['site']['other']['opens'] == 1
    assert result['site']['yandex_paid']['max_clicks'] == 1
    assert result['max']['total'] == {
        'new_users': 1, 'returning_users': 2, 'repeat_starts': 3, 'buyers': 2, 'purchases': 3, 'revenue': 168800,
    }
    assert result['max']['yandex_paid']['purchases'] == 1
    assert result['max']['google_organic']['purchases'] == 2
    assert (await credit_db.get_user(102))['first_start_source'] == 'youtube'
    event = message_event('/stats')
    await call_handler(create_router(admin_user_id=456), 'stats', event)
    admin_messages = '\n'.join(call.kwargs['text'] for call in event.bot.send_message.await_args_list)
    assert 'САЙТ → MAX' in admin_messages and 'Сайт — Яндекс Директ' in admin_messages
    visitor = message_event('/stats')
    await call_handler(create_router(admin_user_id=999), 'stats', visitor)
    visitor.bot.send_message.assert_not_awaited()
