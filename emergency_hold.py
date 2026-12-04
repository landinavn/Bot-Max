"""Keep payment confirmation and retained downloads available during a media incident."""

import asyncio
from contextvars import ContextVar
from io import BytesIO
import os
from pathlib import Path
import re

from safe_logging import get_logger

HOLD_MESSAGE = (
    'Новые заказы и создание временно приостановлены. Если заказ уже оплачен, '
    'повторно оплачивать его не нужно. Для помощи обратитесь в поддержку.'
)
PILOT_COMMAND = '/private_postcard_pilot'
_download = re.compile(r'private_media_download:[0-9a-f]{32}').fullmatch
_pilot_owner = ContextVar('emergency_postcard_owner', default=None)
logger = get_logger(__name__)


def held():
    # An unexpected setting must not silently reopen service.
    return os.environ.get('BOTMAX_EMERGENCY_HOLD', 'false').strip().lower() != 'false'


def require_operations_open():
    if held():
        from private_media import MediaUnavailable
        raise MediaUnavailable(HOLD_MESSAGE)


def require_generation_open():
    if held():
        from media_policy import current_policy
        from private_media import MediaUnavailable

        owner = _pilot_owner.get()
        policy = current_policy()
        if (owner is None or policy is None or policy.product != 'postcards'
                or policy.mode != 'private' or policy.owner_namespace != 'max'
                or policy.owner_id != owner):
            raise MediaUnavailable(HOLD_MESSAGE)
    else:
        from service_recovery import require_reviewed_generation
        require_reviewed_generation()


def pilot_ready(config, user_id):
    return (
        held() and os.environ.get('BOTMAX_EMERGENCY_POSTCARD_PILOT') == 'true'
        and type(user_id) is int and user_id > 0
        and user_id == config.admin_user_id == config.private_media_pilot_user_id
        and not config.private_media_enabled and not config.private_media_read_only
        and config.private_media_products == {'postcards'}
        and config.private_media_storage_verified
        and config.private_media_profile == 'yandex-v1'
        and config.private_media_yandex_controls_verified
        and config.private_media_bucket == 'wish-bot-private-media'
        and config.private_media_registry.is_absolute()
        and config.private_media_registry.is_file()
    )


def claim_attempt(marker):
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    directory = os.open(marker.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _fixture():
    from PIL import Image, ImageDraw

    image = Image.new('RGB', (480, 640), '#e8ecf1')
    draw = ImageDraw.Draw(image)
    draw.polygon([(240, 92), (70, 480), (410, 480)], fill='#276452')
    draw.rectangle((214, 480, 266, 555), fill='#936746')
    draw.ellipse((222, 130, 258, 166), fill='#e9af37')
    buffer = BytesIO()
    image.save(buffer, 'PNG')
    return buffer.getvalue()


async def run_postcard_pilot(bot, config, user_id):
    from image_service import generate_postcards
    from maxapi.utils.inline_keyboard import InlineKeyboardBuilder
    from media_policy import bind_operation, policy_scope
    from private_media import Access, MediaAccessDenied, MediaUnavailable, Owner
    from private_media import download_button, is_private, media_scope, store_bytes, upload_for_max

    if not pilot_ready(config, user_id):
        raise MediaAccessDenied('Private postcard pilot is disabled')
    registry = config.private_media_registry
    marker = registry.with_name(registry.name + '.postcard-pilot-attempt')
    await asyncio.to_thread(claim_attempt, marker)
    access = Access(Owner('max', str(user_id)))
    operation = 'emergency-postcard-pilot'
    with media_scope(access):
        policy = await bind_operation('postcards', user_id, operation)
        with policy_scope(policy):
            token = _pilot_owner.set(str(user_id))
            try:
                source = await asyncio.to_thread(store_bytes, config, _fixture(), 'image/png', purpose=operation)
                results = await generate_postcards(source, 'mode_ny', 'С Новым годом!')
                if len(results) != 1 or not is_private(results[0]):
                    raise MediaUnavailable('Private postcard pilot result unavailable')
            finally:
                _pilot_owner.reset(token)
        reference = results[0]
        attachment = await upload_for_max(bot, reference, access, kind='image', destination_user=user_id)
        keyboard = InlineKeyboardBuilder().row(download_button(text='Скачать', url=reference)).as_markup()
        sent = await bot.send_message(user_id=user_id, text='Синтетическая тестовая открытка готова.',
                                      attachments=[attachment, keyboard])
        if sent is None:
            raise MediaUnavailable('MAX did not confirm the pilot attachment')


class EmergencyHoldMiddleware:
    def __init__(self, config):
        self.config = config

    async def __call__(self, handler, event, data):
        if not held():
            return await handler(event, data)

        from maxapi.types import BotStarted, LinkButton, MessageCallback, MessageCreated

        callback = event.callback if isinstance(event, MessageCallback) else None
        payload = getattr(callback, 'payload', None)
        from legacy_media import DOWNLOAD, active
        if isinstance(payload, str) and (_download(payload) or (active() and payload.startswith(DOWNLOAD))):
            return await handler(event, data)
        from maxapi.utils.inline_keyboard import InlineKeyboardBuilder
        from audio_orders import SUPPORT_URL

        if callback is None and not isinstance(event, (MessageCreated, BotStarted)):
            return
        user_id = event.get_ids()[1]
        message = getattr(event, 'message', None)
        actor = callback.user if callback is not None else (
            getattr(event, 'user', None) or getattr(message, 'sender', None)
        )
        if type(user_id) is not int or user_id < 1 or getattr(actor, 'is_bot', False):
            return
        body = getattr(message, 'body', None)
        recipient = getattr(message, 'recipient', None)
        if (callback is None and isinstance(event, MessageCreated)
                and getattr(recipient, 'chat_type', None) == 'dialog'
                and getattr(body, 'text', None) == PILOT_COMMAND
                and not getattr(body, 'attachments', None) and pilot_ready(self.config, user_id)):
            try:
                await run_postcard_pilot(event.bot, self.config, user_id)
            except FileExistsError:
                await event.bot.send_message(user_id=user_id, text='Попытка пилота уже зарегистрирована. Повторный запуск заблокирован.')
            except Exception as error:
                logger.event('request_failed', product='image', error=error)
                await event.bot.send_message(user_id=user_id, text='Пилот остановлен. Проверьте сохранённый результат перед любым повтором.')
            return
        from max_client import log_max_transport
        stage = 'hold_bot_started' if isinstance(event, BotStarted) else ('hold_callback' if callback else 'hold_message')
        logger.event('started', product='max', stage=stage)
        if callback is not None:
            if await log_max_transport('hold_ack', lambda: event.ack(
                    notification='Создание и новые заказы временно приостановлены.')) is None:
                return
        keyboard = InlineKeyboardBuilder().row(LinkButton(text='Поддержка', url=SUPPORT_URL)).as_markup()
        if getattr(recipient, 'chat_type', None) in ('chat', 'channel'):
            return
        await log_max_transport('hold_notice', lambda: event.bot.send_message(
            user_id=user_id, text=HOLD_MESSAGE, attachments=[keyboard]))
