from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from max_web_attribution import DESTINATIONS, LABELS, MOSCOW, PAID_LEDGERS, disable, install, parse, report, schema_ready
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

    async def invoice(order, buyer, created, receipt=None):
        async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
            await db.execute("""INSERT INTO payment_orders
                (order_id,user_id,credits,amount_kopecks,product_name,created_at)
                VALUES (?,?,1,9900,'synthetic',?)""", (order, buyer, moment(created)))
            if receipt:
                await db.execute("""UPDATE payment_orders SET status='paid',provider_payment_id=?,paid_at=?
                    WHERE order_id=?""", (receipt, moment(50 if created < 50 else 6500), order))
            await db.commit()

    def moment(minutes):
        return (first + timedelta(minutes=minutes)).isoformat()

    await invoice('before-site', 101, 5, 'receipt-old')
    await launch(101, 'yandex_paid', 10)
    await launch(101, 'yandex_paid', 10)
    await invoice('site-paid', 101, 15, 'receipt-1')
    await launch(101, 'google_organic', 45)
    await invoice('site-search', 101, 48, 'receipt-2')
    await credit_db.record_first_start(102, 'youtube', timestamp_ms=int(first.timestamp() * 1000))
    await launch(102, 'direct', 10)
    await launch(102, 'google_organic', 15)
    await launch(999, 'other', 10)

    await invoice('unpaid', 102, 48)
    await invoice('outside-window', 102, 1600, 'receipt-future')
    await invoice('admin', 999, 20, 'receipt-admin')
    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        await db.execute("""INSERT INTO ded_moroz_payments
            (order_id,user_id,amount_kopecks,product_name,package_id,created_at)
            VALUES ('santa',102,149000,'synthetic','test',?)""", (moment(16),))
        await db.execute("""UPDATE ded_moroz_payments SET status='paid',provider_payment_id='receipt-santa',paid_at=?
            WHERE order_id='santa'""", (moment(50),))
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


async def test_invoice_freezes_same_second_source_and_rejects_late_replayed_events(credit_db, monkeypatch):
    import max_web_attribution

    second = int(datetime.now(MOSCOW).timestamp()) - 1
    boundary = second * 1000 + 500
    monkeypatch.setattr(max_web_attribution, 'NOW_MS', str(boundary))
    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        await disable(db)
        await install(db)
        await install(db)
        assert await schema_ready(db)
        await db.commit()

    async def launch(source, ms):
        await credit_db.record_first_start(101, f'site_{source}--postcards', timestamp_ms=second * 1000 + ms)

    await launch('yandex_paid', 100)
    await launch('google_organic', 900)  # Known before the insert, timestamp is later than the invoice.
    await credit_db.create_payment_order('same-second', 101, 1, 9900, 'synthetic')
    await launch('other', 400)  # Delivered after the insert with a timestamp before it.
    await launch('direct', 600)
    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        await db.execute("""UPDATE payment_orders SET status='paid',provider_payment_id='receipt-same-second',paid_at=CURRENT_TIMESTAMP
            WHERE order_id='same-second'""")
        await db.commit()
    result = await report(credit_db.DATABASE_PATH, 999)
    assert result['max']['yandex_paid']['purchases'] == 1
    assert result['max']['total']['purchases'] == 1


async def test_all_native_ledgers_and_rollback_preserve_paid_rows(credit_db):
    await credit_db.record_first_start(101, 'site_direct--general')
    rows = (
        ('payment_orders', 'credit', 'credits', (1,)),
        ('photo_orders', 'photo', 'tariff', (590,)),
        ('audio_orders', 'song', 'audio_format,scenario,details,prompt,tags,title',
         ('gift', 'synthetic', 'synthetic', 'synthetic', 'synthetic', 'synthetic')),
        ('musical_orders', 'music', 'image_url,audio_url,tariff', ('', '', 'direct')),
        ('cartoon_orders', 'cartoon', 'theme,tariff', ('synthetic', 'short')),
        ('animation_orders', 'animation', 'tariff,quantity,package_id', ('one', 1, 'animation_one')),
        ('ded_moroz_payments', 'santa-one', 'package_id,variant', ('dm_one', 'single')),
        ('ded_moroz_payments', 'santa-family', 'package_id,variant,children_count', ('dm_family', 'family', 3)),
    )
    assert {row[0] for row in rows} == set(PAID_LEDGERS)
    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        for ledger, order, fields, values in rows:
            await db.execute(f"""INSERT INTO {ledger}(order_id,user_id,amount_kopecks,product_name,{fields})
                VALUES (?,101,9900,'synthetic',{','.join('?' for _ in values)})""", (order, *values))
            await db.execute(f"""UPDATE {ledger} SET status=?,provider_payment_id=?,paid_at=CURRENT_TIMESTAMP
                WHERE order_id=?""", ('completed' if ledger == 'cartoon_orders' else 'paid', order, order))
        # A duplicate in a different ledger with matching owner, price and source still counts once.
        await db.execute("""INSERT INTO ded_moroz_payments(order_id,user_id,amount_kopecks,product_name,package_id)
                            VALUES ('duplicate',101,9900,'synthetic','dm_one')""")
        await db.execute("""UPDATE ded_moroz_payments SET status='paid',provider_payment_id='credit',paid_at=CURRENT_TIMESTAMP
                            WHERE order_id='duplicate'""")
        await db.commit()
    data = (await report(credit_db.DATABASE_PATH, 999))['max']['total']
    assert data['purchases'] == 8 and data['revenue'] == 8 * 9900 and data['buyers'] == 1

    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        await disable(db)
        await disable(db)
        assert not await schema_ready(db)
        await db.commit()
    await credit_db.create_payment_order('after-rollback', 101, 1, 9900, 'synthetic')
    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        assert await (await db.execute("SELECT COUNT(*) FROM web_max_invoice_sources")).fetchone() == (9,)
        assert await (await db.execute("SELECT COUNT(*) FROM payment_orders WHERE status='paid'")).fetchone() == (1,)
    assert (await report(credit_db.DATABASE_PATH, 999))['max']['total'] == data


async def test_duplicates_from_outside_period_and_conflicting_payments_are_excluded(credit_db):
    await credit_db.record_first_start(101, 'site_direct--general')
    async with aiosqlite.connect(credit_db.DATABASE_PATH) as db:
        for order, price in (('outside', 9900), ('conflict', 9999)):
            await db.execute("""INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name)
                VALUES (?,101,1,?,'synthetic')""", (order, price))
            await db.execute("""UPDATE payment_orders SET status='paid',provider_payment_id=?,paid_at=CURRENT_TIMESTAMP
                WHERE order_id=?""", (order, order))
            await db.execute("""INSERT INTO ded_moroz_payments(order_id,user_id,amount_kopecks,product_name,package_id)
                VALUES (?,101,9900,'synthetic','test')""", ('duplicate-' + order,))
            await db.execute("""UPDATE ded_moroz_payments SET status='paid',provider_payment_id=?,
                paid_at=datetime('now',?) WHERE order_id=?""",
                             (order, '-31 days' if order == 'outside' else '+0 days', 'duplicate-' + order))
        await db.commit()
    result = await report(credit_db.DATABASE_PATH, 999)
    assert result['max']['total']['purchases'] == result['max']['total']['revenue'] == 0
