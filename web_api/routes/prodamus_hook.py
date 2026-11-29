"""Loopback only provider webhook. Browser Origin and CSRF do not authenticate it."""

import asyncio
import sqlite3

from fastapi import APIRouter, Request
from starlette.requests import ClientDisconnect

from accounts.errors import AccountStorageError, AccountStoreBusy
from payment_receipts.protocol import BODY_LIMIT, CONTENT_TYPES, InvalidNotification, InvalidSignature, parse_message
from payment_receipts.registry import RegistryUnavailable
from web_api.schemas import ErrorResponse, OKResponse
from web_api.security import APIError

router = APIRouter(prefix='/api/v1/hooks/prodamus', tags=['Mock Prodamus'])


@router.post(
    '/{merchant}', response_model=OKResponse,
    responses={
        200: {'description': 'Notification acknowledged, including a durable hold or conflict'},
        400: {'model': ErrorResponse, 'description': 'Invalid notification fields'},
        403: {'model': ErrorResponse, 'description': 'Invalid or missing Sign or unexpected form identity'},
        404: {'model': ErrorResponse, 'description': 'Unknown configured merchant'},
        413: {'model': ErrorResponse, 'description': 'Body exceeds 32 KiB'},
        415: {'model': ErrorResponse, 'description': 'Unsupported content type or encoding'},
        503: {'model': ErrorResponse, 'description': 'Receipt or settlement store unavailable'},
    },
    openapi_extra={'requestBody': {'required': True, 'content': {
        'application/json': {'schema': {'type': 'object'}},
        'application/x-www-form-urlencoded': {'schema': {'type': 'string'}},
    }}},
)
async def webhook(request: Request, merchant: str):
    payment = request.app.state.commerce.payment
    if merchant != payment.merchant.merchant:
        raise APIError(404, 'not_found')
    if request.query_params:
        raise APIError(400, 'invalid_payment_notice')
    types = request.headers.getlist('content-type')
    if len(types) != 1 or types[0].split(';', 1)[0].strip().lower() not in CONTENT_TYPES or request.headers.getlist('content-encoding'):
        raise APIError(415, 'unsupported_payment_content')
    signatures = request.headers.getlist('sign')
    if len(signatures) != 1:
        raise APIError(403, 'invalid_payment_signature')
    sizes = request.headers.getlist('content-length')
    if sizes:
        if len(sizes) != 1 or not sizes[0].isascii() or not sizes[0].isdigit() or len(sizes[0]) > 10:
            raise APIError(400, 'invalid_payment_notice')
        if int(sizes[0]) > BODY_LIMIT:
            raise APIError(413, 'body_too_large')
    body = bytearray()
    try:
        async with asyncio.timeout(10):
            async for part in request.stream():
                if len(body) + len(part) > BODY_LIMIT:
                    raise APIError(413, 'body_too_large')
                body.extend(part)
        if sizes and len(body) != int(sizes[0]):
            raise APIError(400, 'invalid_payment_notice')
        data = parse_message(body, types[0].split(';', 1)[0].strip().lower())
        await payment.receive_prodamus(data, signatures[0])
    except InvalidSignature:
        raise APIError(403, 'invalid_payment_signature') from None
    except (InvalidNotification, ClientDisconnect, TimeoutError):
        raise APIError(400, 'invalid_payment_notice') from None
    except (AccountStoreBusy, AccountStorageError, sqlite3.Error, RegistryUnavailable, OSError):
        raise APIError(503, 'receipt_store_unavailable') from None
    # Payform treats only HTTP 200 as delivered. Holds and conflicts are durable here.
    return {'status': 'ok'}
