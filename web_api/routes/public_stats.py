"""Read-only aggregate traffic report for explicitly configured site operators."""

from datetime import date, timedelta
import sqlite3
from typing import Literal

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from ..dependencies import current_account
from ..public_stats import PublicStats, moscow_today
from ..security import APIError

router = APIRouter(prefix='/api/v1/admin', tags=['Public site reporting'])


@router.get('/site-stats')
async def report(request: Request, start: date | None = None, end: date | None = None,
                 period: Literal['day', 'week', 'month'] = 'day'):
    account = await current_account(request, query_keys={'start', 'end', 'period'})
    settings = request.app.state.settings
    if account.id not in settings.public_stats_readers and account.id not in settings.admin_accounts:
        raise APIError(404, 'not_found')
    store = PublicStats(settings.public_stats_database)
    today = moscow_today()
    try:
        return await run_in_threadpool(store.report, start or today - timedelta(days=29), end or today, period)
    except ValueError:
        raise APIError(422, 'invalid_request') from None
    except sqlite3.Error:
        raise APIError(503, 'store_unavailable') from None
