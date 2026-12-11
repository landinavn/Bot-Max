"""Allowlisted commercial reporting over the existing payment and order ledgers."""

import csv
import asyncio
from io import StringIO
from typing import Annotated

from fastapi import APIRouter, Query, Request
from starlette.responses import Response

from payment_receipts.commerce_report import CommerceReportError, PERIODS, period, snapshot
from web_api.dependencies import current_account
from web_api.security import APIError


router = APIRouter(prefix='/api/v1/admin', tags=['Commercial reporting'])
async def administrator(request):
    account = await current_account(request, query_keys={'start', 'end'})
    if account.id not in request.app.state.settings.admin_accounts:
        raise APIError(404, 'not_found')
    return request.app.state.commerce.payment, account.id


Epoch = Annotated[int | None, Query(ge=0, le=4102444800)]


async def report_for(payment, owner, start, end):
    if payment.scope is not None:
        try:
            return await snapshot(payment.scope, *period(payment.scope, start, end))
        except CommerceReportError as error:
            raise APIError(error.status, error.code) from None
    from payment_receipts.guard import PaymentAuthorizationError
    from payment_receipts.registry import RegistryUnavailable

    if (start is not None or end is not None) and (start is None or end is None or not 0 < end - start <= PERIODS):
        raise APIError(422, 'invalid_report_period')
    try:
        return await payment.web.commercial_report(owner, start, end)
    except (PaymentAuthorizationError, RegistryUnavailable):
        raise APIError(503, 'payment_report_unavailable') from None


@router.get('/commerce')
async def overview(request: Request, start: Epoch = None, end: Epoch = None):
    from media_lifecycle_runtime import operator_summary

    payment, account = await administrator(request)
    report = await report_for(payment, account, start, end)
    return {**report, 'media_lifecycle': await asyncio.to_thread(operator_summary),
            'can_fulfill': account in request.app.state.settings.fulfillment_operators}


@router.get('/commerce.csv')
async def export(request: Request, start: Epoch = None, end: Epoch = None):
    payment, account = await administrator(request)
    report = await report_for(payment, account, start, end)
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=('channel', 'product', 'sales', 'amount_kopecks', 'buyers'))
    writer.writeheader()
    for entry in report['sales']:
        # Product values come from the trusted catalog or fixed legacy table map.
        writer.writerow(entry)
    return Response(content=output.getvalue(), media_type='text/csv',
                    headers={'Content-Disposition': 'attachment; filename="botmax-sales.csv"'})
