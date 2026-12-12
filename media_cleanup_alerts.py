"""Send bounded, aggregate cleanup warnings to the configured MAX administrator."""

import asyncio
import os
import sqlite3
import time

from media_lifecycle_runtime import APPLY, _ledger, configured
from safe_logging import get_logger

SETTING = 'BOTMAX_MEDIA_ALERTS'
ALERT_INTERVAL = 6 * 3600
MAX_SNAPSHOT_AGE = 45 * 60
logger = get_logger(__name__)


def enabled(admin):
    return (type(admin) is int and admin > 0 and configured() and os.environ.get(APPLY) == 'true'
            and os.environ.get(SETTING) == 'true')


def claim(ledger, now):
    with ledger._write() as db:
        row = db.execute('''UPDATE managed_cleanup_alert SET last_alert=? WHERE singleton=1 AND enabled=1
            AND overdue>0 AND observed BETWEEN ? AND ? AND last_alert<=? RETURNING overdue''',
                         (now, now - MAX_SNAPSHOT_AGE, now, now - ALERT_INTERVAL)).fetchone()
        return row[0] if row else 0


async def notify_once(bot, admin, *, clock=time.time):
    if not enabled(admin):
        return False
    try:
        overdue = await asyncio.to_thread(claim, _ledger(), int(clock()))
        if not overdue:
            return False
        # When delivery is uncertain the claim prevents duplicate notifications in this interval.
        sent = await bot.send_message(user_id=admin, text=(
            f'Очистка медиа задерживается. Просрочено объектов: {overdue}. '
            'Проверьте сводку /stats и журнал планировщика.'))
        return sent is not None
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        logger.event('request_failed', stage='media_cleanup_alert', error=error)
        return False


async def run(bot, admin):
    while True:
        try:
            await notify_once(bot, admin)
        except Exception as error:
            logger.event('request_failed', stage='media_cleanup_alert', error=error)
        await asyncio.sleep(60)
