"""Synthetic restart rehearsal with the private-write flags off."""

from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import database

PHOTO = 'photo_rc113_fixture'
CARTOON = 'cartoon_rc113_fixture'
UNPAID = 'photo_rc113_unpaid'
SANTA = 'rc113-admin-fixture'
SOURCE = 'https://fixture.invalid/synthetic-photo.webp'
AVATAR = 'https://fixture.invalid/synthetic-avatar.webp'
USER = 456
ADMIN = 999

SNAPSHOT = {
    'photo_orders': 'order_id',
    'cartoon_orders': 'order_id',
    'payment_orders': 'order_id',
    'ded_moroz_orders': 'id',
    'users': 'user_id',
    'global_counters': 'event_name',
    'user_counters': 'user_id,event_name',
}


def saved_orders(path):
    with closing(sqlite3.connect(path)) as db:
        return {table: db.execute(f'SELECT * FROM {table} ORDER BY {key}').fetchall()
                for table, key in SNAPSHOT.items()}


async def seed_legacy_orders():
    await database.init_db()
    await database.add_credits(USER, 4)
    await database.create_photo_order(PHOTO, USER, 590)
    with closing(sqlite3.connect(database.DATABASE_PATH)) as db, db:
        db.execute('UPDATE photo_orders SET amount_kopecks=59000 WHERE order_id=?', (PHOTO,))
    await database.mark_photo_paid(PHOTO, 'TEST-legacy-photo')
    await database.update_photo_order(PHOTO, style='photo_style_ny', reference_url=SOURCE,
                                      user_notified=1, admin_notified=1)
    await database.create_cartoon_order(CARTOON, USER, 'theme_ny', 'short')
    await database.mark_cartoon_paid(CARTOON, 'TEST-legacy-cartoon')
    await database.update_cartoon_order(CARTOON, fsm_state='cartoon_manual_review',
        fsm_data=json.dumps({'cartoon_flow': 'short', 'cartoon_theme': 'theme_ny',
                             'chosen_avatar': AVATAR, 'cartoon_video_failed': True}), photo_notified=1)
    await database.finish_cartoon_order(CARTOON, USER, manual=True)
    await database.create_photo_order(UNPAID, USER, 590)
    await database.create_payment_order('max-rc113-unpaid', USER, 3, 19900, 'TEST-package')
    with closing(sqlite3.connect(database.DATABASE_PATH)) as db, db:
        db.execute("INSERT INTO ded_moroz_orders(id,user_id,details,status) VALUES (?,?,'{}','input')",
                   (SANTA, ADMIN))


async def run_restart_checks(path, registry, monkeypatch):
    import handlers
    from cartoon_orders import PaidCartoonWorker
    from config import Config
    from photo_orders import PaidPhotoWorker
    from test_handlers import callback_event, dispatch_callback, ready_context

    monkeypatch.setenv('PRIVATE_MEDIA_ENABLED', 'false')
    monkeypatch.setenv('PRIVATE_MEDIA_PRODUCTS', '')
    monkeypatch.setenv('PRIVATE_MEDIA_STORAGE_VERIFIED', 'false')
    monkeypatch.setenv('PRIVATE_MEDIA_REGISTRY', str(registry))
    config = Config.from_env()
    assert not (config.private_media_enabled or config.private_media_products or config.private_media_storage_verified)
    monkeypatch.setattr(handlers, 'generate_song', AsyncMock())
    frame = AsyncMock()
    bot = SimpleNamespace(send_message=AsyncMock())
    router = handlers.create_router(admin_user_id=ADMIN, photosession_generator=frame)

    previous = saved_orders(path)
    for _ in range(2):
        await database.init_db()
        await PaidPhotoWorker(bot, admin_user_id=ADMIN).process()
        await PaidCartoonWorker(bot).process()
    bot.send_message.assert_not_awaited()

    [paid] = await database.get_pending_photo_jobs()
    assert (paid['order_id'], paid['amount_kopecks'], paid['generation_status']) == (PHOTO, 59000, 'queued')
    assert (paid['style'], paid['reference_url']) == ('photo_style_ny', SOURCE)

    context = await ready_context()
    await dispatch_callback(router, callback_event('cartoon_resume:'+CARTOON), context)
    assert await context.get_state() == handlers.PosterStates.cartoon_manual_review
    assert (await context.get_data())['chosen_avatar'] == AVATAR
    context = await ready_context()
    await dispatch_callback(router, callback_event('photo_resume:'+PHOTO), context)
    assert (await context.get_data())['photo'] == {'url': SOURCE}
    frame.assert_not_awaited()
    handlers.generate_song.assert_not_awaited()
    assert saved_orders(path) == previous
    assert not registry.exists() and not registry.with_suffix('.sqlite3.required').exists()


async def test_legacy_rehearsal_survives_restart_without_private_creation(tmp_path, monkeypatch):
    source = tmp_path/'legacy.sqlite3'
    copy = tmp_path/'candidate.sqlite3'
    monkeypatch.setattr(database, 'DATABASE_PATH', source)
    await seed_legacy_orders()
    with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(copy)) as destination:
        original.backup(destination)
    monkeypatch.setattr(database, 'DATABASE_PATH', copy)
    await run_restart_checks(copy, tmp_path/'private.sqlite3', monkeypatch)
