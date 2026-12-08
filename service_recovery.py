"""Restrict the reopened bot to reviewed private postcard and credit routes."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

from maxapi.types import BotStarted, CallbackButton, LinkButton, MessageCallback, MessageCreated, PhotoAttachmentPayload
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

from max_client import log_max_transport
from newyear_cards import CardGroup, TEMPLATES

CLASSIC = {
    'mode_ny': 'Классический Новый год',
    'mode_bday_young': 'День рождения',
    'mode_bday_old_elegant': 'День рождения · элегантная открытка',
    'mode_mother': 'Открытка для мамы',
}
BUY = frozenset({'buy_1', 'buy_3', 'buy_5', 'buy_15', 'buy_3_promo', 'buy_promo_149'})
HOME = frozenset({'open_main_menu', 'back_to_main'})
CARDS = frozenset({'cat_cards', 'back_to_cards', 'sub_ny', 'sub_bday', 'open_newyear_cards_section'})
PUBLIC_NOTICE = 'Эта услуга временно недоступна. Существующие оплаты и заказы сохранены.'
RESUME_SESSION = 'private_postcard_recovery'
_download = re.compile(r'private_media_download:[0-9a-f]{32}').fullmatch
_credit_order = re.compile(r'max-[1-9][0-9]*-[0-9a-f]{32}').fullmatch
_generation = ContextVar('reviewed_postcard_generation', default=None)


def enabled():
    from commercial_recovery import active
    return not active() and os.environ.get('BOTMAX_SELECTIVE_RECOVERY', 'false').strip().lower() != 'false'


def _https(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password
                and parsed.port in (None, 443) and not parsed.fragment):
            return parsed
    except ValueError:
        pass
    return None


def consent():
    url = os.environ.get('BOTMAX_POSTCARDS_CONSENT_URL', '')
    version = os.environ.get('BOTMAX_POSTCARDS_CONSENT_VERSION', '')
    parsed = _https(url)
    if parsed and not parsed.query and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', version):
        return version, url
    return None


def media_hosts():
    return frozenset(host.strip().lower() for host in os.environ.get('BOTMAX_POSTCARDS_MAX_MEDIA_HOSTS', '').split(',') if host.strip())


def ready(config):
    hosts = media_hosts()
    return (enabled() and os.environ.get('BOTMAX_RECOVERY_PRODUCTS') == 'postcards'
            and os.environ.get('BOTMAX_POSTCARDS_MAX_DELIVERY_VERIFIED') == 'true'
            and os.environ.get('BOTMAX_POSTCARDS_PROVIDER_APPROVED') == 'true'
            and bool(hosts) and all(re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}', host) for host in hosts)
            and consent() is not None
            and bool(config.image_api_key and config.image_model)
            and not config.private_media_enabled and not config.private_media_read_only
            and config.private_media_products == {'postcards'}
            and config.private_media_storage_verified and config.private_media_yandex_controls_verified
            and config.private_media_profile == 'yandex-v1'
            and config.private_media_bucket == 'wish-bot-private-media'
            and config.private_media_registry.is_absolute() and config.private_media_registry.is_file())


def customer_ready(config, user_id):
    return ready(config) and config.private_media_pilot_user_id in (None, user_id)


def require_invoice(function, key=None, user_id=None):
    if not enabled():
        return
    from config import Config
    from private_media import MediaUnavailable
    scenario = ((function == 'create_payment_link' and key is None)
                or (function in {'create_payment_order', 'credit_transport'}
                    and isinstance(key, str) and _credit_order(key)))
    if not scenario or not customer_ready(Config.from_env(), user_id):
        raise MediaUnavailable(PUBLIC_NOTICE)


def require_reviewed_generation():
    if enabled() and not generation_approved():
        from private_media import MediaUnavailable
        raise MediaUnavailable(PUBLIC_NOTICE)


def generation_approved():
    from media_policy import current_policy
    policy = current_policy()
    return (policy is not None and policy.product == 'postcards' and policy.mode == 'private'
            and _generation.get() == (policy.owner_id, policy.operation_id))


@contextmanager
def _allow_generation(user_id, operation):
    token = _generation.set((str(user_id), operation))
    try:
        yield
    finally:
        _generation.reset(token)


async def _reply(event, user_id, text, *, buttons=None, stage='recovery_notice'):
    attachments = [buttons.as_markup()] if buttons is not None else []
    return await log_max_transport(stage, lambda: event.bot.send_message(
        user_id=user_id, text=text, attachments=attachments))


async def _catalog(event, user_id):
    buttons = InlineKeyboardBuilder()
    for key, title in [*((key, scene.title) for key, scene in TEMPLATES.items()), *CLASSIC.items()]:
        buttons.row(CallbackButton(text=title, payload='resume_card:choose:' + key))
    buttons.row(CallbackButton(text='Мои открытки', payload='resume_card:saved'))
    buttons.row(CallbackButton(text='На главную', payload='back_to_main'))
    await _reply(event, user_id, 'Выберите сюжет для открытки с вашим фото.', buttons=buttons)


async def _saved(event, user_id):
    from postcard_recovery_db import saved
    from private_media import download_button, is_private
    items = list(dict.fromkeys(ref for ref in await saved(user_id) if is_private(ref)))
    keyboard = InlineKeyboardBuilder()
    for index, reference in enumerate(items, start=1):
        keyboard.row(download_button(text=f'Скачать открытку {index}', url=reference))
    await _reply(event, user_id, 'Сохранённые открытки' if items else 'Готовых открыток пока нет.',
                 buttons=keyboard if items else None)


def _accepted_photo(event):
    from image_service import validate_card_text
    body = event.message.body
    items = getattr(body, 'attachments', None) or []
    if len(items) != 1 or items[0].type != 'image' or not isinstance(items[0].payload, PhotoAttachmentPayload):
        raise ValueError('Expected exactly one MAX photo')
    url = items[0].payload.url
    parsed = _https(url)
    if not parsed or parsed.hostname not in media_hosts():
        raise ValueError('MAX media origin has not been approved')
    caption = (getattr(body, 'text', None) or '').strip() or None
    if caption:
        validate_card_text(caption)
    return url, caption


async def _create(event, context, config, user_id, session):
    import database
    import image_service
    from media_policy import bind_operation, policy_scope
    from postcard_recovery_db import claim, complete
    from private_media import Access, Owner, download_button, is_private, media_scope, retain_image_url, upload_for_max

    try:
        url, caption = _accepted_photo(event)
    except ValueError:
        await _reply(event, user_id, 'Отправьте одно своё фото как изображение. Текст, если нужен, добавьте к фото.')
        return
    operation, template = session['operation'], session['template']
    claimed_right = False
    if template in TEMPLATES:
        from install_newyear_references import ORIGINALS
        from newyear_cards import load_style_reference
        try:
            if not os.path.isabs(os.environ.get('NEWYEAR_CARD_REFERENCES_DIR', '')):
                raise ValueError
            style = await asyncio.to_thread(load_style_reference, template)
            if sha256(style).hexdigest() != ORIGINALS[template][1]:
                raise ValueError
            await asyncio.to_thread(image_service._validate_newyear_style_reference, style)
        except (OSError, ValueError, TypeError, image_service.UnsupportedPhotoFormatError):
            await _reply(event, user_id, 'Референс этого сюжета пока недоступен. Выберите другой сюжет.')
            return
    version, terms = consent()
    admin = config.admin_user_id == user_id
    access = Access(Owner('max', str(user_id)), order_id=operation)

    # A rejected MAX response leaves the credit, photo and provider untouched.
    if await _reply(event, user_id, 'Проверяю доступность создания открытки.', stage='postcard_progress') is None:
        return
    try:
        with media_scope(access):
            policy = await bind_operation('postcards', user_id, operation)
            if policy.mode != 'private':
                raise RuntimeError('No verified private postcard policy')
            if not await claim(operation, user_id, template, version, terms, admin=admin):
                await _reply(event, user_id, 'Открытка уже запущена, согласие отозвано или не хватает кредита. Проверьте /postcards_saved или /buy.')
                return
            claimed_right = not admin
            await context.clear()
            with policy_scope(policy), _allow_generation(user_id, operation):
                source = await retain_image_url(url)
                if not is_private(source):
                    raise RuntimeError('A retained private input is required')
                if template in TEMPLATES:
                    references = await image_service.generate_newyear_card(
                        (source,), template, CardGroup(1, 'adult_or_mixed'), card_text=caption)
                    counter = 'gen_newyear_card'
                else:
                    references = await image_service.generate_postcards(source, template, caption or 'С праздником!')
                    counter = 'gen_' + template.removeprefix('mode_')
            reference, = references
            if not is_private(reference):
                raise RuntimeError('A retained private result is required')
            if not await complete(operation, user_id, reference, counter, admin=admin):
                await _reply(event, user_id, 'Результат сохранён для сверки. Дополнительный заказ не нужен.')
                return
            if template in TEMPLATES:
                await database.record_newyear_card_activity(user_id, template, group=CardGroup(1, 'adult_or_mixed'))
            attachment = await log_max_transport('postcard_upload', lambda: upload_for_max(
                event.bot, reference, access, kind='image', destination_user=user_id))
            if attachment is None:
                return
            keyboard = InlineKeyboardBuilder().row(download_button(text='Скачать', url=reference))
            await log_max_transport('postcard_delivery', lambda: event.bot.send_message(
                user_id=user_id, text='Ваша открытка готова.', attachments=[attachment, keyboard.as_markup()]))
    except Exception as error:
        from entitlements.image_ipc import max_client, max_failure
        from safe_logging import get_logger

        log = get_logger(__name__)
        if claimed_right and (authority := max_client()) is not None:
            definitive = isinstance(error, (
                image_service.GenerationNotConfigured, image_service.ImageModerationError,
                image_service.UnsupportedPhotoFormatError,
            ))
            try:
                await max_failure(authority, user_id, 'recovery:' + operation, definitive=definitive)
            except Exception as reconciliation_error:
                log.event('request_failed', product='image', stage='postcard_credit_reconciliation',
                          error=reconciliation_error)
        log.event('request_failed', product='image', stage='postcard_reconciliation', error=error)
        await _reply(event, user_id, 'Создание остановлено. Проверьте /postcards_saved или обратитесь в поддержку. Повторный запуск не требуется.')


class ServiceRecoveryMiddleware:
    def __init__(self, config):
        self.config = config

    async def __call__(self, handler, event, data):
        if not enabled():
            return await handler(event, data)
        callback = event.callback if isinstance(event, MessageCallback) else None
        payload = getattr(callback, 'payload', None) or ''
        if isinstance(payload, str) and _download(payload):
            return await handler(event, data)
        if not isinstance(event, (BotStarted, MessageCreated, MessageCallback)):
            return
        user_id = event.get_ids()[1]
        message = getattr(event, 'message', None)
        actor = callback.user if callback is not None else getattr(event, 'user', None) or getattr(message, 'sender', None)
        if type(user_id) is not int or user_id < 1 or getattr(actor, 'is_bot', False):
            return
        if not isinstance(event, BotStarted) and getattr(getattr(message, 'recipient', None), 'chat_type', None) != 'dialog':
            return
        from audio_orders import SUPPORT_URL
        from handlers import main_keyboard, single_keyboard_attachments
        from postcard_recovery_db import accept, revoke

        context = data['_memory_context']
        session = (await context.get_data()).get(RESUME_SESSION) or {}
        text = (getattr(getattr(message, 'body', None), 'text', None) or '').strip()
        allowed = customer_ready(self.config, user_id)
        if allowed and (text == '/buy' or payload in BUY) and (
                callback is not None or not getattr(getattr(message, 'body', None), 'attachments', None)):
            return await handler(event, data)
        if callback is not None and not await log_max_transport('recovery_callback', lambda: event.ack(notification='Принято')):
            return
        if isinstance(event, BotStarted) or text.split(' ', 1)[0] in {'/start', '/cancel'} or payload in HOME:
            await context.clear()
            if await log_max_transport('recovery_menu', lambda: event.bot.send_message(
                    user_id=user_id, text='Выберите услугу. Доступность проверяется перед оформлением.',
                    attachments=[main_keyboard()])) is not None and allowed:
                from database import grant_free_trial
                await grant_free_trial(user_id)
            return
        if text == '/postcards_saved' or payload == 'resume_card:saved':
            await _saved(event, user_id)
            return
        if text == '/postcards_revoke':
            await revoke(user_id)
            await context.clear()
            await _reply(event, user_id, 'Согласие на новые действия с фото отозвано. Вопрос об удалении сохранённых материалов можно направить в поддержку.')
            return
        if allowed:
            if text == '/postcards' or payload in CARDS:
                await context.clear()
                await _catalog(event, user_id)
                return
            chosen = payload.removeprefix('resume_card:choose:')
            if payload.startswith('resume_card:choose:') and (chosen in TEMPLATES or chosen in CLASSIC):
                from database import record_newyear_card_activity
                operation = uuid4().hex
                if chosen in TEMPLATES:
                    await record_newyear_card_activity(user_id, chosen)
                await context.clear()
                await context.update_data(**{RESUME_SESSION: {'operation': operation, 'template': chosen}})
                version, url = consent()
                keyboard = InlineKeyboardBuilder().row(LinkButton(text='Читать согласие', url=url)).row(
                    CallbackButton(text='Согласен, мне 18+ и это моё фото', payload='resume_card:consent:' + operation))
                await _reply(event, user_id,
                    'Фото используется для этой открытки. Бот сохранит его в закрытом хранилище и передаст изображение в OpenAI для обработки. '
                    'Отправляйте только своё фото. Отозвать согласие можно командой /postcards_revoke.', buttons=keyboard)
                return
            if session.get('operation') and payload == 'resume_card:consent:' + session['operation']:
                version, url = consent()
                await accept(session['operation'], user_id, session['template'], version, url)
                await context.update_data(**{RESUME_SESSION: {**session, 'accepted': True}})
                await _reply(event, user_id, 'Отправьте одно своё фото. Поздравление можно добавить подписью к фото.')
                return
            if isinstance(event, MessageCreated) and session.get('accepted') and not text.startswith('/'):
                await _create(event, context, self.config, user_id, session)
                return
        keyboard = InlineKeyboardBuilder().row(LinkButton(text='Поддержка', url=SUPPORT_URL)).row(
            CallbackButton(text='На главную', payload='back_to_main'))
        await _reply(event, user_id, PUBLIC_NOTICE, buttons=keyboard)
