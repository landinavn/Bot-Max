"""Общий HTTP-клиент MAX для сообщений, polling и загрузки файлов."""

import logging
import os
import ssl
from contextlib import asynccontextmanager
from functools import wraps

from aiohttp import TCPConnector, ClientConnectionError
from maxapi import Bot as SDKBot
from maxapi.client.default import DefaultConnectionProperties

from config import MAX_API_URL
from safe_logging import install_safe_logging


class Bot(SDKBot):
    """Apply the same visual layout to all product messages, including edits."""

    @wraps(SDKBot.send_message)
    async def send_message(self, *args, **kwargs):
        from keyboard_layout import layout_call
        args, kwargs = layout_call(args, kwargs, 3)
        return await super().send_message(*args, **kwargs)

    @wraps(SDKBot.edit_message)
    async def edit_message(self, *args, **kwargs):
        from keyboard_layout import layout_call
        args, kwargs = layout_call(args, kwargs, 2)
        return await super().edit_message(*args, **kwargs)


def create_max_tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    ca_file = os.environ.get("MAX_API_CA_FILE", "").strip()
    if ca_file:
        context.load_verify_locations(cafile=ca_file)
    return context


class MaxAPIConnector(TCPConnector):
    """Verified HTTPS for MAX API and the upload URLs returned by MAX."""

    def __init__(self) -> None:
        super().__init__(ssl=create_max_tls_context())

    async def connect(self, req, traces, timeout):
        # Also reject automatic HTTPS -> HTTP redirects from API/upload hosts.
        if req.url.scheme != 'https':
            raise ClientConnectionError('MAX transport requires HTTPS')
        return await super().connect(req, traces, timeout)


@asynccontextmanager
async def create_max_bot(token: str, *, auto_requests: bool = True):
    install_safe_logging()
    # Сессии ProxyAPI, S3 и Prodamus создаются отдельно с проверкой TLS.
    async with MaxAPIConnector() as connector:
        bot = Bot(
            token=token,
            auto_requests=auto_requests,
            default_connection=DefaultConnectionProperties(trust_env=True, connector=connector),
        )
        try:
            bot.set_api_url(MAX_API_URL)
            yield bot
        finally:
            await bot.close_session()


async def log_max_error(exc: Exception, logger) -> None:
    """Never inspect/log SDK raw bodies, headers, URLs, or exception messages."""
    from safe_logging import get_logger
    # Accept legacy callers passing a stdlib Logger as well.
    secure = get_logger(logger.name)
    status = getattr(exc, 'status_code', None)
    if type(status) is not int:
        status = getattr(exc, 'code', None)
    secure.event('request_failed', level=logging.ERROR, product='max', http_status=status, error=exc)


async def log_max_transport(stage, operation):
    """Record one normal SDK result without logging response data or retrying."""
    from safe_logging import get_logger

    logger = get_logger(__name__)
    try:
        result = await operation()
    except Exception as error:
        status = getattr(error, 'status', None)
        if type(status) is not int:
            status = getattr(error, 'code', None)
        logger.event('request_failed', level=logging.WARNING, product='max', stage=stage,
                     http_status=status, error=error)
        return None
    if result is None:
        logger.event('invalid_response', level=logging.WARNING, product='max', stage=stage)
    else:
        logger.event('completed', product='max', stage=stage)
    return result
