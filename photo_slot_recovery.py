"""One durable submission per paid photosession slot in commercial recovery."""

from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

import aiosqlite

_SLOT_KEY = ContextVar('photo_recovery_key', default=None)


def current_key():
    return _SLOT_KEY.get()


@contextmanager
def result_key(key):
    token = _SLOT_KEY.set(key)
    try:
        yield
    finally:
        _SLOT_KEY.reset(token)


async def claim(order_id, user_id, slot):
    import database
    from private_media import MediaAccessDenied

    key = f'vision-boards/{uuid4().hex}.png'
    async with aiosqlite.connect(database.DATABASE_PATH, timeout=30) as db:
        await db.execute('BEGIN IMMEDIATE')
        async with db.execute("SELECT tariff FROM photo_orders WHERE order_id=? AND user_id=? AND status='paid'",
                              (order_id, user_id)) as cursor:
            order = await cursor.fetchone()
        if not order or not 1 <= slot <= database.PHOTO_PACKAGE_SIZES[order[0]]:
            raise MediaAccessDenied('Paid photosession slot does not belong to this order')
        async with db.execute('SELECT image_url FROM photo_results WHERE order_id=? AND slot=?', (order_id, slot)) as cursor:
            result = await cursor.fetchone()
        if result:
            return False, result[0]
        async with db.execute('''INSERT INTO commercial_photo_slots(order_id, slot, object_key) VALUES (?,?,?)
                                 ON CONFLICT(order_id, slot) DO NOTHING''', (order_id, slot, key)) as cursor:
            created = cursor.rowcount == 1
        async with db.execute('SELECT object_key FROM commercial_photo_slots WHERE order_id=? AND slot=?',
                              (order_id, slot)) as cursor:
            saved_key, = await cursor.fetchone()
        await db.commit()
    return created, key if created else saved_key


async def generate_once(generator, order_id, user_id, slot, reference, prompt, **kwargs):
    from config import Config
    from legacy_media import locator, read_image
    from image_service import MAX_PHOTO_BYTES
    from private_media import MediaError, MediaUnavailable

    fresh, saved = await claim(order_id, user_id, slot)
    if fresh:
        with result_key(saved):
            return await generator(reference, prompt, **kwargs)
    if saved.startswith('vision-boards/'):
        url = locator(Config.from_env(), saved)
        try:
            await read_image(url, MAX_PHOTO_BYTES)
        except MediaError:
            raise MediaUnavailable('Кадр уже запускался. Новый платный запрос не отправлен. Обратитесь в поддержку.') from None
        return url
    return saved
