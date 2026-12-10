"""Меню и FSM: режим → фото → мечта или готовый праздничный шаблон."""
from safe_logging import get_logger, correlation_scope
from private_media import download_button, is_private
from private_media import retain_image_url, retain_photo_payload
from private_media import song_context

import asyncio
import logging
import os
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlencode, urlsplit, parse_qsl, urlunsplit
from uuid import uuid4
from time import time_ns
from weakref import WeakValueDictionary

from maxapi import F, Router
from maxapi.context import MemoryContext
from maxapi.context.state_machine import State, StatesGroup
from maxapi.filters.command import Command, CommandStart
from maxapi.filters.middleware import BaseMiddleware
from maxapi.enums.parse_mode import ParseMode
from maxapi.enums.upload_type import UploadType
from maxapi.types import (
    BotStarted,
    CallbackButton,
    InputMedia,
    LinkButton,
    MessageCallback,
    MessageCreated,
    PhotoAttachmentPayload,
    AttachmentUpload,
)
from media_share import RETIRED_SHARE_TEXT, SHARE_TEXT, share_keyboard
from media_retention import observe_delivery
from media_lifecycle_runtime import mark_completed_context
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder
from result_navigation import result_keyboard as completed_keyboard, home_button
from newyear_card_flow import HOME_BUTTON as NEWYEAR_HOME_BUTTON
from newyear_card_flow import TEMPLATE_PAYLOAD, checkout_continuation, register_newyear_cards
from newyear_cards import OPEN_EVENT as OPEN_NEWYEAR_CARDS, TEMPLATES as NEWYEAR_CARD_TEMPLATES
from newyear_cards import report as newyear_cards_report

from config import Config, DEFAULT_BOT_LINK, validate_bot_link
from mothers_day import (TITLE as MOTHER_TITLE, MUSIC_TITLE as MOTHER_MUSIC_TITLE, DETAILS_PROMPT as MOTHER_DETAILS_PROMPT,
    CARTOON_DESCRIPTION as MOTHER_CARTOON_DESCRIPTION, BIRTHDAY_TITLE, BIRTHDAY_CARTOON_DESCRIPTION,
    MOTHER_LABELS, MOTHER_THEMES, MOTHER_MODES, MOTHER_SCENARIOS, mother_suffix, mother_title,
    mother_description, mother_event)
from personal_song import DETAILS_PROMPT as PERSONAL_SONG_DETAILS_PROMPT
import promo1111
import song_review
from video_service import build_video_prompt, generate_video_from_avatar, CARTOON_VIDEO_PROMPTS, create_video_task_with_retry as create_video_task, poll_video_task
from media_service import VIDEO_MERGE_POLICY, MUSICAL_VIDEO_POLICY, MUSICAL_VIDEO_WAIT_MESSAGE, merge_video_and_audio, create_musical_video, upload_video_for_max, upload_audio_for_max
from audio_service import create_audio_preview, song_audio_url, TEACHER_MUSIC_TAGS
from metrika_service import extract_yclid, send_offline_conversion

from database import (
    create_animation_order, get_animation_order, animation_orders_for_user, animation_first_price,
    get_photo_template_stats,
    queue_animation_photo, update_animation_order,
    get_active_promo,quote_repeat_price,get_promo_reservation,PromoReservedError,
    PHOTO_TARIFFS,PHOTO_PACKAGE_SIZES,get_photo_results,get_photo_package_balance,save_photo_result,
    create_photo_order, get_photo_order, update_photo_order, CARTOON_TARIFFS, create_cartoon_order, get_cartoon_order, latest_paid_cartoon, finish_cartoon_order, update_cartoon_order,
    get_musical_order, create_prepaid_musical_order, create_prepaid_musical_upsell,
    can_replace_paid_upsell_image, replace_paid_upsell_image, get_open_upsell_for_postcard, recent_open_musical_upsells,
    save_musical_draft, set_musical_inputs, update_musical_order,
    deduct_credit, get_user, grant_free_trial, get_global_stats, increment_generations,
    record_first_start, save_yclid, get_source_stats, get_stats_by_source, get_ad_source_counts, AD_SOURCE_LABELS,
    get_all_counters, increment_counter,
    get_advanced_stats, update_user_activity, mark_user_inactive, get_active_user_ids,
    is_promo_active, PromoUnavailableError, get_users_by_activity, start_broadcast_promo,
    get_users_for_reminder, get_audio_order, create_audio_order, find_gift_preview_order,
    update_audio_order, grant_audio_admin_access, request_audio_regeneration,
    check_song_promo, song_checkout_order, latest_gift_preview, claim_audio_order,
    save_pending_video, get_all_pending_videos, mark_video_completed, save_pending_video_result,
)
import black_friday as friday
from prodamus import PACKAGES, ProdamusPayments
from audio_service import generate_song, wait_for_song, wait_for_song_result, make_protected_preview, TEACHER_SCENARIO_TITLE, song_tracks, build_song_request, write_song_lyrics, validate_song_arguments, InvalidSongArguments, AudioNotConfigured, SongFailed
from audio_orders import PaidAudioWorker, SUPPORT_URL
from max_client import log_max_error
from video_delivery import send_video_share
from promo_service import send_repeat_offer
from photo_orders import deliver_photo_result
from studio_photosessions import (
    STUDIO_BIRTHDAY_TEMPLATE, STUDIO_BIRTHDAY_CALLBACK, STUDIO_BIRTHDAY_EXAMPLE,
    STUDIO_BIRTHDAY_GIRL_PROMPTS, BIRTHDAY_NUMBER_QUESTION, valid_birthday_number,
    birthday_prompts, is_studio_birthday_order, is_studio_birthday_selection,
)
from payment_recovery import (
    RECOVERY_NUMBER, RecoveryUnavailable, claim_photo_recovery,
    pending_recovery_notification, mark_recovery_notified,
)
from generation_fix_notice import (
    NOTICE_TEXT as GENERATION_FIX_TEXT, parse_audience as parse_fix_notice_audience,
    prepare_audience as prepare_fix_notice_audience, selected_counts as fix_notice_counts,
    pending_recipients as pending_fix_notice_recipients, claim_recipient as claim_fix_notice_recipient,
    finish_recipient as finish_fix_notice_recipient,
)
from image_service import (
    count_people_in_photo, create_cartoon_avatar_preview, CARTOON_IMAGE_PROMPTS,
    GenerationLimitError,
    ImageModerationError,
    GenerationNotConfigured,
    GenerationTimeoutError,
    UnsupportedPhotoFormatError,
    generate_vision_boards,
    generate_postcards, generate_newyear_card,
    generate_cartoon_avatar, generate_photosession_frame, NY_FAMILY_THREE_PROMPTS, NY_FAMILY_PHOTOSESSION_PROMPTS,
    NY_PHOTOSESSION_PROMPTS_BY_TARIFF,
    fix_text_with_ai,
    POSTCARD_PROMPTS,
    MAX_CARD_TEXT_LENGTH, MAX_THEME_INFO_LENGTH,
    upload_image_for_max,
)

logger = get_logger(__name__)


class UserActivityMiddleware(BaseMiddleware):
    async def __call__(self, handler, event_object, data):
        actor = None
        if isinstance(event_object, BotStarted):
            actor = event_object.user
        elif isinstance(event_object, MessageCallback):
            actor = event_object.callback.user
        elif isinstance(event_object, MessageCreated):
            actor = event_object.message.sender
        if actor is not None and not actor.is_bot:
            await update_user_activity(actor.user_id, timestamp_ms=event_object.timestamp)
        with correlation_scope():
            return await handler(event_object, data)


async def notify_payment_recovery(event, recovery):
    sent = await _reply(event,
        'Екатерина, приносим извинения: из-за технической ошибки бот не учёл вашу оплату.\n\n'
        '✅ Фотосессия за 590 ₽ восстановлена — вам доступны 3 фотографии без повторной оплаты.\n'
        '🎁 В подарок начислена 1 бесплатная генерация открытки.\n\n'
        'Нажмите «Продолжить фотосессию», чтобы выбрать сюжет и загрузить фото.',
        attachments=[navigation_keyboard((
            ('📸 Продолжить фотосессию', 'photo_resume:' + recovery['photo_order_id']),
            ('🎁 Создать открытку', 'cat_cards'),
        ))])
    if sent is None:
        raise RuntimeError('MAX не подтвердил уведомление о восстановлении заказа.')
    await mark_recovery_notified(recovery['user_id'])


class PaymentRecoveryNotificationMiddleware(BaseMiddleware):
    async def __call__(self, handler, event_object, data):
        if isinstance(event_object, (BotStarted, MessageCreated, MessageCallback)):
            message = getattr(event_object, 'message', None)
            if message is not None:
                chat_type = message.recipient.chat_type
                if getattr(chat_type, 'value', chat_type) != 'dialog':
                    return await handler(event_object, data)
            actor = (event_object.user if isinstance(event_object, BotStarted) else
                     event_object.callback.user if isinstance(event_object, MessageCallback) else
                     event_object.message.sender)
            if actor is not None and not actor.is_bot:
                recovery = await pending_recovery_notification(actor.user_id)
                if recovery:
                    try:
                        await notify_payment_recovery(event_object, recovery)
                    except Exception:
                        logger.exception('Не удалось уведомить о восстановлении заказа %s', RECOVERY_NUMBER)
        return await handler(event_object, data)


def max_error_status(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    for value in (getattr(exc, "code", None), getattr(exc, "status", None),
                  getattr(response, "status_code", None), getattr(response, "status", None)):
        if isinstance(value, int):
            return value
    return 403 if type(exc).__name__ == "Forbidden" else None

GENERATION_EVENTS = {
    "mode_vision": "gen_vision",
    "mode_ny": "gen_ny",
    "mode_ny_family": "gen_ny_family",
    "mode_bday_young": "gen_bday_young",
    "mode_bday_old": "gen_bday_old",
    "mode_8march": "gen_8march",
    "mode_goodmorning": "gen_goodmorning",
    "mode_modern_card": "gen_scrapbook",
    "mode_mother": "gen_mother",
    "mode_mother_bday": "gen_mother_bday",
    "mode_ny_cozy": "gen_ny_cozy",
    "mode_ny_fairytale": "gen_ny_fairytale",
    "mode_ny_elegant": "gen_ny_elegant",
    "mode_bday_old_elegant": "gen_bday_old_elegant",
    "mode_halloween": "gen_halloween",
    "mode_teacher": "gen_teacher",
    "mode_coach": "gen_coach",
}

COACH_DETAILS_PROMPT = 'Напишите имя тренера, лучший тренер по .... (например: «Иван, лучший тренер по футболу»).'
ROLE_CARD_FIELDS = {'mode_teacher': 'teacher_info', 'mode_coach': 'coach_info'}
ROLE_CARD_QUESTIONS = {
    'mode_teacher': 'Напишите имя учителя и его предмет (например: «Ирина Петровна, математика»).',
    'mode_coach': COACH_DETAILS_PROMPT,
}


def _recipient(event: MessageCreated | MessageCallback | BotStarted) -> dict[str, int]:
    if isinstance(event, BotStarted):
        return {"user_id": event.user.user_id}
    if event.message is None:
        raise RuntimeError("Не определён получатель сообщения.")
    if event.message.recipient.chat_type == "dialog":
        user_id = event.get_ids()[1]
        if user_id is None:
            raise RuntimeError("Не определён user_id получателя.")
        return {"user_id": user_id}
    chat_id = event.message.recipient.chat_id
    if chat_id is None:
        raise RuntimeError("Не определён chat_id группы.")
    return {"chat_id": chat_id}


def single_keyboard_attachments(attachments):
    """MAX accepts one inline keyboard; combine its rows without dropping media."""
    def kind(attachment):
        value = attachment.get('type') if isinstance(attachment, dict) else getattr(attachment, 'type', None)
        return getattr(value, 'value', value)

    if not attachments or sum(kind(item) == 'inline_keyboard' for item in attachments) < 2:
        return attachments
    combined = InlineKeyboardBuilder()
    result = []
    position = None
    for item in attachments:
        if kind(item) != 'inline_keyboard':
            result.append(item)
            continue
        if position is None:
            position = len(result)
            result.append(None)
        rows = item.get('payload', {}).get('buttons', []) if isinstance(item, dict) else item.payload.buttons
        for row in rows:
            if row:
                combined.row(*row)
    result[position] = combined.as_markup()
    return result


async def _reply(event: MessageCreated | MessageCallback | BotStarted, text=None, **kwargs):
    from private_media import client_text
    text = client_text(text)
    if event.bot is None:
        raise RuntimeError("Бот не привязан к событию.")
    if 'attachments' in kwargs:
        kwargs['attachments'] = single_keyboard_attachments(kwargs['attachments'])
    try:
        return await event.bot.send_message(**_recipient(event), text=text, **kwargs)
    except Exception as exc:
        await log_max_error(exc, logger)
        raise


IMAGE_MODERATION_MESSAGE = (
    "❌ К сожалению, ваше фото или описание не прошли проверку безопасности OpenAI. "
    "Пожалуйста, загрузите другое фото (без откровенной одежды) и измените текст. Кредит не списан!"
)


PosterGenerator = Callable[[str, str], Awaitable[list[str]]]
WELCOME_TEXT = (
    "Привет! Я создаю волшебные открытки и карты желаний с твоим лицом или лицом твоего близкого человека.\n\n"
    "✍️ На открытках ты можешь добавить любое пожелание и поздравление.\n\n"
    "🎨 Первая открытка с вашим фото — бесплатно!\n\n"
    "👇 Выбери, что хочешь создать:"
)
MAIN_SCREEN_IMAGE = 'NY_card.png'
DED_MOROZ_TEXT = '🎅 Поздравление от Деда Мороза уже в разработке! Скоро здесь можно будет заказать персональное видео с вашим ребёнком.'

BROADCAST_UPDATE_TEXT = (
    '✨ У нас много красивых новинок!\n\n'
    'Теперь твои фотографии могут стать частью особенного подарка ❤️\n\n'
    '🎵 Музыкальные открытки — твоя фотография, тёплые слова и персональная песня '
    'в одном готовом видео. Поздравление, которое хочется пересматривать!\n\n'
    '🎬 Мульт-открытки — преврати себя или близкого человека в мультгероя '
    'и создай яркое музыкальное поздравление.\n\n'
    '📸 Новые новогодние фотосессии — праздничные кадры с леденцом, уютная съёмка '
    'с кроликом, нежная «Мама + дочка» и эффектная «Женщина в красном». '
    'Загрузи фото и примерь новый образ!\n\n'
    'Прикрепили примеры, чтобы ты мог выбрать то, что понравится ✨\n\n'
    '👇 Нажми «🚀 Старт», чтобы открыть обновлённое меню и посмотреть все новинки.\n\n'
    'Спасибо, что ты с нами! ❤️'
)
BROADCAST_UPDATE_PHOTOS = (
    'Леденец.webp', 'кролик1.webp', 'мама+дочка.webp', 'Женщина в красном.png',
)
BROADCAST_UPDATE_VIDEOS = (
    ('cartoon_example.mp4', '🎬 Пример мульт-открытки. Нажми «🚀 Старт», чтобы выбрать свою историю!'),
    ('musical-card.mp4', '🎵 Пример музыкальной открытки. Нажми «🚀 Старт», чтобы создать своё поздравление!'),
)



MODE_BUTTONS = (
    ("🎄 Открытка: Новый год", "mode_ny"),
    ("👨‍👩‍👧‍👦 Семейный Новый год", "mode_ny_family"),
    ("🕯 Уютный Новый год", "mode_ny_cozy"),
    ("❄️ Зимняя сказка", "mode_ny_fairytale"),
    ("🥂 Элегантный Новый год", "mode_ny_elegant"),
    ("🖼 Карта желаний", "mode_vision"),
    ("🎂 День рождения (Молодым)", "mode_bday_young"),
    ("🎂 День рождения (Старшим)", "mode_bday_old"),
    ("🎂 День рождения 2 (Старшим)", "mode_bday_old_elegant"),
    ("🎃 Хэллоуин", "mode_halloween"),
    ("☀️ Открытка: С Добрым утром", "mode_goodmorning"),
    ("🎨 Скрапбукинг", "mode_modern_card"),
    (MOTHER_TITLE, "mode_mother"),
    ("👨‍🏫 Учителям", "mode_teacher"),
    ("🏆 Тренерам", "mode_coach"),
)


def postcard_retry_keyboard():
    return InlineKeyboardBuilder().row(
        CallbackButton(text="Повторить отправку / генерацию", payload="postcard_retry")
    ).as_markup()


PHOTO_GUIDANCE = (
    "📸 Отправьте четкое фото, где хорошо видно лицо (анфас, при дневном свете). "
    "Вы можете загрузить как одного человека, так и целую семью! "
    "Без темных очков и сильных теней — так нейросеть сохранит максимальное сходство!"
)


def photo_request(text: str) -> str:
    return text + "\n\n" + PHOTO_GUIDANCE


VIDEO_SONG_CUSTOM_TEXT_PROMPT = PERSONAL_SONG_DETAILS_PROMPT


CARD_TEXT_PROMPT = (
    "✍️ Отлично! Теперь напиши текст поздравления и имя (например: «С днём рождения, Аня! Будь счастлива!»).\n\n"
    "Этот текст появится на открытке.\n\n"
    "Вы можете использовать не только буквы, но и эмодзи (😊, 🎉, ❤️).\n\n"
    "💡 Примеры для вдохновения:\n"
    "• «С днём рождения, [Имя]! Желаю моря счастья, крепкого здоровья и исполнения самых заветных желаний!»\n"
    "• «С праздником, дорогая [Имя]! Пусть в жизни всегда будет место для чудес, а рядом — самые близкие люди.»\n"
    "• «С Новым годом, [Имя]! Пусть новый год принесёт только лучшее, а все мечты обязательно сбудутся!»\n\n"
    "Напиши свой текст (до 200 символов) или /cancel для отмены:"
)


CHANNEL_TEXT = (
    "✨ Понравилась твоя карта желаний?\n\n"
    "Присоединяйся к нашему каналу «Жизнь мечты | Как изменить свою жизнь». "
    "Там мы делимся вдохновением, секретами исполнения желаний и новыми шаблонами!"
)


def create_own_keyboard():
    return InlineKeyboardBuilder().row(CallbackButton(text="Создать свою", payload="open_main_menu")).as_markup()


PACKAGES_TEXT = (
    "💎 Доступные пакеты генераций:\n"
    "(Кредиты подходят для создания любых Карт желаний и Открыток. Они не сгорают!)\n"
    "\n"
    "• 1 генерация — 99 ₽\n"
    "• 3 генерации — 199 ₽\n"
    "• 5 генераций — 299 ₽\n"
    "• 15 генераций — 799 ₽\n"
    "\n"
    "👇 Выбери пакет для покупки:"
)
PAYMENT_PACKAGES_TEXT = PACKAGES_TEXT
NO_CREDITS_TEXT = "У вас закончились кредиты. Пожалуйста, выберите пакет для продолжения:"
EXAMPLES_DIR = Path(__file__).resolve().parent / "examples"
MUSICAL_EXAMPLE_FILE = 'musical-card.mp4'
RABBIT_EXAMPLE_FILE = r"кролик.png"
NEW_PHOTO_EXAMPLE_FILES = (
    r"Леденец.webp", r"кролик1.webp", r"мама+дочка.webp",
)
NEWYEAR_RESULT_EXAMPLE_FILES = (
    "newyear-card-results/grand_staircase.jpg",
    "newyear-card-results/stage_stars.jpg",
    "newyear-card-results/luxury_tree.jpg",
)
START_EXAMPLE_FILES = (
    r"i (1).webp",
    r"i (29).webp",
    r"i (28).webp",
    r"i (27).webp",
    *NEW_PHOTO_EXAMPLE_FILES,
    *NEWYEAR_RESULT_EXAMPLE_FILES,
)

MOM_DAUGHTER_EXAMPLE_FILE = r"Мама+дочка3.png"
MOM_DAUGHTER_FIVE_EXAMPLE_FILE = r"Мама+дочка5.png"
WOMAN_RED_EXAMPLE_FILE = r"Женщина в красном.png"
PHOTO_NY_STANDARD_EXAMPLE_FILES = (MOM_DAUGHTER_FIVE_EXAMPLE_FILE, WOMAN_RED_EXAMPLE_FILE)
PHOTO_TEMPLATE_EXAMPLE_FILES = {
    'birthday_girl': STUDIO_BIRTHDAY_EXAMPLE,
    'fam3': r'photo_fam_1.webp', 'fam4': r'photo_fam_2.webp', 'toddlers': r'photo_fam_3.webp',
    'mom_daughter': MOM_DAUGHTER_EXAMPLE_FILE, 'rabbit': RABBIT_EXAMPLE_FILE,
    'mom_daughter_5': MOM_DAUGHTER_FIVE_EXAMPLE_FILE, 'woman_red': WOMAN_RED_EXAMPLE_FILE,
}
PHOTO_MAIN_EXAMPLE_FILES = (
    r"photo_main_1.webp", r"photo_main_3.webp", MOM_DAUGHTER_EXAMPLE_FILE,
)
PHOTO_FAMILY_EXAMPLE_FILES = (
    r"photo_fam_3.webp", MOM_DAUGHTER_EXAMPLE_FILE, RABBIT_EXAMPLE_FILE,
)
PHOTO_NY_TARIFF_EXAMPLE_FILES = (r"photo_fam_3.webp", *NEW_PHOTO_EXAMPLE_FILES)

SONG_PROMO_EXPIRED_TEXT = 'К сожалению, 48 часов уже прошли. Вы можете приобрести песню по обычной цене 290 ₽.'

CATEGORY_BUTTONS = (
    ('🔮 Карты желаний', 'cat_vision'),
    ('🎁 Открытки', 'cat_cards'),
    ('🎵 Музыкальная открытка', 'cat_video'),
    ('🎬 Мульт-открытка', 'cat_cartoon'),
    ('✨ Оживление фотографий', 'cat_animate'),
    ('🎅 Поздравление Деда Мороза', 'cat_ded_moroz'),
    ('🎅 Поздравление для нескольких детей', 'cat_ded_moroz_family'),
    ('👑 Ручная работа', 'custom_order'),
    ('🎵 Аудиопесни', 'cat_audio'),
    ('📸 Нейрофотосессии', 'cat_photo'),
)

# Файлы, текст и кнопки каждого экрана. mode_* остаются текущими входами в FSM.
CATEGORY_MENUS = {
    "cat_vision": (
        (r"i (1).webp",),
        (
            "Привет! Здесь ты можешь создать вдохновляющую карту желаний с твоим лицом. \n"
            "Всё просто: добавь своё фото и напиши описание своей мечты. Нейросеть нарисует твоё "
            "будущее! ✨\n"
            "\n"
            "🎨 Первая карта — бесплатно!"
        ),
        (
            ("Создать", "mode_vision"),
            ("⬅️ Назад", "back_to_main"),
        ),
    ),
    "cat_cards": (
        (r"i (28).webp", r"i (22).webp", r"i (25).webp", r"i (29).webp", r"i (27).webp", r"i (21).webp",
         *NEWYEAR_RESULT_EXAMPLE_FILES),
        (
            "Привет! Я создаю волшебные открытки с твоим лицом или лицом близкого человека для любого "
            "праздника.\n"
            "✍️ На открытках ты можешь добавить любое пожелание и поздравление.\n"
            "\n"
            "🎨 Первая открытка — бесплатно!\n"
            "\n"
            "👇 Выбери, что хочешь создать:"
        ),
        (
            ("🎄 Новый год", "sub_ny"),
            ("🎂 День рождения", "sub_bday"),
            (MOTHER_TITLE, "mode_mother"),
            ("🎃 Хэллоуин", "sub_halloween"),
            ("☀️ Доброе утро", "sub_goodmorning"),
            ("👨‍🏫 Учителям", "mode_teacher"),
            ("🏆 Тренерам", "mode_coach"),
            ("⬅️ Назад", "back_to_main"),
        ),
    ),
    "sub_ny": (
        (r"i (28).webp", r"i (22).webp", r"i (23).webp", r"i (24).webp", r"i (25).webp",
         *NEWYEAR_RESULT_EXAMPLE_FILES),
        (
            "🎄 Новый год\n"
            "\n"
            "Выбери шаблон открытки:"
        ),
        (
            ("Классический НГ", "mode_ny"),
            ("Семейный НГ", "mode_ny_family"),
            ("Уютный НГ", "mode_ny_cozy"),
            ("Зимняя сказка", "mode_ny_fairytale"),
            ("Элегантный НГ", "mode_ny_elegant"),
            ("⬅️ Назад", "back_to_cards"),
        ),
    ),
    "sub_bday": (
        (r"i (29).webp", r"i (27).webp", r"i (21).webp"),
        (
            "🎂 День рождения\n"
            "\n"
            "Выбери шаблон открытки:"
        ),
        (
            ("ДР Молодым", "mode_bday_young"),
            ("ДР Старшим", "mode_bday_old"),
            ("ДР Старшим 2", "mode_bday_old_elegant"),
            ("Скрапбукинг", "mode_modern_card"),
            ("⬅️ Назад", "back_to_cards"),
        ),
    ),
    "sub_halloween": (
        (r"i (26).webp",),
        (
            "🎃 Хэллоуин\n"
            "\n"
            "Создай уютную праздничную открытку с твоим лицом!"
        ),
        (
            ("Создать Хэллоуин", "mode_halloween"),
            ("⬅️ Назад", "back_to_cards"),
        ),
    ),
    "sub_goodmorning": (
        (r"i (20).webp",),
        (
            "☀️ Доброе утро\n"
            "\n"
            "Создай открытку с тёплым утренним пожеланием!"
        ),
        (
            ("Создать Доброе утро", "mode_goodmorning"),
            ("⬅️ Назад", "back_to_cards"),
        ),
    ),
    "cat_photo": (
        PHOTO_MAIN_EXAMPLE_FILES,
        (
            "📸 Ура! Новогодняя фотосессия уже доступна! 🎄\n\n"
            "Мы вовсю готовим для вас потрясающие образы, и вы уже можете попробовать наши новинки.\n\n"
            "В тарифе «Попробовать» доступны пять вариантов семейных фотосессий:\n"
            "• Семейная 3+ чел\n"
            "• Семейная 4+ чел\n"
            "• Семейная с малышами\n"
            "• Мама + дочка\n"
            "• С кроликом (мама + сын)\n\n"
            "👇 Выбери стиль, который тебе интересен:"
        ),
        (
            ("🎄 Новогодняя", "photo_style_ny"),
            ("🏙 Студия", "photo_style_studio"),
            ("🌳 Прогулка", "photo_style_walk"),
            ("⬅️ Назад", "back_to_main"),
        ),
    ),
    "cat_meditation": (
        (),
        "🧘‍♀️ Медитации на исполнение желаний\n\n"
        "Этот раздел уже в разработке! Скоро вы сможете слушать аудио-медитации и настраиваться на исполнение мечт. Следите за обновлениями! 🚀",
        (("⬅️ Назад", "back_to_main"),),
    ),
    "cat_audio": (
        (),
        (
            "🎵 Музыкальная мастерская!\n\n"
            "Мы создаем персональные песни с вашим именем или поздравлением. Выберите формат:\n\n"
            "🔥 «Песня по фану» (159 ₽)\n"
            "2 варианта на выбор. Без превью — сразу после оплаты. "
            "Если не понравится — 1 бесплатная перегенерация (ещё 2 варианта). "
            "Идеально, чтобы удивить друга или коллегу.\n\n"
            "🎁 «Песня в подарок» (290 ₽)\n"
            "Полный трек 2–3 минуты + минусовка + текст. "
            "Сначала послушайте превью с защитой (10–15 сек), чтобы понять стиль. "
            "После оплаты — чистый звук без водяных знаков и звуковой метки. "
            "Если что-то не так — бесплатно перегенерируем."
        ),
        (
            ("🔥 Песня по фану (159 ₽)", "audio_tariff_fun"),
            ("🎁 Песня в подарок (290 ₽)", "audio_tariff_gift"),
            ("⬅️ Назад", "back_to_main"),
        ),
    ),
}


AUDIO_CLICK_EVENTS = {
    "audio_tariff_fun": "click_audio_fun",
    "audio_tariff_gift": "click_audio_gift",
}

AUDIO_FUN_SCENARIOS = {
    'audio_fun_boss': ('🎤 Начальник года', PERSONAL_SONG_DETAILS_PROMPT),
    'audio_fun_friend': ('💖 Лучшая подруга', PERSONAL_SONG_DETAILS_PROMPT),
    'audio_fun_cat': ('🐱 Гимн кота', PERSONAL_SONG_DETAILS_PROMPT),
    'audio_fun_student': ('🎓 Вечный студент', PERSONAL_SONG_DETAILS_PROMPT),
    'audio_fun_universal': ('⏰ Поздравление на бегу', PERSONAL_SONG_DETAILS_PROMPT),
    'audio_fun_meme': ('🌀 Абсурдный мем', PERSONAL_SONG_DETAILS_PROMPT),
    'audio_fun_ny': ('🎄 Новогодняя', PERSONAL_SONG_DETAILS_PROMPT),
    'audio_fun_mother': (MOTHER_TITLE, MOTHER_DETAILS_PROMPT),
    'audio_fun_mother_bday': (BIRTHDAY_TITLE, MOTHER_DETAILS_PROMPT),
}

AUDIO_FUN_MENU_TEXT = (
    "🔥 Выбери сценарий для песни (30-40 секунд, 2 варианта на выбор). "
    "Выберите жанр и голос, расскажите о герое и проверьте текст перед оплатой."
)

AUDIO_FUN_PAYMENT_TEXT = (
    "🎵 Ваша песня почти готова!\n\n"
    "Мы сгенерируем 2 варианта специально под ваш сценарий. Вы сможете выбрать лучший и скачать его в MP3.\n\n"
    "Что если не понравится? Мы бесплатно перегенерируем песню 1 раз — без вопросов и доплат. "
    "Просто нажмите «Не то, ещё раз» после прослушивания.\n\n"
    "159 ₽ — и через минуту у вас будет два трека на выбор."
)

AUDIO_FUN_SUCCESS_TEXT = (
    "🎧 Ваши треки готовы!\n\n"
    "Вариант 1: Трек 1 — (стиль)\n"
    "Вариант 2: Трек 2 — (стиль)\n\n"
    "Прослушайте оба и выберите лучший. Если ни один не подошёл — нажмите «Не то, ещё раз», "
    "и мы бесплатно сделаем ещё одну генерацию (2 новых варианта).\n\n"
    "Скачать понравившийся: нажмите на кнопку под треком."
)

AUDIO_GIFT_SUCCESS_TEXT = (
    "🎉 Ваша песня готова!\n\n"
    "Вот ваш полный трек: [ссылка на MP3]\n"
    "Минусовка: [ссылка]\n"
    "Текст песни: [ссылка]\n\n"
    "Если что-то пошло не так (файл не открывается, качество не устроило) — напишите в поддержку, "
    "мы перегенерируем бесплатно.\n\n"
    "Спасибо, что выбрали нас! Пусть подарок запомнится."
)

AUDIO_GIFT_TEXT = (
    "🎁 Песня в подарок — трек, который запомнится\n\n"
    "Полноценная песня 2–3 минуты с именем и деталями. После оплаты вы получите MP3, минусовку и текст. "
    "Сначала выберите жанр и голос, затем проверьте текст. Музыку создадим после оплаты. "
    "Если что-то пойдёт не так — бесплатно перегенерируем."
)

TEACHER_DETAILS_PROMPT = PERSONAL_SONG_DETAILS_PROMPT + '\nДля учителя или тренера можно добавить предмет или вид спорта.'

AUDIO_GIFT_SCENARIOS = {
    'gift_scen_bday': ('🎂 День рождения', PERSONAL_SONG_DETAILS_PROMPT),
    'gift_scen_anniv': ('💍 Годовщина / Свадьба', PERSONAL_SONG_DETAILS_PROMPT),
    'gift_scen_parents': ('👵 Для родителей', PERSONAL_SONG_DETAILS_PROMPT),
    'gift_scen_child': ('🧸 Для ребёнка', PERSONAL_SONG_DETAILS_PROMPT),
    'gift_scen_friend': ('🤝 Для друга / подруги', PERSONAL_SONG_DETAILS_PROMPT),
    'gift_scen_custom': ('🎯 Свой вариант', PERSONAL_SONG_DETAILS_PROMPT),
    'audio_gift_ny': ('🎄 Новогодняя', PERSONAL_SONG_DETAILS_PROMPT),
    "audio_gift_teacher": (TEACHER_SCENARIO_TITLE, TEACHER_DETAILS_PROMPT),
    "gift_scen_mother": (MOTHER_TITLE, MOTHER_DETAILS_PROMPT),
    "gift_scen_mother_bday": (BIRTHDAY_TITLE, MOTHER_DETAILS_PROMPT),
}

CATEGORY_MENUS['cat_audio']=((), '🎵 Создадим вашу личную песню!\n\nВыберите повод, затем жанр и голос. Расскажите, кому посвящена песня и что хотите передать. Мы покажем слова до оплаты.\n\nПосле проверки можно выбрать песню, музыкальную или мульт-открытку.', tuple((label,key) for key,(label,_) in AUDIO_GIFT_SCENARIOS.items())+(('🔥 Короткая песня — 159 ₽','audio_tariff_fun'),('🏠 Главный экран','back_to_main')))

AUDIO_GIFT_SCENARIO_TEXT = (
    "Для кого песня?\n\n"
    "🤱 День матери — персональная благодарность маме с её именем в припеве.\n"
    "🎂 День рождения — персональное поздравление.\n"
    "💍 Годовщина / Свадьба — ваша история любви.\n"
    "👵 Для родителей — воспоминания и благодарность.\n"
    "🧸 Для ребёнка — увлечения и мечты.\n"
    "🤝 Для друга / подруги — общие истории и шутки.\n"
    "🎯 Свой вариант — любой человек и повод.\n"
    "🎄 Новогодняя — семейные воспоминания и тёплые пожелания.\n"
    "👨‍🏫 Для тренера / учителя — энергичный гимн, мотивация и благодарность."
)



def gift_scenario_name(payload):
    return {'audio_gift_ny': 'ny', 'audio_gift_teacher': 'teacher'}.get(payload, payload.removeprefix('gift_scen_'))


def audio_scenario_key(scenario, audio_format):
    if audio_format == 'gift' and scenario in {'ny', 'teacher'}:
        return 'audio_gift_' + scenario
    return ('audio_fun_' if audio_format == 'fun' else 'gift_scen_') + str(scenario)


AUDIO_FUN_COUNTERS = {key: 'audio_scen_' + key.removeprefix('audio_fun_') for key in AUDIO_FUN_SCENARIOS}
AUDIO_FUN_COUNTERS['audio_fun_ny'] = 'audio_scen_ny_fun'
AUDIO_GIFT_COUNTERS = {key: 'audio_gift_' + gift_scenario_name(key) for key in AUDIO_GIFT_SCENARIOS}
AUDIO_GIFT_COUNTERS['audio_gift_ny'] = 'audio_scen_ny_gift'
AUDIO_GIFT_COUNTERS['audio_gift_teacher'] = 'audio_scen_teacher_gift'

VIDEO_SHORT_SCENARIOS = {**AUDIO_FUN_SCENARIOS, 'audio_video_teacher': (TEACHER_SCENARIO_TITLE, TEACHER_DETAILS_PROMPT)}
VIDEO_SONG_SCENARIOS = {**VIDEO_SHORT_SCENARIOS, **{key: value for key, value in AUDIO_GIFT_SCENARIOS.items() if key != 'audio_gift_teacher'}}
VIDEO_CARD_SCREENS = {'cat_cards', 'sub_ny', 'sub_bday', 'sub_halloween', 'sub_goodmorning'}
VIDEO_UPSELL_TEXT = (
    'Ваша открытка готова! 🎄\n\n'
    '✨ А хотите сделать её настоящим музыкальным подарком? Мы можем наложить на вашу открытку короткую персональную песню (30-40 секунд) и получится красивая музыкальная открытка, которую можно отправить в мессенджере.'
)



# Long-product metadata is retained only to fulfil previously paid orders.
CARTOON_PRODUCTS = {
    "cat_cartoon_mother": ("mother", 59000, MOTHER_CARTOON_DESCRIPTION, "5-10"),
    "cat_cartoon_mother_bday": ("mother_bday", 59000, BIRTHDAY_CARTOON_DESCRIPTION, "5-10"),
    'cat_cartoon': ('short', 39000, '🎬 Создаем короткий мультфильм с вашим лицом, длительность около 40 секунд. Выберите стиль:', '5-10'),
    'cat_cartoon_long': ('long', 129000, '🎬 Создаем полноценное мульт-поздравление с сюжетом! Выберите стиль:', '15-20'),
}
CARTOON_AVATAR_EVENTS = {'avatar_ok_1': 'avatar_ok_first', 'avatar_bad_1': 'avatar_bad_first',
                       'avatar_ok_2': 'avatar_ok_second', 'avatar_bad_2': 'avatar_bad_second'}
CARTOON_THEMES = {
    'theme_mother': '🤱 День матери',
    'theme_ny': '🎄 Новый год', 'theme_mother_bday': BIRTHDAY_TITLE, 'theme_bday': '🎂 День рождения',
    'theme_bday_kid': '👶 День рождения малыша', 'theme_valentine': '💖 14 февраля',
    'theme_feb23': '🛡️ 23 февраля', 'theme_mar8': '🌷 8 марта',
    'theme_father': '👨‍👧 День отца',
}
CARTOON_PHOTO_PROMPT = '📸 Отправьте четкое фото (анфас, хорошее освещение). Мы нарисуем вашего персонажа!'
CARTOON_SONG_PHRASE_PROMPT = PERSONAL_SONG_DETAILS_PROMPT
CARTOON_EXAMPLE_FILES = ('cartoon_example.mp4', 'cartoon_example1.mp4')

CARTOON_COMING_SOON = '🎬 Раздел «Мульт-открытка» уже совсем скоро заработает! Мы заканчиваем настройку оплаты, и в ближайшее время вы сможете создавать настоящие мультфильмы с вашим лицом. Следите за обновлениями! 🚀'
CARTOON_VIDEO_ERROR = (
    '😔 Произошла техническая ошибка при создании видео. Ваши аватар и песня сохранены. '
    'Пожалуйста, нажмите кнопку ниже, чтобы связаться с поддержкой — мы вручную создадим ваше видео!'
)
CARTOON_VIDEO_WAIT = '🎬 Запускаю магию! Генерация видео займет от 3 до 5 минут. Пожалуйста, не закрывайте чат.'




PHOTO_STYLES = {
    "photo_style_studio": "Студия",
    "photo_style_walk": "Прогулка",
    "photo_style_ny": "Новогодняя",
}
PHOTO_CLICK_EVENTS = {
    "photo_style_studio": "click_photo_studio",
    "photo_style_walk": "click_photo_walk",
    "photo_style_ny": "click_photo_ny",
    "photo_tariff_590": "click_tariff_590",
    "photo_tariff_990": "click_tariff_990",
    "photo_tariff_1490": "click_tariff_1490",
}
PHOTO_TARIFF_TEXT = (
    "Вы выбрали стиль: {style_name}.\n\n"
    "Теперь выберите тариф, который вам подходит:\n\n"
    "🔹 «Попробовать» — 490 ₽\n"
    "Вы получите 3 профессиональных фото в одном стиле. Отличный вариант, чтобы оценить качество!\n\n"
    "🔹 «Фотосессия» — 690 ₽\n"
    "Вы получите 5 фото в одном стиле. Полноценная мини-сессия для вашего портфолио или соцсетей.\n\n"
    "🔹 «Премиум» — 990 ₽\n"
    "7 фото (5 в одном стиле и 2 в другом). Снимки в максимальном разрешении 4K — готовы к печати "
    "в большом формате! Вы сможете загрузить два разных фото для разных образов."
)
PHOTO_TARIFF_BUTTONS = (
    ("Тариф «Попробовать» (490 ₽)", "photo_tariff_590"),
    ("Тариф «Фотосессия» (690 ₽)", "photo_tariff_990"),
    ("Тариф «Премиум» (990 ₽)", "photo_tariff_1490"),
    ("⬅️ Назад", "cat_photo"),
)
PHOTO_TARIFF_SOON_TEXT = (
    "🚀 Отличный выбор! Этот тариф скоро будет доступен. Мы уже заканчиваем настройку фотосессий, "
    "следите за обновлениями!"
)


PHOTO_NY_TRIAL_TEMPLATES = {
    "photo_temp_fam3": ("👨‍👩‍👧 Семейная (3 чел)", "fam3"),
    "photo_temp_fam4": ("👨‍👩‍👧‍👦 Семейная 3+ чел", "fam4"),
    "photo_temp_toddlers": ("👶 Семейная с малышами", "toddlers"),
    "photo_temp_mom_daughter": ("👩‍👧 Мама + дочка", "mom_daughter"),
    "photo_temp_rabbit": ("🐰 С кроликом", "rabbit"),
}
PHOTO_NY_STANDARD_TEMPLATES = {
    "photo_temp_mom_daughter_5": ("👩‍👧 Мама + дочка", "mom_daughter_5"),
    "photo_temp_woman_red": ("💃 Женщина в красном", "woman_red"),
}
PHOTO_NY_ALL_TEMPLATES = {**PHOTO_NY_TRIAL_TEMPLATES, **PHOTO_NY_STANDARD_TEMPLATES}
PHOTO_TRIAL_CHECKOUT_TEXT = (
    "Вы выбрали тариф «Попробовать» (3 фото) за 490 ₽.\n\n"
    "Для продолжения, пожалуйста, оплатите заказ по ссылке ниже. После оплаты обязательно вернитесь в бота!"
)


BROADCAST_EXAMPLE_FILES = (
    r"i (28).webp",
    r"i (25).webp",
    r"i (29).webp",
    r"i (26).webp",
)


def is_attachment_count_limit(exc: Exception) -> bool:
    if max_error_status(exc) not in {400, 413, 422}:
        return False
    details = str(getattr(exc, "raw", "") or exc).lower()
    return (
        any(word in details for word in ("attachment", "media", "вложен"))
        and any(word in details for word in ("too many", "too.many", "maximum", "max ", "limit", "не более", "количеств"))
    )


async def send_start_album(event, attachments) -> None:
    try:
        await _reply(event, text="Примеры работ:", attachments=attachments)
    except Exception as exc:
        if len(attachments) <= 10 or not is_attachment_count_limit(exc):
            raise
        logger.info("MAX отклонил число вложений; отправляю примеры альбомами по 10.")
        for offset in range(0, len(attachments), 10):
            await _reply(event, text="Примеры работ:", attachments=attachments[offset:offset + 10])


EXAMPLE_TEXT = (
    "📸 Можно создать карту желаний или открытку по шаблону: Новый год (личный или семейный), День рождения (молодым или старшим), уютный Новый год, Зимняя сказка, элегантный Новый год, День рождения 2 (Старшим), Хэллоуин, Доброе утро, Скрапбукинг.\n"
    "Ниже пример превращения фото в карту желаний — до и после.\n\n"
    "Промпт: «Машина тесла с бордовым салоном, я за рулем»"
)
HELP_TEXT = (
    "🆘 Помощь\n\nКак это работает:\n"
    "1. Выбираете шаблон (открытка или карта желаний).\n"
    "2. Загружаете четкое фото.\n"
    "3. Пишете текст поздравления (своими словами), а для карты желаний — описание мечты.\n"
    "4. Получаете готовый подарок примерно за 1 минуту!\n\n"
    "💎 Что такое кредиты (генерации):\n"
    "Это ваши попытки. Они НЕ сгорают! Купите пакет сейчас, а используйте, когда будет удобно "
    "(например, перед Новым годом).\n\n"
    "🔒 Конфиденциальность:\n"
    "Ваши фото используются для создания изображения и обрабатываются сервисом OpenAI. "
    "Готовая картинка сохраняется в облачном хранилище и приходит вам в MAX.\n\n"
    "💬 Остались вопросы? Нажмите «Связаться с поддержкой» ниже."
)
HELP_ANSWERS = {
    "help_payment": "Выберите пакет для оплаты.",
    "help_generation": (
        "Попробуйте отправить другое фото или повторите позже. "
        'Если ошибка повторяется, напишите в поддержку: '
        '<a href="https://max.ru/u/f9LHodD0cOL0i7XGM4uyyUo-bFy4nt4Hqc-XMNmvGygT83X2wUkr6O7DRXo">'
        'Связаться с поддержкой</a>'
    ),
    "help_support": (
        'Напишите нам: <a href="https://max.ru/u/f9LHodD0cOL0i7XGM4uyyUo-bFy4nt4Hqc-XMNmvGygT83X2wUkr6O7DRXo">'
        'Связаться с поддержкой</a>'
    ),
}


def help_keyboard():
    return (
        InlineKeyboardBuilder()
        .row(CallbackButton(text="Как оплатить?", payload="help_payment"))
        .row(CallbackButton(text="Не работает генерация", payload="help_generation"))
        .row(CallbackButton(text="Связаться с поддержкой", payload="help_support"))
        .row(CallbackButton(text="🔄 Главное меню", payload="open_main_menu"))
        .as_markup()
    )


PROMO_TEXT = (
    "🎁 Специальное предложение!\nЗабери 3 генерации за 149 ₽ (вместо 199 ₽).\n"
    "⏳ Цена действует 24 часа, но купленные генерации можно использовать в любое время и на любые картинки!\n\n"
    "🔥 Это предложение сейчас популярно — к нам присоединились более 60 человек!"
)


def packages_keyboard(*, promo: bool = False, promo1111_active: bool = False):
    builder = InlineKeyboardBuilder()
    if promo1111_active:
        builder.row(CallbackButton(text='🔥 Акция 11.11',payload='promo1111_menu'))
        for code,label in (('111','111 ₽ — 3 генерации (только изображения)'),
                           ('333','333 ₽ — 11 генераций (только изображения)'),
                           ('799','799 ₽ — 15 генераций + оживление фото в подарок')):
            builder.row(CallbackButton(text=label,payload='buy_promo_'+code))
    if promo:
        builder.row(CallbackButton(text="Купить 3 генерации за 149 ₽", payload="buy_3_promo"))
    for credits, label in ((1, "1 генерацию"), (3, "3 генерации"), (5, "5 генераций"), (15, "15 генераций")):
        builder.row(CallbackButton(text=f"Купить {label} — {friday.price(PACKAGES[credits][0]) // 100} ₽", payload=f"buy_{credits}"))
    return builder.as_markup()


async def purchase_keyboard(user_id: int | None):
    from service_recovery import enabled as selective_recovery
    return packages_keyboard(promo=user_id is not None and await is_promo_active(user_id),
                             promo1111_active=not selective_recovery() and await promo1111.eligible(user_id))


class PosterStates(StatesGroup):
    ded_moroz_input = State()
    ded_moroz_photo = State()
    ded_moroz_edit = State()
    ded_moroz_review = State()
    waiting_for_birthday_number = State()
    waiting_for_recovery_email = State()
    waiting_for_animation_photo = State()
    waiting_for_custom_occasion = State()
    waiting_for_custom_contact = State()
    waiting_for_custom_names = State()
    waiting_for_custom_idea = State()
    waiting_for_custom_materials = State()
    waiting_for_custom_deadline = State()
    waiting_for_mode = State()
    waiting_for_photo = State()
    waiting_for_card_role_info = State()
    waiting_for_photosession_photo = State()
    waiting_for_cartoon_style = State()
    waiting_for_avatar_photo = State()
    waiting_for_avatar_review = State()
    waiting_for_cartoon_song = State()
    waiting_for_cartoon_song_phrase = State()
    waiting_for_cartoon_music_review = State()
    waiting_for_cartoon_payment = State()
    cartoon_generating = State()
    cartoon_manual_review = State()
    waiting_for_prompt = State()
    waiting_for_card_text = State()
    waiting_for_video_song = State()
    waiting_for_video_song_phrase = State()
    waiting_for_video_payment = State()
    waiting_for_paid_music_reupload = State()
    waiting_for_saved_music_image = State()
    waiting_for_video_teacher_details = State()
    generating_video_teacher = State()
    waiting_for_song_setup = State()
    waiting_for_song_review = State()
    waiting_for_card_song_details = State()
    waiting_for_song_details = State()
    waiting_for_audio_fun_payment = State()
    waiting_for_audio_test_result = State()
    waiting_for_audio_generation = State()
    waiting_for_audio_result = State()
    waiting_for_gift_mother = State()
    waiting_for_gift_mother_bday = State()
    waiting_for_gift_bday = State()
    waiting_for_gift_anniv = State()
    waiting_for_gift_parents = State()
    waiting_for_gift_child = State()
    waiting_for_gift_friend = State()
    waiting_for_gift_custom = State()
    waiting_for_gift_ny = State()
    waiting_for_gift_teacher = State()
    waiting_for_gift_preview = State()
    # Принимать описание и из состояния, сохранённого прежней версией.
    waiting_for_sphere = State()
    generating = State()


CUSTOM_ORDER_TEXT = (
    '👑 Эксклюзивный заказ (ручная работа)\n\n'
    'Мы создаем уникальные видео-поздравления, мультфильмы (включая длинные 30-секундные и более) '
    'и рекламные ролики вручную. Стоимость зависит от сложности и сроков:\n'
    '• Простое видео (15-30 сек) — от 2 000 ₽\n'
    '• Мультфильм с сюжетом (40-60 сек) — от 4 000 ₽\n'
    '• Эксклюзивный проект / Реклама (до 3 мин) — от 8 000 ₽\n\n'
    'Заполните короткую заявку, и наш менеджер свяжется с вами для обсуждения деталей!'
)
CUSTOM_FORM_STEPS = (
    (PosterStates.waiting_for_custom_occasion, 'occasion', 300,
     '1/6. Какой повод? (Например: Свадьба, Юбилей, Реклама для бизнеса, Презентация)'),
    (PosterStates.waiting_for_custom_contact, 'contact', 300,
     '2/6. Оставьте ваш номер телефона или ник в мессенджере (MAX/Telegram) для связи с менеджером.'),
    (PosterStates.waiting_for_custom_names, 'names', 300,
     '3/6. Кого поздравляем или как называется ваш бренд/компания?'),
    (PosterStates.waiting_for_custom_idea, 'idea', 1500,
     '4/6. Опишите идею или задачу. Что должно происходить в видео?'),
    (PosterStates.waiting_for_custom_materials, 'materials', 0,
     '5/6. Отправьте фото людей (для частного заказа) или логотипы/фото товара (для бизнеса).'),
)
CUSTOM_DEADLINES = {'custom_deadline_1': '1-3 дня', 'custom_deadline_3': '3-5 дней',
                    'custom_deadline_7': 'до 7 дней'}


GIFT_SCENARIO_STATES = {
    "gift_scen_mother": PosterStates.waiting_for_gift_mother,
    "gift_scen_mother_bday": PosterStates.waiting_for_gift_mother_bday,
    "gift_scen_bday": PosterStates.waiting_for_gift_bday,
    "gift_scen_anniv": PosterStates.waiting_for_gift_anniv,
    "gift_scen_parents": PosterStates.waiting_for_gift_parents,
    "gift_scen_child": PosterStates.waiting_for_gift_child,
    "gift_scen_friend": PosterStates.waiting_for_gift_friend,
    "gift_scen_custom": PosterStates.waiting_for_gift_custom,
    "audio_gift_ny": PosterStates.waiting_for_gift_ny,
    "audio_gift_teacher": PosterStates.waiting_for_gift_teacher,
}


def navigation_keyboard(buttons, *, footer=(), columns=1, wide_payloads=(), max_pair_label=28, sale_prices=False):
    """Pair catalogue choices without squeezing navigation or long labels."""
    if columns not in (1, 2):
        raise ValueError('Меню поддерживает один или два столбца.')
    keyboard = InlineKeyboardBuilder()
    pending = []
    for text, payload in buttons:
        text = friday.menu_text(text) if sale_prices else text
        wide = (columns == 1 or payload in wide_payloads or len(text) > max_pair_label or '\n' in text
                or text.startswith(('⬅', '🏠')) or payload.startswith('back_to_')
                or payload in ('audio_tariff_fun', 'gift_scen_custom')
                or payload.startswith(('song_setup:voice:mixed:', 'song_review:voice:mixed:',
                                       'song_setup:genre:custom:')))
        button = CallbackButton(text=text, payload=payload)
        if wide:
            if pending:
                keyboard.row(*pending)
                pending = []
            keyboard.row(button)
        else:
            pending.append(button)
            if len(pending) == columns:
                keyboard.row(*pending)
                pending = []
    if pending:
        keyboard.row(*pending)
    if footer:
        keyboard.row(*(CallbackButton(text=text, payload=payload) for text, payload in footer))
    return keyboard.as_markup()


def main_keyboard():
    return navigation_keyboard(CATEGORY_BUTTONS)


def campaign_bot_link(bot_link, source):
    parts = urlsplit(bot_link)
    params = dict(parse_qsl(parts.query))
    params['start'] = source
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def photo_trial_payment_keyboard(url,amount=490):
    return InlineKeyboardBuilder().row(
        LinkButton(text=f"Оплатить {amount} ₽", url=url)
    ).row(CallbackButton(text="Выбрать сюжет", payload="photo_choose_template")).row(
        CallbackButton(text="⬅️ Назад", payload="photo_tariff_back")
    ).as_markup()


def is_bot_message(event: MessageCreated) -> bool:
    sender = event.message.sender
    return sender is not None and sender.is_bot


def result_keyboard(url: str):
    from legacy_image_storage import uses_attachment
    from private_media import is_private, PREFIX
    if is_private(url):
        return completed_keyboard(InlineKeyboardBuilder().row(
            CallbackButton(text='Получить файл', payload='private_media_download:'+url[len(PREFIX):]),
            CallbackButton(text='Ещё', payload='more')))
    if uses_attachment(url):
        return completed_keyboard(InlineKeyboardBuilder().row(CallbackButton(text="Ещё", payload="more")))
    return completed_keyboard(InlineKeyboardBuilder().row(
        download_button(text="Скачать", url=url),
        CallbackButton(text="Ещё", payload="more"),
    ))


async def generate_video(avatar_url: str, song_url: str, *, mode: str = '') -> str:
    """Оживить аватар и склеить результат с уже готовой песней из очереди."""
    if not song_url or is_video_placeholder(song_url):
        raise ValueError('Для видео нужна готовая песня, а не тестовая ссылка.')
    video_url = await generate_video_from_avatar(avatar_url, mode=mode)
    if is_video_placeholder(video_url):
        return video_url
    return await merge_video_and_audio(video_url, song_url)


VIDEO_GENERATION_MESSAGE = (
    '🎬 Запускаю генерацию видео с вашим аватаром и песней.\n\n'
    '⏳ Это может занять от 5 до 15 минут (в зависимости от очереди на сервере). '
    'Пожалуйста, не закрывайте чат — я пришлю видео, как только оно будет готово!'
)

PENDING_VIDEO_MESSAGE = (
    '🎬 Видео-сервис временно настраивается. Мы сохранили ваш аватар и песню! '
    'Как только сервис заработает, мы автоматически создадим и пришлем вам видео. '
    'Вам не нужно ничего делать заново.'
)


def video_cache(data):
    keys = ('video_raw_source', 'video_raw_url', 'video_song_source', 'video_song_url',
            'video_song_job_source', 'video_song_job_id', 'video_song_lyrics','video_song_submitting_source',
            'video_merged_source', 'video_merged_url', 'audio_url', 'video_people_source', 'video_people_count',
            'video_song_preview_source', 'video_song_preview_url')
    return {key: data[key] for key in keys if key in data}


def is_video_placeholder(result) -> bool:
    if not isinstance(result, str):
        return False
    lower = result.lower()
    if any(marker in lower for marker in ('заглушка', 'видеосервис будет подключ', 'тестовая генерация')):
        return True
    try:
        host = urlsplit(result).hostname or ''
    except ValueError:
        return False
    return host == 'example.com' or host.endswith('.example.com')


def create_router(
    generator: PosterGenerator = generate_vision_boards,
    *, payments: ProdamusPayments | None = None,
    admin_user_id: int | None = None,
    postcard_generator: Callable[[str, str, str], Awaitable[list[str]]] = generate_postcards,
    bot_link: str = DEFAULT_BOT_LINK,
    photosession_generator: Callable[[str, str], Awaitable[str]] = generate_photosession_frame,
    song_generator: Callable[[str, str, str], Awaitable[str]] | None = None,
    song_waiter: Callable[[str], Awaitable[dict | str]] | None = None,
    lyric_writer=None,
    video_generator: Callable[[dict], Awaitable[str]] | None = None,
    avatar_generator: Callable[[str, str], Awaitable[str]] | None = None,
    cartoon_video_generator: Callable[[str, str], Awaitable[str]] | None = None,
    postcard_privacy_pilot=None,
    newyear_card_generator=generate_newyear_card,
    builder_generator=None,
) -> Router:
    default_card_video = video_generator is None
    avatar_generator = avatar_generator or generate_cartoon_avatar
    default_cartoon_video = cartoon_video_generator is None
    cartoon_video_generator = cartoon_video_generator or generate_video

    def postcard_privacy_requested(mode, *, video=False):
        return (mode == 'mode_ny' and not video
                and (postcard_privacy_pilot is not None
                     or os.environ.get('PRIVACY_POSTCARD_PILOT', 'false').strip().lower() != 'false'))

    async def postcard_privacy_hold(event):
        await _reply(event, 'Новая открытка временно недоступна. Текущие заказы и сохранённые результаты доступны.')

    async def retain_song_submission(data):
        if admin_user_id is not None and data.get('song_review_user')==admin_user_id and data.get('cartoon_theme') in MOTHER_THEMES:
            from mother_admin_sessions import save
            await save(admin_user_id,data,PosterStates.cartoon_generating)
        if data.get('cartoon_order_id'):
            order=await get_cartoon_order(data['cartoon_order_id'])
            saved=json.loads(order['fsm_data']) if order and order.get('fsm_data') else {}
            saved.update(video_cache(data))
            await update_cartoon_order(data['cartoon_order_id'],fsm_data=json.dumps(saved,ensure_ascii=False))
        if data.get('music_prepaid_id'):
            order=await get_musical_order(data['music_prepaid_id'])
            saved=json.loads(order['draft']) if order and order.get('draft') else {}
            saved.update(video_cache(data))
            if order:await save_musical_draft(order['order_id'],order['user_id'],saved,'phrase')

    @song_context
    async def prepare_video_song(data, scenario, *, checkpoint=None):
        custom_song = data.get('video_flow') and data.get('video_product') == 'direct'
        details = (data.get('song_custom_text') if custom_song else
                   data.get('video_song_phrase') or data.get('video_teacher_details') or data.get('song_details') or data.get('card_text')
                   or data.get('teacher_info') or data.get('coach_info') or 'Пожелания счастья, радости и исполнения мечты')
        if not isinstance(details, str) or not details.strip():
            raise ValueError('Не сохранена фраза для припева. Выберите песню и введите текст заново.')
        source = [scenario, details, 'custom_text'] if custom_song else [scenario, details]
        if data.get('cartoon_flow') and data.get('song_attempt') == 2:
            source += ['cartoon_variant_2']
        if data.get('video_song_source') == source and data.get('video_song_url'):
            return data['video_song_url']
        existing = data.get('chosen_song_url') if data.get('chosen_song') == scenario else None
        if existing and not custom_song and not is_video_placeholder(existing):
            data.update(video_song_source=source, video_song_url=existing)
            return existing
        if data.get('video_song_job_source') != source or not data.get('video_song_job_id'):
            if data.get('video_song_submitting_source')==source:
                raise ValueError('Запрос песни уже отправлялся, но результат неизвестен. Нужна проверка поддержки; повторный платный запрос не отправляется.')
            label = CARTOON_THEMES[data['cartoon_theme']] if data.get('cartoon_theme') else VIDEO_SONG_SCENARIOS[scenario][0]
            notes, tags, title = build_song_request(details, label, 'fun',
                TEACHER_MUSIC_TAGS if data.get('mode') == 'mode_coach' else None)
            notes,tags,title=song_review.arguments(data,details,(notes,tags,title))
            lyrics = data.get('song_review_lyrics') if song_review.approved(data,details) else (data.get('video_song_lyrics') if scenario == 'audio_video_teacher' and not custom_song else None)
            if not lyrics:
                lyrics = await lyric_writer(notes, tags, title)
            validate_song_arguments(lyrics, tags, title)
            data.update(video_song_job_source=source, video_song_lyrics=lyrics, video_song_job_id=None)
            data['video_song_submitting_source']=source
            await retain_song_submission(data)
            if checkpoint is not None:await checkpoint()
            data['video_song_job_id'] = await song_generator(lyrics, tags, title)
            await asyncio.shield(retain_song_submission(data))
            if checkpoint is not None:
                await checkpoint()
        result = await song_waiter(data['video_song_job_id'])
        audio_url = song_audio_url(result)
        if is_video_placeholder(audio_url):
            raise ValueError('TTAPI вернул тестовую ссылку вместо песни.')
        data.update(video_song_source=source, video_song_url=audio_url, audio_url=audio_url)
        if data.get("cartoon_theme") in MOTHER_THEMES or scenario in MOTHER_SCENARIOS:
            from mother_stats import record
            if data.get('cartoon_order_id'):
                order=await get_cartoon_order(data['cartoon_order_id']);owner=order['user_id'] if order else data.get('song_review_user')
            else:owner=data.get('song_review_user')
            if owner is not None:await record(owner,mother_event(data,'mother_video_song_ready'),data['video_song_job_id'])
        return audio_url

    async def render_video_with_song(data, image_url, scenario):
        audio_url = await prepare_video_song(data, scenario)
        mode = (data.get('cartoon_mode') if data.get('cartoon_flow') else data.get('mode')) or ''
        people_count = data.get('video_people_count') if data.get('video_people_source') == image_url else None
        if not isinstance(people_count, int) or isinstance(people_count, bool) or people_count < 0:
            people_count = await count_people_in_photo(image_url)
            data.update(video_people_source=image_url, video_people_count=people_count)
        source = [image_url, mode, people_count, build_video_prompt(mode, people_count)]
        raw = data.get('video_raw_url') if data.get('video_raw_source') == source else None
        raw = raw or await generate_video_from_avatar(image_url, mode=mode, people_count=people_count)
        if is_video_placeholder(raw):
            return raw
        data.update(video_raw_source=source, video_raw_url=raw)
        key = [VIDEO_MERGE_POLICY, raw, audio_url]
        if data.get('video_merged_source') != key or not data.get('video_merged_url'):
            data['video_merged_url'] = await merge_video_and_audio(raw, audio_url)
            data['video_merged_source'] = key
        return data['video_merged_url']

    async def prepare_card_video_image(data: dict) -> str:
        image_url = data.get('video_source_image')
        if not image_url:
            mode = data.get('mode')
            photo = data.get('photo') or {}
            if mode not in POSTCARD_PROMPTS or not photo.get('url') or not data.get('card_text'):
                raise ValueError('Не сохранены фото, шаблон или поздравление для видео.')
            fixed_text = data.get('fixed_card_text')
            if data.get('fixed_card_text_source') != data['card_text'] or not fixed_text:
                fixed_text = await fix_text_with_ai(data['card_text'])
            kwargs = {'theme_info': data[ROLE_CARD_FIELDS[mode]]} if mode in ROLE_CARD_FIELDS else {}
            # Превью содержит PREVIEW: для готового видео создаём чистую открытку.
            urls = await postcard_generator(photo['url'], mode, fixed_text, **kwargs)
            if len(urls) != 1 or not isinstance(urls[0], str) or not (urls[0].startswith('https://') or is_private(urls[0])):
                raise ValueError('Генератор открытки не вернул HTTPS-ссылку.')
            image_url = urls[0]
            data['video_source_image'] = image_url
        return image_url

    async def generate_card_video(data: dict, *, progress=None) -> str:
        image_url = await prepare_card_video_image(data)
        audio_url = await prepare_video_song(data, data['video_song_scenario'])
        key = [MUSICAL_VIDEO_POLICY, image_url, audio_url]
        if data.get('video_merged_source') != key or not data.get('video_merged_url'):
            if progress is not None:
                await progress()
            data['video_merged_url'] = await create_musical_video(image_url, audio_url)
            data['video_merged_source'] = key
        return data['video_merged_url']

    video_generator = video_generator or generate_card_video
    lyric_writer = lyric_writer or write_song_lyrics
    song_generator = song_generator or generate_song
    # Подарок возвращает URL; импульсный формат сохраняет оба варианта TTAPI.
    fun_song_waiter = song_waiter or wait_for_song_result
    song_waiter = song_waiter or wait_for_song
    bot_link = validate_bot_link(bot_link)
    router = Router()
    router.register_outer_middleware(UserActivityMiddleware())
    router.register_outer_middleware(PaymentRecoveryNotificationMiddleware())

    @router.message_created(F.message.body.text.contains(RECOVERY_NUMBER))
    async def recover_paid_photo(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event):
            return
        chat_type = event.message.recipient.chat_type
        if getattr(chat_type, 'value', chat_type) != 'dialog':
            await _reply(event, 'Для восстановления заказа откройте личный диалог с ботом.')
            return
        await context.update_data(payment_recovery_number=RECOVERY_NUMBER)
        await context.set_state(PosterStates.waiting_for_recovery_email)
        await _reply(event, 'Для восстановления заказа укажите e-mail, который вы вводили при оплате. '
                     'Отправьте его отдельным сообщением. Повторно оплачивать ничего не нужно.')

    @router.message_created(PosterStates.waiting_for_recovery_email)
    async def confirm_recovery_email(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event):
            return
        chat_type = event.message.recipient.chat_type
        if getattr(chat_type, 'value', chat_type) != 'dialog':
            return
        email = (event.message.body.text or '').strip() if event.message.body else ''
        if email.split(maxsplit=1)[:1] == ['/start']:
            await send_welcome_message(event, context)
            return
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
            await _reply(event, 'Отправьте только e-mail из оплаты или /start для выхода.')
            return
        try:
            recovery = await claim_photo_recovery(event.get_ids()[1], RECOVERY_NUMBER, email)
        except RecoveryUnavailable:
            await _reply(event, 'Для этого заказа нужна проверка поддержки. '
                         'Сообщите нам номер заказа ' + RECOVERY_NUMBER + '. Повторная оплата не нужна.')
            return
        if recovery is None:
            await _reply(event, 'E-mail не совпал с данными оплаты. Проверьте его или отправьте /start для выхода.')
            return
        await context.clear()
        await context.set_state(PosterStates.waiting_for_mode)
        if not recovery['notified']:
            # The grant is already durable; failures here cannot repeat the bonus.
            await notify_payment_recovery(event, recovery)
        else:
            await _reply(event, 'Этот заказ уже восстановлен. Фотопакет и подарок были начислены ранее.',
                         attachments=[navigation_keyboard((('📸 Продолжить фотосессию',
                             'photo_resume:' + recovery['photo_order_id']),))])
    broadcast_lock = asyncio.Lock()
    pending_video_lock = asyncio.Lock()
    # FSM изолирован по чату, а баланс общий для всех чатов пользователя.
    generation_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
    preview_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
    cartoon_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
    video_text_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
    video_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def selected_photo_tariff(data):
        return {'photo_tariff_590': 590, 'photo_tariff_990': 990}.get(data.get('photo_tariff'))

    def selected_photo_prompts(data):
        if is_studio_birthday_selection(data):
            return (birthday_prompts(data['birthday_number']) if valid_birthday_number(data.get('birthday_number'))
                    else STUDIO_BIRTHDAY_GIRL_PROMPTS)
        if data.get('photo_style') != 'photo_style_ny':
            return None
        return NY_PHOTOSESSION_PROMPTS_BY_TARIFF.get(selected_photo_tariff(data), {}).get(data.get('template'))

    def family_photosession_selected(data):
        return bool(selected_photo_prompts(data))

    async def send_photo_trial_checkout(event, context, tariff=590):
        user_id=event.get_ids()[1]
        data=await context.get_data()
        template=data.get('template')
        birthday = is_studio_birthday_selection(data) and tariff == 590
        if birthday:
            await show_removed_birthday(event)
            return
        style = data.get('photo_style')
        if ((not birthday and (style!='photo_style_ny'
                or template not in NY_PHOTOSESSION_PROMPTS_BY_TARIFF.get(tariff,{})))
                or data.get('photo_preview_template')!=template):
            await _reply(event,'Сначала выберите сюжет и посмотрите пример фотосессии.',
                         attachments=[navigation_keyboard((('Выбрать сюжет','photo_choose_template'),))])
            return
        if birthday and not valid_birthday_number(data.get('birthday_number')):
            await context.set_state(PosterStates.waiting_for_birthday_number)
            await _reply(event, BIRTHDAY_NUMBER_QUESTION)
            return
        if user_id is not None and user_id==admin_user_id:
            await _reply(event,'👑 Режим администратора: оплата не требуется. Выберите сюжет.',
                         attachments=[navigation_keyboard((('Выбрать сюжет','photo_choose_template'),))])
            return
        if payments is None or user_id is None:
            await _reply(event,'Оплата временно недоступна. Попробуйте позже.',
                         attachments=[navigation_keyboard((('Выбрать сюжет','photo_choose_template'),('⬅️ Назад','photo_tariff_back')))])
            return
        try:
            base,name=PHOTO_TARIFFS[tariff]
            quoted,description=await quote_repeat_price(user_id,'photo',base,name)
            order=await get_photo_order(data.get('photo_order_id',''))
            reserved=await get_promo_reservation(user_id,'photo')
            if reserved:
                order=await get_photo_order(reserved)
                if order and (order['tariff']!=tariff or order['style'] not in (None,style)
                              or order['template'] not in (None,template)):
                    raise PromoReservedError(reserved)
            if (not order or order['user_id']!=user_id or order['tariff']!=tariff
                    or order['style'] not in (None,style) or order['template'] not in (None,template)
                    or (order['status']=='pending' and (order['amount_kopecks'],order['product_name'])!=(quoted,description))):
                order_id=await create_photo_order(f'photo_{user_id}_{time_ns()}',user_id,tariff)
                order=await get_photo_order(order_id)
                fresh=dict(data)
                for key in ('photo','photosession_urls','photosession_sent_count','photosession_complete',
                            'photosession_session_id','photosession_admin_bypass','photosession'):
                    fresh.pop(key,None)
                if fresh.get('photo_style')=='photo_style_ny' and fresh.get('template') not in NY_PHOTOSESSION_PROMPTS_BY_TARIFF.get(tariff,{}):
                    fresh.pop('template',None)
                fresh['photo_order_id']=order_id
                fresh['photo_tariff']=f'photo_tariff_{tariff}'
                await context.set_data(fresh)
                data=fresh
            await context.update_data(photo_order_id=order['order_id'])
            fields = {'style': data.get('photo_style') or order.get('style'),
                      'template': data.get('template') or order.get('template')}
            if birthday:
                fields['birthday_number'] = data['birthday_number']
            await update_photo_order(order['order_id'], **fields)
            if order['status']=='paid':
                await _reply(event,'Оплата фотосессии уже подтверждена. Ваш заказ сохранён в очереди.',
                             attachments=[navigation_keyboard((('Продолжить','photo_resume:'+order['order_id']),))])
                return
            link=await payments.create_payment_link(user_id,order_id=order['order_id'],
                                                   amount=order['amount_kopecks']//100,description=order['product_name'])
            amount=order['amount_kopecks']//100
            await context.update_data(photo_amount_kopecks=order['amount_kopecks'],photo_product_name=order['product_name'])
            text=(PHOTO_TRIAL_CHECKOUT_TEXT if amount==490 and tariff==590 else
                  f"Вы выбрали {name} ({PHOTO_PACKAGE_SIZES[tariff]} фото). Стоимость: {amount} ₽. "+
                  ("Скидка 20%. " if order.get('promo_token') else "")+
                  "После оплаты вернитесь в бота.")
            if birthday:
                text = ('Студия → День рождения девочка: 3 фото.\n'
                        f'Число на свечах: {data["birthday_number"]}.\n'
                        f'Стоимость: {amount} ₽.\n\n'
                        'Оплатите заказ по ссылке, затем вернитесь в бот. '
                        'Фото девочки понадобится только после подтверждения оплаты.')
            keyboard=(photo_trial_payment_keyboard(link,amount) if tariff==590 else
                      InlineKeyboardBuilder().row(LinkButton(text=f'Оплатить {amount} ₽',url=link)).as_markup())
            if tariff==590 and amount!=490:
                keyboard=InlineKeyboardBuilder().row(LinkButton(text=f'Оплатить {amount} ₽',url=link)).row(
                    CallbackButton(text='Выбрать сюжет',payload='photo_choose_template')).as_markup()
            if tariff==990 and data.get('photo_style')=='photo_style_ny':
                keyboard=InlineKeyboardBuilder().row(LinkButton(text=f'Оплатить {amount} ₽',url=link)).row(
                    CallbackButton(text='Выбрать сюжет',payload='photo_choose_template')).as_markup()
            await _reply(event,text,attachments=[keyboard])
        except PromoReservedError as exc:
            reserved_order=await get_photo_order(exc.order_id)
            label=next((label for label,key in PHOTO_NY_ALL_TEMPLATES.values()
                        if reserved_order and key==reserved_order['template']), 'ранее выбранный сюжет')
            await _reply(event,f'Скидка уже закреплена за неоплаченным заказом: {label}. '
                         'Выберите этот сюжет для просмотра примера и оплаты или обратитесь в поддержку.',
                         attachments=[navigation_keyboard((('Вернуться к тарифам','photo_tariff_back'),)),
                                      InlineKeyboardBuilder().row(LinkButton(text='🆘 Поддержка',url=SUPPORT_URL)).as_markup()])
        except Exception:
            logger.exception('Не удалось создать персональный счёт фотосессии:')
            await _reply(event,'Не удалось создать ссылку на оплату. Попробуйте выбрать тариф ещё раз.')

    async def run_family_photosession(event, context: MemoryContext) -> None:
        user_id = event.get_ids()[1]
        if user_id is None:
            await _reply(event, "Не удалось определить пользователя. Отправьте /start.")
            return
        paid_order=None
        selected=await context.get_data()
        if user_id == admin_user_id and is_studio_birthday_selection(selected):
            await show_removed_birthday(event)
            return
        tariff=selected_photo_tariff(selected)
        if user_id!=admin_user_id:
            candidate=await get_photo_order(selected.get('photo_order_id',''))
            if (not candidate or candidate['user_id']!=user_id or candidate['status']!='paid'
                    or candidate['tariff']!=tariff or candidate['style'] not in (None,selected.get('photo_style'))
                    or candidate['template']!=selected.get('template')):
                await context.set_state(PosterStates.waiting_for_mode)
                await send_photo_trial_checkout(event,context,tariff or 590)
                return
            paid_order=candidate
            if is_studio_birthday_order(paid_order):
                await context.update_data(birthday_number=paid_order.get('birthday_number'))
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await _reply(event, "Фотографии уже создаются. Пожалуйста, подождите.")
            return
        async with lock:
            data = await context.get_data()
            if is_studio_birthday_selection(data) and not valid_birthday_number(data.get('birthday_number')):
                await context.set_state(PosterStates.waiting_for_birthday_number)
                await _reply(event, BIRTHDAY_NUMBER_QUESTION)
                return
            if not family_photosession_selected(data):
                await _reply(event, "Выберите фотосессию, тариф и подходящий сюжет.")
                return
            prompts=selected_photo_prompts(data)
            total=len(prompts)
            photo_word='фотографии' if total==3 else 'фотографий'
            photo = data.get("photo")
            saved_results=await get_photo_results(paid_order['order_id']) if paid_order else []
            if paid_order and paid_order.get('reference_url') and (saved_results or not photo):
                photo={'url':paid_order['reference_url']}
            if not isinstance(photo, dict) or not photo.get("url"):
                await context.set_state(PosterStates.waiting_for_photosession_photo)
                await _reply(event, photo_request(
                    'Отправьте одно фото девочки, где хорошо видны лицо и причёска, '
                    'по возможности фигура. Сохраним её возраст, внешность и пропорции. /cancel — отмена.'
                    if data['template']==STUDIO_BIRTHDAY_TEMPLATE else
                    "Отправьте одно общее фото, где хорошо видны лица всех трёх членов семьи. /cancel — отмена."
                    if data["template"] == "fam3" else
                    "Отправьте одно общее фото семьи с малышом или малышами, где хорошо видны лица всех участников. /cancel — отмена."
                    if data["template"] == "toddlers" else
                    "Отправьте одно общее фото мамы и дочки (2 человека), где хорошо видны оба лица и по возможности фигуры. "
                    "В пакете: два совместных кадра и один кадр мамы в полный рост. /cancel — отмена."
                    if data["template"] == "mom_daughter" else
                    "Отправьте одно общее фото мамы и дочки (2 человека), где хорошо видны лица и по возможности фигуры. "
                    "В пакете 5 кадров: два совместных праздничных фото и три студийных кадра с леденцом-петушком. "
                    "Головных уборов не будет. /cancel — отмена."
                    if data['template']=='mom_daughter_5' else
                    "Отправьте одно фото женщины, где хорошо видны лицо и по возможности фигура. "
                    "Создадим 5 праздничных кадров «Женщина в красном». /cancel — отмена."
                    if data['template']=='woman_red' else
                    "Отправьте одно общее фото мамы и сына (2 человека), где хорошо видны оба лица и по возможности фигуры. "
                    "Кролик на исходном фото не нужен. В пакете: мама с кроликом, сын с кроликом и совместный кадр у ёлки. /cancel — отмена."
                    if data["template"] == "rabbit" else
                    "Отправьте одно общее фото семьи из 3 и более человек, где хорошо видны лица детей и родителей. /cancel — отмена."
                ))
                return
            if (not paid_order and data.get("photosession_complete")) or (paid_order and len(saved_results)==total and all(row['delivered'] for row in saved_results)):
                if paid_order:
                    await send_repeat_offer(event.bot,user_id,'photo','photo:'+paid_order['order_id'],admin_user_id=admin_user_id)
                await _reply(event,f"Все {total} {photo_word} уже отправлены.")
                return
            if paid_order:
                await update_photo_order(paid_order['order_id'],reference_url=photo['url'])
            session_id = data.get("photosession_session_id") or uuid4().hex
            await context.update_data(photosession_session_id=session_id)
            await context.set_state(PosterStates.generating)
            try:
                # Paid results belong to this persisted order, never to an older FSM session.
                urls = [] if paid_order else list(data.get("photosession_urls", []))
                sent_count = data.get("photosession_sent_count", 0)
                reference_url = photo["url"]
                for index, prompt in enumerate(prompts):
                    if (await context.get_data()).get("photosession_session_id") != session_id:
                        return
                    cached=next((row for row in saved_results if row['slot']==index+1),None)
                    if cached:
                        if index>=len(urls):
                            urls.append(cached['image_url'])
                        else:
                            urls[index]=cached['image_url']
                    if index >= len(urls):
                        await _reply(event, f"Генерирую кадр {index + 1} из {total}... ⏳ Это может занять 3-5 минут. Пожалуйста, не закрывайте чат!")
                        from photosession_plan import frame_style
                        references, frame_kwargs = frame_style(data['template'], index)
                        if data['template'] == 'rabbit' and references:
                            frame_kwargs['style_reference_urls'] = tuple(urls[reference] for reference in references)
                        elif references:
                            frame_kwargs['style_reference_url'] = urls[references[0]]
                        from commercial_recovery import active
                        if active() and paid_order:
                            from photo_slot_recovery import generate_once
                            url = await generate_once(photosession_generator, paid_order['order_id'], user_id,
                                                      index + 1, reference_url, prompt, **frame_kwargs)
                        else:
                            url = await photosession_generator(reference_url, prompt, **frame_kwargs)
                        if not isinstance(url, str) or not (url.startswith("https://") or is_private(url)):
                            raise RuntimeError("Генератор не вернул HTTPS-ссылку кадра.")
                        if (await context.get_data()).get("photosession_session_id") != session_id:
                            return
                        urls.append(url)
                        if paid_order:
                            await save_photo_result(paid_order['order_id'],index+1,url)
                        await context.update_data(photosession_urls=list(urls))
                        await send_offline_conversion(user_id, goal_id="bot_generation")
                    if paid_order:
                        await save_photo_result(paid_order['order_id'],index+1,urls[index])
                        await deliver_photo_result(event.bot,paid_order['order_id'],index+1,urls[index],
                                                   admin_user_id=admin_user_id,uploader=upload_image_for_max)
                        await context.update_data(photosession_sent_count=index+1)
                    elif index >= sent_count:
                        image = await upload_image_for_max(event.bot, urls[index])
                        sent = await event.bot.send_message(
                            **_recipient(event), text=f"Фотография {index + 1} из {total}", attachments=[image,completed_keyboard()],
                        )
                        if sent is None:
                            raise RuntimeError("MAX не подтвердил отправку фотографии.")
                        if (await context.get_data()).get("photosession_session_id") != session_id:
                            return
                        await observe_delivery('photosession', session_id, user_id, sent, image, slot=index, slots=total,
                                               inputs=(photo,), outputs=(urls[index],))
                        await context.update_data(photosession_sent_count=index + 1)
                await context.update_data(photosession_complete=True)
                await context.set_state(PosterStates.waiting_for_mode)
                await mark_completed_context(context, (photo, urls))
                await _reply(event, f"Готово! Все {total} {photo_word} отправлены.", attachments=[main_keyboard()])
            except Exception as exc:
                logger.error("Ошибка фотосессии для %s: %s", user_id, exc, exc_info=True)
                await log_max_error(exc, logger)
                if (await context.get_data()).get("photosession_session_id") != session_id:
                    return
                await context.set_state(PosterStates.waiting_for_mode)
                if isinstance(exc, ImageModerationError):
                    await _reply(
                        event, "Сервис генерации отклонил содержание этого кадра. Готовые фотографии сохранены. "
                        "Повтор того же запроса может снова завершиться отказом. "
                        "Обратитесь в поддержку, чтобы согласовать другой вариант сцены.",
                        attachments=[InlineKeyboardBuilder().row(
                            LinkButton(text='🆘 Написать в поддержку', url=SUPPORT_URL)
                        ).as_markup()],
                    )
                    return
                await _reply(
                    event, "Не удалось завершить фотосессию. Готовые кадры сохранены. Нажмите «Продолжить», чтобы повторить с места остановки.",
                    attachments=[navigation_keyboard((("Продолжить", 'photo_resume:' + paid_order['order_id']
                        if paid_order else 'photo_retry_current'), ("⬅️ Назад", "cat_photo")))],
                )

    async def generate_and_send(
        event: MessageCreated | MessageCallback,
        context: MemoryContext,
        *,
        new_batch: bool = False,
    ) -> None:
        credit_user_id = event.get_ids()[1]
        if credit_user_id is None:
            if event.message is not None:
                await _reply(event, "Не удалось определить пользователя. Отправьте /start.")
            return
        lock = generation_locks.setdefault(credit_user_id, asyncio.Lock())
        async with lock:
            await generate_with_credits(
                event, context, credit_user_id=credit_user_id, new_batch=new_batch
            )

    async def generate_with_credits(
        event: MessageCreated | MessageCallback,
        context: MemoryContext,
        *,
        credit_user_id: int,
        new_batch: bool = False,
    ) -> None:
        message = event.message
        if message is None:
            return
        from legacy_image_storage import enabled as legacy_auth_images, owned_delivery
        if legacy_auth_images() and getattr(message.recipient, 'chat_type', None) != 'dialog':
            await _reply(event, 'Для получения изображения откройте личный чат с ботом.')
            return
        is_admin = admin_user_id is not None and credit_user_id == admin_user_id
        data = await context.get_data()
        photo = data.get("photo")
        sphere = data.get("sphere")
        mode = data.get("mode", "mode_vision")
        is_postcard = data.get("mode") in POSTCARD_PROMPTS
        retry_state = PosterStates.waiting_for_card_text if is_postcard else PosterStates.waiting_for_prompt

        if data.get('video_flow'):
            await _reply(event, 'Создание видео будет доступно после подключения оплаты. Выберите действие в меню.', attachments=[main_keyboard()])
            return

        if (postcard_privacy_requested(mode)
                and (postcard_privacy_pilot is not None or new_batch or data.get('new_batch_requested')
                     or not data.get('variants'))):
            if postcard_privacy_pilot is None:
                await postcard_privacy_hold(event)
            else:
                await postcard_privacy_pilot.generate(event, context)
            return

        async def problem(text):
            if is_postcard:
                await _reply(event, "Не удалось завершить создание или отправку открытки. "
                             "Фото и текст сохранены. Нажмите повторить, отправьте другой текст или /cancel.",
                             attachments=[postcard_retry_keyboard()])
            else:
                await _reply(event, text)

        if not isinstance(photo, dict) or not photo.get("url") or not sphere:
            mode = data.get("mode", "mode_vision")
            await context.clear()
            await context.update_data(mode=mode)
            await context.set_state(PosterStates.waiting_for_photo)
            await _reply(event, photo_request("Начнём заново: отправьте одно фото."))
            return
        if is_postcard and not data.get("card_text"):
            await context.set_state(PosterStates.waiting_for_card_text)
            await _reply(event, CARD_TEXT_PROMPT)
            return
        await context.set_state(PosterStates.generating)
        try:
            bot = event.bot
            if bot is None:
                raise RuntimeError("Бот не привязан к событию.")
            recipient = _recipient(event)

            urls = data.get("variants")
            if new_batch:
                data = await context.update_data(new_batch_requested=True)
            if data.get("new_batch_requested") or not urls:
                if not is_admin:
                    user = await get_user(credit_user_id)
                    if promo1111.image_balance(user) < 1:
                        await context.set_state(retry_state)
                        await _reply(event, NO_CREDITS_TEXT, attachments=[await purchase_keyboard(credit_user_id)] + ([postcard_retry_keyboard()] if is_postcard else []))
                        return
                await _reply(event, "⏳ Генерирую..." if is_postcard else "Создаю плакат…")
                from entitlements.max_image_operation import image_operation

                async with image_operation(credit_user_id, 'postcard' if is_postcard else 'vision_board',
                                           admin=is_admin, route='classic') as complete_right:
                    if is_postcard:
                        text = data["card_text"]
                        fixed_text = data.get("fixed_card_text")
                        if data.get("fixed_card_text_source") != text or not fixed_text:
                            fixed_text = await fix_text_with_ai(text)
                            data = await context.update_data(
                                fixed_card_text=fixed_text, fixed_card_text_source=text,
                            )
                        kwargs = {'theme_info': data[ROLE_CARD_FIELDS[mode]]} if mode in ROLE_CARD_FIELDS else {}
                        urls = await postcard_generator(photo["url"], data["mode"], fixed_text, **kwargs)
                    else:
                        urls = await generator(photo["url"], sphere)
                    if len(urls) != 1 or not all(isinstance(url, str) and (url.startswith("https://") or is_private(url)) for url in urls):
                        raise RuntimeError("Генератор должен вернуть один HTTPS URL.")
                    if (not complete_right and is_postcard and mode in ROLE_CARD_FIELDS
                            and (await context.get_data()).get('card_role_session') != data.get('card_role_session')):
                        return
                    user = None
                    generation_event = GENERATION_EVENTS[mode]
                    if is_admin:
                        await increment_generations(credit_user_id, event_name=generation_event)
                        logger.info("Пропущено списание кредитов для администратора %s", credit_user_id)
                    elif complete_right:
                        await complete_right(urls[0], generation_event)
                        user = await get_user(credit_user_id)
                    else:
                        if not await deduct_credit(credit_user_id, count_generation=True, generation_event=generation_event, allow_promo_images=True):
                            raise RuntimeError("Не удалось списать кредит после генерации.")
                        user = await get_user(credit_user_id)
                if (complete_right and is_postcard and mode in ROLE_CARD_FIELDS
                        and (await context.get_data()).get('card_role_session') != data.get('card_role_session')):
                    return
                data = await context.update_data(
                    variants=urls, batch_id=uuid4().hex[:12], sent_count=0,
                    new_batch_requested=False, share_prompt_sent=False, channel_invite_sent=False,
                    package_offer_pending=not is_admin and user is not None and promo1111.image_balance(user) == 0,
                    video_upsell_sent=False,
                )
                await send_offline_conversion(credit_user_id, goal_id="bot_generation")
            else:
                await _reply(event, "Отправляю готовый плакат…")
            for index in range(data.get("sent_count", 0), 1):
                keyboard = result_keyboard(urls[index])
                try:
                    with owned_delivery(urls[index], credit_user_id):
                        image = await upload_image_for_max(bot, urls[index])
                    logger.info("Запрос MAX API: отправка плаката с media token.")
                    sent = await bot.send_message(
                        **recipient,
                        text="Ваша открытка готова!" if is_postcard else "Ваш плакат готов!",
                        attachments=single_keyboard_attachments([image, keyboard]),
                    )
                except Exception as exc:
                    await log_max_error(exc, logger)
                    raise
                if sent is None:
                    raise RuntimeError("MAX не подтвердил отправку плаката.")
                await observe_delivery("postcards" if is_postcard else "vision_board", data["batch_id"],
                                       credit_user_id, sent, image, slot=index, slots=len(urls),
                                       inputs=(data.get('photo'), data.get('my_photo')), outputs=(urls[index],))
                await context.update_data(
                    sent_count=index + 1, last_image_url=urls[index],
                    last_image_batch_id=data["batch_id"],
                )
            from privacy.gate_settings import GateMode, GatePolicy
            from privacy.marketing_gate import MessageKind, allows_max_message, send_marketing

            async def offer_reply(kind, text, attachments):
                if GatePolicy.from_env('MARKETING').mode is GateMode.OFF:
                    await _reply(event, text, attachments=attachments)
                    return True
                if "user_id" not in recipient:
                    return False
                result = await send_marketing(bot, user_id=credit_user_id, campaign=kind + ':' + data["batch_id"],
                                              text=text, attachments=attachments)
                return result.confirmed

            data = await context.get_data()
            if (is_postcard and not data.get('video_upsell_sent')
                    and await allows_max_message(credit_user_id, MessageKind.MARKETING)):
                buttons = InlineKeyboardBuilder().row(
                    CallbackButton(text='🎵 Наложить песню на открытку — 149 ₽', payload='upsell_music'))
                buttons.row(CallbackButton(text='📷 Загрузить полученную открытку', payload='music_attach_saved'))
                buttons.row(CallbackButton(text='✨ Оживить фото', payload='cat_animation'))
                keyboard = buttons.as_markup()
                if await offer_reply('postcard-upsell', VIDEO_UPSELL_TEXT, [keyboard]):
                    await context.update_data(video_upsell_sent=True)
            if (mode == "mode_vision" and not data.get("channel_invite_sent")
                    and await allows_max_message(credit_user_id, MessageKind.MARKETING)):
                keyboard = InlineKeyboardBuilder().row(
                    LinkButton(text="Перейти в канал", url="https://max.ru/se14596751_biz")
                ).as_markup()
                if await offer_reply('vision-channel', CHANNEL_TEXT, [keyboard]):
                    await context.update_data(channel_invite_sent=True)
            if (not data.get("share_prompt_sent")
                    and await allows_max_message(credit_user_id, MessageKind.UNKNOWN)):
                await _reply(event, SHARE_TEXT, attachments=[share_keyboard()])
                await context.update_data(share_prompt_sent=True)
            if not is_admin:
                user = await get_user(credit_user_id)
                if user and user['promo_image_balance']:
                    await _reply(event, f"Осталось кредитов на изображения: {promo1111.image_balance(user)}. "
                                 f"Из них по акции 11.11: {user['promo_image_balance']}.")
                else:
                    await _reply(event, f"Осталось кредитов: {promo1111.image_balance(user)}.")
                if data.get("package_offer_pending"):
                    offer = PROMO_TEXT if await is_promo_active(credit_user_id) else NO_CREDITS_TEXT
                    purchase = await purchase_keyboard(credit_user_id)
                    if await allows_max_message(credit_user_id, MessageKind.MARKETING):
                        if await offer_reply('package-offer', offer, [purchase]):
                            await context.update_data(package_offer_pending=False)
        except ImageModerationError:
            # Generation was rejected before deduct_credit: preserve balance and counters.
            logger.warning("OpenAI отклонил фото или описание пользователя %s; кредит не списан.", credit_user_id)
            await context.update_data(
                photo=None, sphere=None, card_text=None, fixed_card_text=None,
                fixed_card_text_source=None, variants=[], sent_count=0,
                batch_id=None, new_batch_requested=False,
            )
            await context.set_state(PosterStates.waiting_for_photo)
            await _reply(event, IMAGE_MODERATION_MESSAGE)
            return
        except GenerationTimeoutError:
            logger.error("Таймаут API при создании или сохранении плаката.")
            await context.set_state(retry_state)
            await problem(
                "Сервис не ответил вовремя. Фото и описание мечты сохранены. "
                "Повторите описание мечты позже или отправьте /cancel."
            )
            return
        except UnsupportedPhotoFormatError:
            logger.error("Неподдерживаемый формат фото или повреждённое изображение.")
            await context.update_data(
                variants=[], sent_count=0, batch_id=None, new_batch_requested=False
            )
            await context.set_state(PosterStates.waiting_for_photo)
            await _reply(event,
                "Формат фото не поддерживается или изображение повреждено. "
                "Отправьте новое фото в формате PNG, JPEG или WebP." + "\n\n" + PHOTO_GUIDANCE
            )
            return
        except GenerationLimitError as exc:
            logger.error(
                "Лимит генераций: %s.",
                "квота исчерпана" if exc.quota_exhausted else "слишком много запросов",
            )
            await context.set_state(retry_state)
            if exc.quota_exhausted:
                text = (
                    "Лимит генераций исчерпан. Попробуйте позже или обратитесь "
                    "к администратору бота. Фото и описание мечты сохранены."
                )
            else:
                wait = f"Подождите {exc.retry_after} секунд" if exc.retry_after else "Подождите немного"
                text = (
                    f"Слишком много запросов генерации. {wait} и повторите описание мечты. "
                    "Фото сохранено."
                )
            await problem(text)
            return
        except GenerationNotConfigured:
            logger.error("Не настроен API генерации или хранилище изображений.")
            await context.set_state(retry_state)
            await problem(
                "Фото и описание мечты сохранены, но сервис генерации пока не настроен. "
                "После настройки повторите описание мечты или /cancel."
            )
            return
        except Exception as exc:
            logger.error("Не удалось создать или отправить плакат (%s).", type(exc).__name__)
            await context.set_state(retry_state)
            await problem(
                "Не удалось завершить создание или отправку плаката. "
                "Повторите описание мечты или /cancel."
            )
            return
        # Сохраняем режим для «Ещё» и кэш результата для повторной отправки.
        await context.set_state(None)
        await mark_completed_context(context, (photo, urls))

    @router.message_created(Command('process_pending_videos'))
    async def process_pending_videos(event: MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        if pending_video_lock.locked():
            await _reply(event, 'Отложенные видео уже обрабатываются. Дождитесь завершения.')
            return
        async with pending_video_lock:
            jobs = await get_all_pending_videos()
            await _reply(event, f'🎬 Начинаю обработку отложенных видео: {len(jobs)}.')
            success = failed = 0
            from contextlib import nullcontext
            from commercial_recovery import active
            from private_media import Access, Owner, client_text, media_scope
            for job in jobs:
                try:
                    scope = (media_scope(Access(Owner('max', str(job['user_id'])), 'service', 'legacy-video:' + str(job['id'])))
                             if active() else nullcontext())
                    with scope:
                        result = job.get('result_url')
                        if not result:
                            if active() and job.get('render_kind') != 'musical':
                                raise ValueError('Проверить существующую задачу провайдера перед любым POST.')
                            if job.get('render_kind') == 'musical':
                                await event.bot.send_message(user_id=job['user_id'], text=MUSICAL_VIDEO_WAIT_MESSAGE)
                                result = await create_musical_video(job['avatar_url'], job['song_url'])
                            else:
                                # Старые и мульт-задачи сохраняют исходный адаптер Kling.
                                result = (await generate_video(job['avatar_url'], job['song_url'], mode=job.get('mode') or '')
                                          if default_cartoon_video else await cartoon_video_generator(job['avatar_url'], job['song_url']))
                            if is_video_placeholder(result) or not isinstance(result, str) or not (result.startswith('https://') or is_private(result)):
                                raise ValueError('Видеосервис пока не вернул готовое видео.')
                            await save_pending_video_result(job['id'], result)
                        attachments = [InlineKeyboardBuilder().row(download_button(text='⬇️ Скачать видео', url=result)).as_markup()]
                        attachments.append(await upload_video_for_max(event.bot, result))
                        sent = await event.bot.send_message(user_id=job['user_id'], text=client_text('🎬 Ваше видео готово: ' + result),
                            attachments=attachments)
                        if sent is None:
                            raise RuntimeError('MAX не подтвердил отправку видео.')
                        product = 'musical_card' if job.get('render_kind') == 'musical' else 'cartoon'
                        await observe_delivery(product, str(job['id']), job['user_id'], sent, attachments[-1],
                                               inputs=(job['avatar_url'], job['song_url']), outputs=(result,))
                        await mark_video_completed(job['id'])
                        await send_repeat_offer(event.bot,job['user_id'],'music_card' if job.get('render_kind')=='musical' else 'cartoon',
                                                'pending:'+str(job['id']),admin_user_id=admin_user_id)
                        success += 1
                        await send_video_share(event.bot, job['user_id'], bot_link=bot_link)
                except Exception:
                    failed += 1
                    logger.exception('Ошибка отложенного видео %s для пользователя %s:', job['id'], job['user_id'])
            await _reply(event, f'✅ Обработка видео завершена! Успешно: {success}, Ошибок: {failed}.')

    @router.message_created(Command("stats"))
    async def stats(event: MessageCreated) -> None:
        if is_bot_message(event):
            return
        if admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        data = await get_global_stats(admin_id=admin_user_id)
        activity = await get_advanced_stats(admin_id=admin_user_id)
        counters = await get_all_counters(admin_id=admin_user_id)
        dm_counters = await get_all_counters()
        from ded_moroz_sales import statistics as dm_statistics
        dm_stats=await dm_statistics(admin_user_id)
        dm_family_stats=await dm_statistics(admin_user_id,variant="family")
        from mother_stats import sales as mother_sales,text as mother_stats_text,send_report as stats_reply
        mother_paid=await mother_sales(admin_user_id)
        sources = await get_source_stats(admin_id=admin_user_id)
        ad_sources = await get_ad_source_counts(admin_id=admin_user_id)
        admin = await get_user(admin_user_id)
        mom_stats = await get_photo_template_stats('mom_daughter', admin_id=admin_user_id)
        rabbit_stats = await get_photo_template_stats('rabbit', admin_id=admin_user_id)
        mom_five_stats = await get_photo_template_stats('mom_daughter_5', admin_id=admin_user_id)
        woman_red_stats = await get_photo_template_stats('woman_red', admin_id=admin_user_id)
        birthday_girl_stats = await get_photo_template_stats('birthday_girl', admin_id=admin_user_id)
        c = lambda key: counters.get(key, 0)
        new_year = sum(c(key) for key in (
            'gen_ny', 'gen_ny_cozy', 'gen_ny_fairytale', 'gen_ny_elegant', 'gen_ny_family', 'gen_newyear_card',
        ))
        sources_text = "\n".join(
            f"- {row['label']}: {row['total_users']} польз. / {row['buyers']} покуп. / "
            f"{row['revenue_kopecks'] // 100},{row['revenue_kopecks'] % 100:02d} ₽"
            for row in sources
        )
        song_settings_report=(
            "- Жанры песен: "+', '.join(f"{name}: {c('song_genre_'+key)}" for key,name in (('pop','поп'),('rap','рэп'),('rock','рок'),('classic','классика'),('electro','электро'),('jazz','джаз'),('chanson','шансон'),('custom','свой')))+'\n'+
            f"- Голоса песен: мужской {c('song_voice_male')}, женский {c('song_voice_female')}, дуэт {c('song_voice_mixed')}\n"
            f"- Проверка слов: утверждено {c('song_lyrics_approved')}, правок {c('song_lyrics_edit')}\n"
            f"- Выбор продукта: песня {c('song_product_audio')}, мульт {c('song_product_cartoon')}, музыкальная открытка {c('song_product_music')}\n"
            f"- Тесты администратора — голоса {sum(dm_counters.get('song_voice_'+v,0)-c('song_voice_'+v) for v in ('male','female','mixed'))}, утверждения {dm_counters.get('song_lyrics_approved',0)-c('song_lyrics_approved')}\n"
        )
        await stats_reply(event,(
            "📊 СТАТИСТИКА БОТА:\n\n"
            f"👥 Всего запускали: {activity['total_all']}\n"
            f"🟢 Доступны: {activity['total_active']} | 🔴 Заблокировали: {activity['total_blocked']}\n"
            f"🔄 Вернулись на 2-й день: {activity['total_returned']}\n"
            f"💳 Покупателей: {data['total_paid_users']}\n\n"
        )+mother_stats_text(c,dm_counters,mother_paid)+"🎵 Настройки и создание песен:\n"+song_settings_report)
        from media_lifecycle_runtime import operator_summary

        media_summary = await asyncio.to_thread(operator_summary)
        if media_summary:
            scheduler = media_summary['scheduler'] or {}
            await stats_reply(event, (
                '🔒 Хранение медиа\n'
                f"В хранении: {media_summary['files']}, подтверждённо удалено: {media_summary['deleted']}\n"
                f"Учтено освобождённых байт: {media_summary['confirmed_freed_bytes']}\n"
                f"Просрочено: {media_summary['overdue'] if media_summary['overdue'] is not None else 'нет данных'}\n"
                f"Удержания: {media_summary['manual_holds']}, сбои и повторы: {media_summary['errors']}\n"
                f"Очередь готовых к сверке: {scheduler.get('eligible', 'нет данных')}\n"
                f"Последний режим планировщика: {scheduler.get('mode', 'нет данных')}\n"
                f"Подтверждение удаления: основной бакет — {bool(scheduler.get('main_verified'))}, "
                f"приватный бакет — {bool(scheduler.get('private_verified'))}"
            ))
        await stats_reply(event, newyear_cards_report(counters))
        from database import DATABASE_PATH
        from sqlite3 import Error as SQLiteError
        from max_web_attribution import report as website_report, report_text

        try:
            web_funnel = await website_report(DATABASE_PATH, admin_user_id)
        except SQLiteError:
            logger.warning('website_attribution_report_unavailable')
            await stats_reply(event, '🌐 Отчёт «Сайт → MAX» временно недоступен.')
        else:
            await stats_reply(event, report_text(web_funnel))
        await stats_reply(event,
            "💰 ПРОДАЖИ:\n"
            "🛍 Пакеты кредитов:\n"
            f"- 1 генерация (99 ₽): {c('buy_credit_99')}\n"
            f"- 3 генерации (199 ₽ / 149 ₽): {c('buy_credit_199')} (из них по акции: {c('buy_credit_149')})\n"
            f"- 5 генераций (299 ₽): {c('buy_credit_299')}\n"
            f"- 15 генераций (799 ₽): {c('buy_credit_799')}\n\n"
            f"🔥 Клики по кнопке акции 11.11: {c('promo_1111_click')}\n"
            "🔥 Акция 11.11:\n"
            f"- 111 ₽ / 3 изображения: {c('buy_promo_111')}\n"
            f"- 333 ₽ / 11 изображений: {c('buy_promo_333')}\n"
            f"- 799 ₽ / 15 кредитов + подарок: {c('buy_promo_799')}\n"
            f"- Использовано кредитов на изображения: {c('use_promo_image_credit')}\n"
            f"- Использовано бесплатных оживлений: {c('use_free_animation')}\n\n"
            "📸 Фотосессии:\n"
            f"- Попробовать (490 ₽): {c('buy_photo_trial_490')}\n"
            f"- Стандарт (690 ₽): {c('buy_photo_standard_690')}\n"
            f"- Премиум (990 ₽): {c('buy_photo_premium_990')}\n"
            f"- Прежние тарифы 590 / 990 / 1490 ₽: {c('buy_photo_590')} / {c('buy_photo_990')} / {c('buy_photo_1490')}\n\n"
            "🎵 Аудиопесни:\n"
            f"- Песня по фану (159 ₽): {c('buy_song_159')}\n"
            f"- Песня в подарок (290 ₽): {c('buy_song_290')}\n"
            f"- Прежние тарифы 199 / 490 ₽: {c('buy_song_199')} / {c('buy_song_490')}\n\n"
            "💌 Музыкальные открытки:\n"
            f"- Прямая покупка (299 ₽): {c('buy_music_direct')}\n"
            f"- Апгрейд к открытке (доплата 149 ₽): {c('buy_music_upsell')}\n\n"
            "🎬 Мульт-открытки:\n"
            f"- Мульт-открытка (390 ₽): {c('buy_cartoon_390')}\n"
            f"- Ранее купленные мульт-открытки (590 ₽): {c('buy_cartoon_590')}\n"
            f"- Автоматических запусков сборки: {c('cartoon_auto_render')}\n"
            "\n"
            "✨ Оживление фотографий:\n"
            f"- Первый запуск (199 ₽): {c('buy_animation_intro')}\n"
            f"- 1 фотография (249 ₽): {c('buy_animation_one')}\n"
            f"- 3 фотографии (599 ₽): {c('buy_animation_three')}\n"
            f"- 5 фотографий (899 ₽): {c('buy_animation_five')}\n"
            f"- Создано роликов: {c('gen_animation')}\n\n"
            f"💰 Всего покупок: {data['total_purchases']}\n\n"
            "🔁 Повторные покупки со скидкой 20%:\n"
            f"- Музыкальные открытки: {c('promo_buy_music_card')}\n"
            f"- Мульт-открытки (390): {c('promo_buy_cartoon_390')}\n"
            f"- Ранее мульт-открытки (590): {c('promo_buy_cartoon_590')}\n"
            f"- День матери — мультфильм (590): {c('promo_buy_cartoon_mother_590')}\n"
            f"- Ранее День матери (790): {c('promo_buy_cartoon_790')}\n"
            f"- Попробовать со скидкой: {c('promo_buy_photo_trial_490')}\n"
            f"- Стандарт со скидкой: {c('promo_buy_photo_standard_690')}\n"
            f"- Премиум со скидкой: {c('promo_buy_photo_premium_990')}\n"
            f"- Прежние фототарифы со скидкой: {c('promo_buy_photo_590')} / {c('promo_buy_photo_990')} / {c('promo_buy_photo_1490')}\n\n"
            "🖤 Чёрная пятница:\n"
            f"- Покупок: {c('black_friday_paid')}\n"
            f"- Переходов из рассылки: {c('black_friday_click')}\n\n"
            "📍 Рекламные метки:\n" + "\n".join(
                f"- {label}: {ad_sources.get(tag, 0)}" for tag,label in AD_SOURCE_LABELS.items()
            ) + "\n\n"
            "📍 ИСТОЧНИКИ ТРАФИКА:\n" + sources_text + "\n\n"
            f"🔗 Ссылка для постов ВК: {campaign_bot_link(bot_link, 'vk_posts')}\n"
            f"🔗 Ссылка для Дзена: {campaign_bot_link(bot_link, 'dzen_posts')}\n\n"
            f"🔗 Ссылка для YouTube: {campaign_bot_link(bot_link, 'youtube')}\n\n"
            "🖼 СГЕНЕРИРОВАНО КАРТИНОК:\n"
            f"- Карта желаний: {c('gen_vision')}\n"
            f"- Новый год (все виды): {new_year}\n"
            f"- ДР (Молодым): {c('gen_bday_young')} | ДР (Старшим): {c('gen_bday_old') + c('gen_bday_old_elegant')}\n"
            f"- Доброе утро: {c('gen_goodmorning')}\n"
            f"- Учителям: {c('gen_teacher')} | Тренерам: {c('gen_coach')}\n"
            f"- Хэллоуин: {c('gen_halloween')}\n"
            f"- Скрапбукинг: {c('gen_scrapbook')}\n"
            f"- Всего сгенерировано: {data['total_generated']}\n\n"
            "🖱 ИНТЕРЕС К КНОПКАМ (КЛИКИ):\n"
            f"- Фотосессии: {c('click_photo')} (НГ: {c('click_photo_ny')} | Студия: {c('click_photo_studio')})\n"
            f"- Аудиопесни: {c('click_audio')}\n"
            f"- Мульт-открытки: {c('click_cartoon_short')}\n"
            f"- Эксклюзив (ручная работа): {c('click_custom_order')}\n"
            f"- Оживление фотографий: {c('click_animation')}\n"
            f"- Дед Мороз: {c('click_ded_moroz')}\n"
            "🎅 Семейное поздравление:\n"
            f"- Оплачено: {dm_family_stats['paid']} | Выдано: {dm_family_stats['ready']} | Нужна помощь: {dm_family_stats['attention']}\n"
            f"- Выручка: {dm_family_stats['revenue']//100} ₽ | Счета: {c('dm_family_checkout')} | Из рассылки: {c('dm_family_launch_click')}\n"
            f"- Покупки 990 ₽: {c('buy_ded_moroz_family_990')} | 1490 ₽: {c('buy_ded_moroz_family_1490')} | 1990 ₽: {c('buy_ded_moroz_family_1990')}\n"
            f"- Нажатия пользователей: {c('click_ded_moroz_family')} | Начато: {c('dm_family_started')} | Готово: {c('dm_family_video_created')}\n"
            f"- Администратор — нажатия: {dm_counters.get('click_ded_moroz_family',0)-c('click_ded_moroz_family')}, начато: {dm_counters.get('dm_family_started',0)-c('dm_family_started')}, готово: {dm_counters.get('dm_family_video_created',0)-c('dm_family_video_created')}\n"
            "- Начато по числу детей (включая тесты): " + ", ".join(f"{n}: {dm_counters.get('dm_family_children_'+str(n),0)}" for n in range(2,7)) + "\n"
            f"🎅 Готовых поздравлений клиентов: {c('dm_video_created')}\n"
            f"🛠 Проверки администратора — нажатия: {dm_counters.get('click_ded_moroz',0)-c('click_ded_moroz')}, готовые видео: {dm_counters.get('dm_video_created',0)-c('dm_video_created')}\n"
            f"🎅 Поздравления Деда Мороза — оплачено: {dm_stats['paid']} / выдано: {dm_stats['ready']} / нужна помощь: {dm_stats['attention']}\n"
            f"- Покупки 990 ₽: {c('buy_ded_moroz_990')} | 1490 ₽: {c('buy_ded_moroz_1490')} | 1990 ₽: {c('buy_ded_moroz_1990')}\n"
            f"- Выручка: {dm_stats['revenue']//100} ₽ | Счета: {c('dm_checkout')}\n"
            f"- Из рассылки: {c('dm_launch_click')} | Поделиться: {c('dm_share_click')} | Отзывы: {c('dm_review_received')}\n"
            f"- Медитации: {c('click_meditation')}\n\n"
            "👩‍👧 Фотосессия «Мама + дочка»:\n"
            f"- Выбор сюжета (клики): {c('select_photo_mom_daughter')}\n"
            f"- Оплачено пакетов: {mom_stats['paid_packages']}\n"
            f"- Сгенерировано фото: {mom_stats['generated_photos']}\n"
            f"- Завершено фотосессий: {mom_stats['completed_packages']}\n"
            f"- Выручка: {mom_stats['revenue_kopecks'] // 100},{mom_stats['revenue_kopecks'] % 100:02d} ₽\n\n"
            "🐰 Фотосессия «С кроликом»:\n"
            f"- Выбор сюжета (клики): {c('select_photo_rabbit')}\n"
            f"- Оплачено пакетов: {rabbit_stats['paid_packages']}\n"
            f"- Сгенерировано фото: {rabbit_stats['generated_photos']}\n"
            f"- Завершено фотосессий: {rabbit_stats['completed_packages']}\n"
            f"- Выручка: {rabbit_stats['revenue_kopecks'] // 100},{rabbit_stats['revenue_kopecks'] % 100:02d} ₽\n\n"
            "👩‍👧 Мама + дочка — 690 ₽ / 5 фото:\n"
            f"- Выбор сюжета (клики): {c('select_photo_mom_daughter_5')}\n"
            f"- Оплачено пакетов: {mom_five_stats['paid_packages']}\n"
            f"- Сгенерировано фото: {mom_five_stats['generated_photos']}\n"
            f"- Завершено фотосессий: {mom_five_stats['completed_packages']}\n"
            f"- Выручка: {mom_five_stats['revenue_kopecks'] // 100},{mom_five_stats['revenue_kopecks'] % 100:02d} ₽\n\n"
            "💃 Женщина в красном — 690 ₽ / 5 фото:\n"
            f"- Выбор сюжета (клики): {c('select_photo_woman_red')}\n"
            f"- Оплачено пакетов: {woman_red_stats['paid_packages']}\n"
            f"- Сгенерировано фото: {woman_red_stats['generated_photos']}\n"
            f"- Завершено фотосессий: {woman_red_stats['completed_packages']}\n"
            f"- Выручка: {woman_red_stats['revenue_kopecks'] // 100},{woman_red_stats['revenue_kopecks'] % 100:02d} ₽\n\n"
            "🎂 Студия — День рождения девочка — 590 ₽ / 3 фото:\n"
            f"- Выбор сюжета (клики): {c('select_photo_birthday_girl')}\n"
            f"- Оплачено пакетов: {birthday_girl_stats['paid_packages']}\n"
            f"- Сгенерировано фото: {birthday_girl_stats['generated_photos']}\n"
            f"- Завершено фотосессий: {birthday_girl_stats['completed_packages']}\n"
            f"- Выручка: {birthday_girl_stats['revenue_kopecks'] // 100},{birthday_girl_stats['revenue_kopecks'] % 100:02d} ₽\n\n"
            "👑 Эксклюзив (ручная работа):\n"
            f"- Клики по кнопке: {c('click_custom_order')}\n"
            f"- Отправлено заявок: {c('submit_custom_order')}\n\n"
            f"🛠 Админ (тесты): Сгенерировано {admin['total_generations'] if admin else 0}, "
            f"Покупок {admin['total_purchases'] if admin else 0}."
        )

    def generation_fix_keyboard():
        return InlineKeyboardBuilder().row(
            CallbackButton(text='🚀 Старт', payload='open_main_menu')
        ).row(LinkButton(text='Написать в поддержку', url=SUPPORT_URL)).as_markup()

    @router.message_created(Command('broadcast_generation_fix'))
    async def broadcast_generation_fix(event: MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        if broadcast_lock.locked():
            await _reply(event, 'Рассылка уже выполняется. Дождитесь завершения.')
            return
        try:
            ids = parse_fix_notice_audience(event.message.body.text or '')
        except ValueError:
            await _reply(event, 'Используйте /broadcast_generation_fix MAX_ID MAX_ID ... '
                         '(до 500 получателей). Общая рассылка всем пользователям не запускается.')
            return
        async with broadcast_lock:
            eligible = await prepare_fix_notice_audience(ids, admin_user_id=admin_user_id)
            counts = await fix_notice_counts()
            sent = await _reply(event, GENERATION_FIX_TEXT, attachments=[generation_fix_keyboard()])
            if sent is None:
                return
            pending = counts.get('pending', 0)
            text = (f'Предпросмотр рассылки об исправлениях. Выбрано ID: {len(ids)}. '
                    f'Доступны по базе: {eligible}. Ожидают отправки: {pending}. '
                    f'Уже отправлено: {counts.get("sent", 0)}. '
                    f'Требуют проверки доставки: {counts.get("sending", 0) + counts.get("uncertain", 0)}.\n'
                    'Этот предпросмотр не отправляет уведомления клиентам. '
                    'Перед отправкой активность проверяется повторно.')
            kwargs = {}
            if pending:
                kwargs['attachments'] = [InlineKeyboardBuilder().row(CallbackButton(
                    text=f'Отправить уведомление ({pending})', payload='broadcast_generation_fix_send'
                )).as_markup()]
            await _reply(event, text, **kwargs)

    @router.message_callback(F.callback.payload == 'broadcast_generation_fix_send')
    async def broadcast_generation_fix_send(event: MessageCallback):
        if (admin_user_id is None or event.get_ids()[1] != admin_user_id
                or getattr(getattr(event.callback, 'user', None), 'is_bot', False)):
            return
        if event.message is None:
            await event.ack(notification='Отправьте команду рассылки заново для предпросмотра.')
            return
        if broadcast_lock.locked():
            await event.ack(notification='Рассылка уже выполняется.')
            return
        await event.ack(notification='Начинаю адресную рассылку…')
        stopped = False
        async with broadcast_lock:
            for user_id in await pending_fix_notice_recipients():
                if not await claim_fix_notice_recipient(user_id):
                    continue
                try:
                    sent = await event.bot.send_message(user_id=user_id, text=GENERATION_FIX_TEXT,
                                                        attachments=[generation_fix_keyboard()])
                    if sent is None:
                        await finish_fix_notice_recipient(user_id, 'uncertain')
                    else:
                        await finish_fix_notice_recipient(user_id, 'sent')
                except asyncio.CancelledError:
                    # 'sending' survives a restart; it is not silently resent.
                    raise
                except Exception as exc:
                    await log_max_error(exc, logger)
                    status = max_error_status(exc)
                    if status == 403:
                        await finish_fix_notice_recipient(user_id, 'inactive')
                        try:
                            await mark_user_inactive(user_id)
                        except Exception:
                            logger.exception('Не удалось отметить недоступность получателя уведомления %s', user_id)
                    elif status in {401, 429}:
                        await finish_fix_notice_recipient(user_id, 'pending')
                        stopped = True
                        break
                    else:
                        await finish_fix_notice_recipient(user_id, 'uncertain')
                await asyncio.sleep(0.1)
            counts = await fix_notice_counts()
        title = 'Рассылка остановлена' if stopped else 'Рассылка завершена'
        await _reply(event, f'{title}. Подтверждено отправлено всего: {counts.get("sent", 0)}. '
                     f'Пропущены или недоступны: {counts.get("inactive", 0)}. Ожидают: {counts.get("pending", 0)}. '
                     f'Требуют проверки доставки: {counts.get("sending", 0) + counts.get("uncertain", 0)}.')

    @router.message_created(Command("broadcast"))
    async def broadcast(event: MessageCreated) -> None:
        from privacy.marketing_gate import MessageKind, allows_max_message

        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        parts = (event.message.body.text or "").split(maxsplit=1)
        if len(parts) != 2 or not parts[1].strip() or len(parts[1]) > 4000:
            await _reply(event, "Используйте /broadcast текст сообщения (до 4000 символов).")
            return
        if broadcast_lock.locked():
            await _reply(event, "Рассылка уже выполняется. Дождитесь завершения.")
            return
        async with broadcast_lock:
            recipients = await get_active_user_ids()
            sent = blocked = failed = 0
            stopped = False
            for user_id in recipients:
                from max_subject_requests import permits

                if not await permits(user_id):
                    continue
                # Пользователь мог стать недоступен уже после получения списка.
                user = await get_user(user_id)
                if user is None or not user["is_active"]:
                    continue
                try:
                    if not await allows_max_message(user_id, MessageKind.UNKNOWN):
                        continue
                    await event.bot.send_message(user_id=user_id, text=parts[1])
                    sent += 1
                except Exception as exc:
                    await log_max_error(exc, logger)
                    status = max_error_status(exc)
                    if status == 403:
                        await mark_user_inactive(user_id)
                        blocked += 1
                    else:
                        failed += 1
                        if status in {401, 429}:
                            stopped = True
                            break
                await asyncio.sleep(0.1)
            title = "Рассылка остановлена" if stopped else "Рассылка завершена"
            await _reply(event, f"{title}. Отправлено: {sent}. "
                         f"Недоступны (403): {blocked}. Ошибок: {failed}.")

    async def promo_image_credit_notice(event):
        user=await get_user(event.get_ids()[1])
        if user and user['promo_image_balance']>0 and user['balance']==0:
            await _reply(event,promo1111.IMAGE_ONLY)

    async def animation_example(event):
        path=EXAMPLES_DIR/promo1111.ANIMATION_EXAMPLE
        if not path.is_file():
            await _reply(event,'Пример скоро появится')
            return
        try:
            video=await event.bot.upload_media(InputMedia(path=str(path),type=UploadType.VIDEO))
            await _reply(event,'✨ Пример оживления фотографии',attachments=[video])
        except Exception:
            logger.exception('Не удалось показать пример оживления фото:')
            await _reply(event,'Пример скоро появится')

    async def promo1111_messages(bot):
        photos=[]
        for name in START_EXAMPLE_FILES[:4]:
            path=EXAMPLES_DIR/name
            if not path.is_file(): raise FileNotFoundError(name)
            media=await bot.upload_media(InputMedia(path=str(path),type=UploadType.IMAGE))
            if not isinstance(media.payload.token,str) or not media.payload.token.strip():
                raise RuntimeError('MAX не вернул токен примера.')
            photos.append(media)
        messages=[('✨ Примеры изображений',photos)]
        path=EXAMPLES_DIR/promo1111.ANIMATION_EXAMPLE
        if path.is_file():
            video=await bot.upload_media(InputMedia(path=str(path),type=UploadType.VIDEO))
            if not isinstance(video.payload.token,str) or not video.payload.token.strip():
                raise RuntimeError('MAX не вернул токен видео.')
            messages.append(('✨ Пример оживления фотографии',[video]))
        else:
            messages.append(('Пример скоро появится',[]))
        messages.append((promo1111.TEXT,[navigation_keyboard((('🚀 Открыть меню','open_promo_menu'),))]))
        return messages

    @router.message_created(Command('broadcast_1111_preview'))
    async def broadcast_1111_preview(event: MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id: return
        if not promo1111.open_now():
            await _reply(event,promo1111.EXPIRED); return
        try:
            for text,attachments in await promo1111_messages(event.bot):
                if not promo1111.open_now(): raise PromoUnavailableError(promo1111.EXPIRED)
                if await _reply(event,text,attachments=attachments) is None:
                    raise RuntimeError('MAX не подтвердил пример.')
                await asyncio.sleep(0.5)
            await promo1111.progress(admin_user_id,3,activate=True)
        except Exception:
            logger.exception('Не удалось показать акцию 11.11:')
            await _reply(event,'Не удалось показать анонс. Проверьте первые 4 файла главного меню в examples.')

    @router.message_created(Command('broadcast_1111'))
    async def broadcast_1111(event: MessageCreated):
        from privacy.marketing_gate import fingerprint_media, send_marketing

        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id: return
        if not promo1111.open_now():
            await _reply(event,promo1111.EXPIRED); return
        if broadcast_lock.locked():
            await _reply(event,'Рассылка уже выполняется. Дождитесь завершения.'); return
        async with broadcast_lock:
            try:
                photo_paths = tuple(EXAMPLES_DIR / name for name in START_EXAMPLE_FILES[:4])
                video_path = EXAMPLES_DIR / promo1111.ANIMATION_EXAMPLE
                paths = (*photo_paths, video_path if video_path.is_file() else None)
                fingerprints = await asyncio.to_thread(fingerprint_media, *paths)
                messages=await promo1111_messages(event.bot)
                if fingerprints != await asyncio.to_thread(fingerprint_media, *paths):
                    raise ValueError('Campaign media changed during upload.')
                part_sources = (fingerprints[:4], fingerprints[4:] if paths[-1] else (), ())
            except Exception:
                logger.exception('Не удалось подготовить рассылку 11.11:')
                await _reply(event,'Рассылка отменена: проверьте первые 4 фото главного меню в examples. Подписчикам ничего не отправлено.'); return
            success=failed=0; stopped=False
            for user_id in await get_active_user_ids():
                try:
                    row=await promo1111.recipient(user_id)
                    if row and row['completed']: continue
                    user=await get_user(user_id)
                    if not user or not user['is_active']: continue
                    for index,(text,attachments) in enumerate(messages):
                        if row and index<row['next_message']: continue
                        if not promo1111.open_now(): raise PromoUnavailableError(promo1111.EXPIRED)
                        sent = await send_marketing(event.bot, user_id=user_id, campaign='promo-1111-2026',
                                                    part=index, text=text, attachments=attachments,
                                                    media_sources=part_sources[index])
                        if sent.deferred:
                            break
                        if not sent.confirmed: raise RuntimeError('MAX не подтвердил рассылку.')
                        await promo1111.progress(user_id,index+1,activate=index==len(messages)-1)
                        await asyncio.sleep(0.5)
                    else:
                        success+=1
                except Exception as exc:
                    failed+=1
                    logger.error('Рассылка 11.11: ошибка получателя %s (%s)',user_id,type(exc).__name__)
                    status=max_error_status(exc)
                    if status==403:
                        try:
                            await mark_user_inactive(user_id)
                        except Exception:
                            logger.exception('Рассылка 11.11: не удалось отметить недоступного пользователя %s',user_id)
                    if status in (401,429) or not promo1111.open_now():
                        stopped=True; break
                    await asyncio.sleep(0.5)
            title='⏸ Рассылка остановлена.' if stopped else '✅ Рассылка завершена.'
            await _reply(event,f'{title} Успешно: {success}, Ошибок: {failed}')

    async def broadcast_update_messages(bot):
        # Upload once before the first subscriber; keep image and video messages separate.
        files = [(name, UploadType.IMAGE) for name in BROADCAST_UPDATE_PHOTOS]
        files += [(name, UploadType.VIDEO) for name, _ in BROADCAST_UPDATE_VIDEOS]
        for name, _ in files:
            if not (EXAMPLES_DIR / name).is_file():
                raise FileNotFoundError(name)
        uploaded = []
        for name, media_type in files:
            media = await bot.upload_media(InputMedia(path=str(EXAMPLES_DIR / name), type=media_type))
            if not isinstance(media.payload.token, str) or not media.payload.token.strip():
                raise RuntimeError('MAX вернул пустой media token для ' + name)
            uploaded.append(media)
        keyboard = navigation_keyboard((('🚀 Старт', 'open_main_menu'),))
        photo_count = len(BROADCAST_UPDATE_PHOTOS)
        messages = [(BROADCAST_UPDATE_TEXT, [*uploaded[:photo_count], keyboard])]
        for media, (_, caption) in zip(uploaded[photo_count:], BROADCAST_UPDATE_VIDEOS):
            messages.append((caption, [media, keyboard]))
        return messages

    @router.message_created(Command('broadcast_update_preview'))
    async def broadcast_update_preview(event: MessageCreated) -> None:
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        try:
            messages = await broadcast_update_messages(event.bot)
            for text, attachments in messages:
                if await _reply(event, text, attachments=attachments) is None:
                    raise RuntimeError('MAX не подтвердил отправку примера рассылки.')
        except Exception:
            logger.exception('Не удалось подготовить пример рассылки:')
            await _reply(event, 'Не удалось показать рассылку. Проверьте все 6 файлов в examples и логи.')

    @router.message_created(Command('broadcast_update'))
    async def broadcast_update(event: MessageCreated) -> None:
        from privacy.marketing_gate import fingerprint_media, send_marketing

        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        if broadcast_lock.locked():
            await _reply(event, 'Рассылка уже выполняется. Дождитесь завершения.')
            return
        async with broadcast_lock:
            users = await get_active_user_ids()
            if not users:
                await _reply(event, '✅ Рассылка завершена! Успешно: 0, Ошибок: 0')
                return
            try:
                paths = tuple(EXAMPLES_DIR / name for name in (*BROADCAST_UPDATE_PHOTOS,
                              *(video for video, _ in BROADCAST_UPDATE_VIDEOS)))
                fingerprints = await asyncio.to_thread(fingerprint_media, *paths)
                messages = await broadcast_update_messages(event.bot)
                if fingerprints != await asyncio.to_thread(fingerprint_media, *paths):
                    raise ValueError('Campaign media changed during upload.')
                photo_count = len(BROADCAST_UPDATE_PHOTOS)
                part_sources = [fingerprints[:photo_count]]
                for index in range(photo_count, len(paths)):
                    part_sources.append(fingerprints[index:index + 1])
            except Exception:
                logger.exception('Не удалось загрузить примеры обновления:')
                await _reply(event, 'Рассылка отменена: не удалось загрузить все 6 примеров. '
                             'Проверьте examples и логи. Подписчикам ничего не отправлено.')
                return
            await _reply(event, f'🚀 Начинаю рассылку обновления для {len(users)} пользователей...')
            success_count = failed_count = 0
            stopped = False
            for user_id in users:
                try:
                    user = await get_user(user_id)
                    if user is None or not user['is_active']:
                        continue
                    for index, (text, attachments) in enumerate(messages):
                        sent = await send_marketing(event.bot, user_id=user_id, campaign='update-announcement-v1',
                                                    part=index, text=text, attachments=attachments,
                                                    media_sources=part_sources[index])
                        if sent.deferred:
                            break
                        if not sent.confirmed:
                            raise RuntimeError('MAX не подтвердил отправку части анонса.')
                        await asyncio.sleep(0.5)
                    else:
                        success_count += 1
                except Exception as exc:
                    failed_count += 1
                    logger.exception('Ошибка отправки обновления пользователю %s:', user_id)
                    status = max_error_status(exc)
                    if status == 403:
                        try:
                            await mark_user_inactive(user_id)
                        except Exception:
                            logger.exception('Не удалось отметить пользователя %s недоступным:', user_id)
                    elif status in {401, 429}:
                        stopped = True
                        break
                    await asyncio.sleep(0.5)
            title = '⏸ Рассылка остановлена' if stopped else '✅ Рассылка завершена'
            await _reply(event, f'{title}! Успешно: {success_count}, Ошибок: {failed_count}')

    async def segmented_broadcast(event: MessageCreated, *, has_generated: bool) -> None:
        from privacy.marketing_gate import fingerprint_media, send_marketing

        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        if broadcast_lock.locked():
            await _reply(event, "Рассылка уже выполняется. Дождитесь завершения.")
            return
        async with broadcast_lock:
            recipients = await get_users_by_activity(has_generated=has_generated)
            segment = "сгенерировавших" if has_generated else "новых"
            await _reply(event, f"🚀 Начинаю рассылку для {len(recipients)} {segment} пользователей...")
            if not recipients:
                await _reply(event, "✅ Рассылка завершена! Успешно: 0, Ошибок: 0.")
                return
            # Полный альбом обязателен. Загружаем один раз и переиспользуем токены.
            examples = []
            try:
                paths = tuple(EXAMPLES_DIR / filename for filename in BROADCAST_EXAMPLE_FILES)
                fingerprints = await asyncio.to_thread(fingerprint_media, *paths)
                for filename in BROADCAST_EXAMPLE_FILES:
                    path = EXAMPLES_DIR / filename
                    if not path.is_file():
                        raise FileNotFoundError(filename)
                    image = await event.bot.upload_media(InputMedia(path=str(path), type=UploadType.IMAGE))
                    if not isinstance(image.payload.token, str) or not image.payload.token.strip():
                        raise RuntimeError("MAX вернул пустой media token.")
                    examples.append(image)
                if fingerprints != await asyncio.to_thread(fingerprint_media, *paths):
                    raise ValueError('Campaign media changed during upload.')
            except Exception as exc:
                await log_max_error(exc, logger)
                await _reply(event, "Рассылка отменена: не удалось загрузить все 4 примера. Проверьте examples и логи.")
                return
            keyboard = InlineKeyboardBuilder()
            keyboard.row(CallbackButton(
                text="Купить 3 генерации за 149 ₽" if has_generated else "Попробовать бесплатно",
                payload="buy_promo_149" if has_generated else "open_main_menu",
            ))
            attachments = [*examples, keyboard.as_markup()]
            text = (
                "🎁 Мы обновили наш бот! Теперь доступно 5 новогодних открыток, Хэллоуин и элегантный День рождения!\n\n"
                "А для вас действует специальное предложение: **3 генерации за 149 ₽** (вместо 199 ₽).\n\n"
                "⏳ Цена действует 24 часа, но купленные генерации можно использовать в любое время и на любые картинки!\n\n"
                "Посмотрите новые примеры ниже 👇"
            ) if has_generated else (
                "✨ У нас появились новые волшебные открытки! Теперь можно создать Новогоднюю сказку, Хэллоуин или элегантное поздравление с вашим лицом.\n\n"
                "🎨 Первая открытка — бесплатно!\n\nПосмотрите новые примеры ниже 👇"
            )
            campaign_id = uuid4().hex
            success_count = failed_count = 0
            for user_id in recipients:
                from max_subject_requests import permits

                if not await permits(user_id):
                    continue
                try:
                    user = await get_user(user_id)
                    if user is None or not user["is_active"] or (user["total_generations"] > 0) != has_generated:
                        continue
                    if has_generated:
                        await start_broadcast_promo(user_id, campaign_id)
                    # Четыре фото и кнопка отправляются одним сообщением.
                    campaign = 'segmented-generated-v1' if has_generated else 'segmented-new-v1'
                    sent = await send_marketing(event.bot, user_id=user_id, campaign=campaign, text=text,
                                                attachments=attachments, parse_mode=ParseMode.MARKDOWN,
                                                media_sources=fingerprints)
                    if sent.deferred:
                        continue
                    if not (sent.confirmed or sent.legacy):
                        raise RuntimeError('MAX не подтвердил рассылку.')
                    success_count += 1
                except Exception as exc:
                    failed_count += 1
                    logger.error(f"Ошибка отправки пользователю {user_id}: {exc}")
                    await log_max_error(exc, logger)
                    if max_error_status(exc) == 403:
                        try:
                            await mark_user_inactive(user_id)
                        except Exception as marking_error:
                            logger.error("Не удалось отметить пользователя %s недоступным: %s", user_id, marking_error)
                await asyncio.sleep(0.5)
            await _reply(event, f"✅ Рассылка завершена! Успешно: {success_count}, Ошибок: {failed_count}.")

    @router.message_created(Command("broadcast_gen"))
    async def broadcast_gen(event: MessageCreated) -> None:
        await segmented_broadcast(event, has_generated=True)

    @router.message_created(Command("broadcast_nogen"))
    async def broadcast_nogen(event: MessageCreated) -> None:
        await segmented_broadcast(event, has_generated=False)

    @router.message_created(Command("broadcast_reminder"))
    async def broadcast_reminder(event: MessageCreated) -> None:
        from privacy.marketing_gate import send_marketing

        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        if broadcast_lock.locked():
            await _reply(event, "Рассылка уже выполняется. Дождитесь завершения.")
            return
        async with broadcast_lock:
            recipients = await get_users_for_reminder()
            await _reply(event, f"⏳ Начинаю рассылку напоминаний для {len(recipients)} пользователей...")
            keyboard = InlineKeyboardBuilder().row(CallbackButton(
                text="Купить 3 генерации за 149 ₽", payload="buy_promo_149",
            )).as_markup()
            text = (
                "⏳ Напоминаем! Специальное предложение (3 генерации за 149 ₽) сгорит через 2-3 часа!\n\n"
                "Не упустите шанс создать красивые открытки для себя и близких. "
                "Купленные генерации останутся с вами навсегда, вы сможете использовать их, когда захотите."
            )
            success = failed = 0
            for user_id in recipients:
                from max_subject_requests import permits

                if not await permits(user_id):
                    continue
                try:
                    user = await get_user(user_id)
                    # Пока шла рассылка, скидку могли использовать или пользователь мог заблокировать бота.
                    if user is None or not user["is_active"] or not await is_promo_active(user_id):
                        continue
                    sent = await send_marketing(event.bot, user_id=user_id, campaign='promo-reminder-v1',
                                                text=text, attachments=[keyboard])
                    if sent.deferred:
                        continue
                    if not (sent.confirmed or sent.legacy):
                        raise RuntimeError('MAX не подтвердил рассылку.')
                    success += 1
                except Exception as exc:
                    failed += 1
                    logger.error(f"Ошибка отправки пользователю {user_id}: {exc}")
                    await log_max_error(exc, logger)
                    if max_error_status(exc) == 403:
                        try:
                            await mark_user_inactive(user_id)
                        except Exception as marking_error:
                            logger.error("Не удалось отметить пользователя %s недоступным: %s", user_id, marking_error)
                await asyncio.sleep(0.5)
            await _reply(event, f"✅ Напоминания отправлены! Успешно: {success}, Ошибок: {failed}")

    async def send_menu_examples(event, filenames) -> bool:
        examples = []
        for filename in filenames:
            try:
                path = EXAMPLES_DIR / filename
                if not path.is_file():
                    if filename in NEWYEAR_RESULT_EXAMPLE_FILES:
                        continue
                    raise FileNotFoundError(filename)
                image = await event.bot.upload_media(InputMedia(path=str(path), type=UploadType.IMAGE))
                if not isinstance(image.payload.token, str) or not image.payload.token.strip():
                    raise RuntimeError("MAX вернул пустой media token.")
                examples.append(image)
            except Exception as exc:
                logger.error("Не удалось загрузить пример %s: %s", filename, exc)
        if examples:
            try:
                await send_start_album(event, examples)
                return True
            except Exception as exc:
                logger.error("Не удалось отправить альбом примеров: %s", exc)
        return False

    async def send_cartoon_video_examples(event) -> None:
        failed = False
        for filename in CARTOON_EXAMPLE_FILES:
            try:
                path = EXAMPLES_DIR / filename
                if not path.is_file():
                    raise FileNotFoundError(path)
                video = await event.bot.upload_media(InputMedia(path=str(path), type=UploadType.VIDEO))
                if video.type != 'video' or not isinstance(video.payload.token, str) or not video.payload.token.strip():
                    raise RuntimeError('MAX не вернул корректное video-вложение.')
                await _reply(event, 'Пример мульт-открытки:', attachments=[video])
            except Exception:
                failed = True
                logger.exception('Не удалось отправить видео-пример %s:', filename)
        if failed:
            try:
                await _reply(event, 'Видео-примеры временно недоступны')
            except Exception:
                logger.exception('Не удалось отправить сообщение о недоступности видео-примеров:')

    async def send_welcome_message(
        event: MessageCreated | MessageCallback | BotStarted, context: MemoryContext,
        *, payload: str | None = None, timestamp_ms: int | None = None,
    ) -> None:
        user_id = event.user.user_id if isinstance(event, BotStarted) else event.get_ids()[1]
        if user_id is None:
            await _reply(event, "Не удалось определить пользователя.")
            return
        from max_web_attribution import parse as parse_site_start

        message = getattr(event, 'message', None)
        private_start = isinstance(event, BotStarted) or (
            isinstance(event, MessageCreated) and getattr(getattr(message, 'recipient', None), 'chat_type', None) == 'dialog')
        website_marker = isinstance(payload, str) and payload.strip().startswith('site_')
        website = parse_site_start(payload.strip()) if private_start and website_marker else None
        if website_marker and not website:
            payload = None
        await record_first_start(user_id, payload, timestamp_ms=timestamp_ms if website or isinstance(event, BotStarted) else None)
        await save_yclid(user_id, website.yclid if website else extract_yclid(payload))
        trial_granted = await grant_free_trial(user_id)
        if website:
            if await context.get_state() in (PosterStates.generating, PosterStates.cartoon_generating,
                                             PosterStates.waiting_for_audio_generation):
                await _reply(event, 'Текущая генерация ещё не завершена. Пожалуйста, подождите.')
                return
            if website.destination != 'general':
                await open_website_service(event, context, website.destination, user_id)
                if trial_granted:
                    await _reply(event, "Вам начислен 1 бесплатный кредит!")
                return
        if private_start and (not payload or website):
            continuation = await checkout_continuation(context)
            if continuation:
                await _reply(event, 'Фото и настройки открытки сохранены. Когда оплата подтвердится, нажмите «Продолжить открытку».',
                             attachments=[navigation_keyboard((continuation, NEWYEAR_HOME_BUTTON))])
                return
        await context.clear()
        await context.set_state(PosterStates.waiting_for_mode)
        if isinstance(payload, str) and payload.startswith("share_"):
            await _reply(event, RETIRED_SHARE_TEXT, attachments=[create_own_keyboard()])
            if trial_granted:
                await _reply(event, "Вам начислен 1 бесплатный кредит!")
            return
        from commercial_recovery import allowed
        if allowed('ded_moroz') and isinstance(payload,str) and payload.startswith('dm_paid_'):
            from ded_moroz import enter
            await enter(event,context,admin_user_id,payment_key=payload.removeprefix('dm_paid_'));return
        if allowed('ded_moroz') and payload=='ded_moroz':
            from ded_moroz_sales import offer
            await offer(event,admin=admin_user_id);return
        if allowed('ded_moroz') and not isinstance(event,MessageCallback) and user_id!=admin_user_id:
            from ded_moroz_sales import claim
            active=await claim(user_id,admin_user_id)
            if active:
                from ded_moroz import enter
                await enter(event,context,admin_user_id,key=active['id']);return
        try:
            path = EXAMPLES_DIR / MAIN_SCREEN_IMAGE
            if not path.is_file():
                raise FileNotFoundError(path)
            image = await event.bot.upload_media(InputMedia(path=str(path), type=UploadType.IMAGE))
            if not isinstance(image.payload.token, str) or not image.payload.token.strip():
                raise RuntimeError('MAX вернул пустой media token приветствия.')
            await _reply(event, attachments=[image])
        except Exception:
            logger.exception('Не удалось отправить картинку приветствия %s:', MAIN_SCREEN_IMAGE)
        await _reply(event, text=WELCOME_TEXT+('\n\n'+friday.NOTICE if friday.active() else ''), attachments=[main_keyboard()])
        if trial_granted:
            await _reply(event, "Вам начислен 1 бесплатный кредит!")

    @router.bot_started()
    async def bot_started(event: BotStarted, context: MemoryContext) -> None:
        if not event.user.is_bot:
            logger.info("Получено bot_started: отправляю приветствие пользователю %s", event.user.user_id)
            await send_welcome_message(event, context, payload=event.payload, timestamp_ms=event.timestamp)

    @router.message_created(CommandStart())
    async def start(event: MessageCreated, context: MemoryContext) -> None:
        if not is_bot_message(event):
            body = event.message.body
            parts = ((body.text or "").split(maxsplit=1) if body else [])
            await send_welcome_message(event, context, timestamp_ms=getattr(event, 'timestamp', None),
                                       payload=parts[1].strip() if len(parts) > 1 else getattr(event, "payload", None))

    async def open_website_service(event, context, destination, user_id):
        screens = {'postcards': 'cat_cards', 'vision-board': 'cat_vision', 'songs': 'cat_audio',
                   'photosessions': 'cat_photo'}
        if destination in screens:
            await show_category_menu(event, context, screens[destination])
        elif destination == 'photosessions-new-year':
            await increment_counter('click_photo_ny', user_id=user_id)
            await show_photo_tariffs(event, context, 'photo_style_ny')
        elif destination == 'musical-postcards':
            await open_music_menu(event, context)
        elif destination == 'animation':
            await show_animation_menu(event, context, user_id)
        elif destination == 'cartoons':
            await show_cartoon_menu(event, context, user_id)
        elif destination in ('custom-order', 'multstudio'):
            await increment_counter('click_custom_order', user_id=user_id)
            await show_custom_order(event, context)
        elif destination in ('ded-moroz', 'ded-moroz-family'):
            from commercial_recovery import allowed

            if not allowed('ded_moroz'):
                await _reply(event, 'Поздравления Деда Мороза временно недоступны.', attachments=[main_keyboard()])
            elif destination == 'ded-moroz-family':
                from ded_moroz_family import entry

                await increment_counter('click_ded_moroz_family', user_id=user_id)
                await entry(event, context, admin_user_id)
            else:
                from ded_moroz_sales import offer

                await increment_counter('click_ded_moroz', user_id=user_id)
                await context.clear()
                await context.set_state(PosterStates.waiting_for_mode)
                await offer(event, admin=admin_user_id)

    @router.message_callback(F.callback.payload.in_({"open_main_menu", "back_to_main", "open_promo_menu", "black_friday_menu"}))
    async def open_main_menu(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Отправьте /start, чтобы открыть меню.")
            return
        await event.ack(notification="Открываю меню…")
        if event.callback.payload == 'black_friday_menu':
            await increment_counter('black_friday_click',user_id=event.get_ids()[1])
        if event.callback.payload == 'open_promo_menu':
            user_id = event.get_ids()[1]
            if user_id is None:
                return
            await increment_counter('promo_1111_click', user_id=user_id)
        await send_welcome_message(event, context)

    @router.message_callback(F.callback.payload.in_({'cat_ded_moroz_family','dm_family_launch'}))
    async def ded_moroz_family_menu(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Семейное поздравление')
        user=event.get_ids()[1]
        if user is None or event.message is None:return
        await increment_counter('click_ded_moroz_family',user_id=user)
        if event.callback.payload=='dm_family_launch':await increment_counter('dm_family_launch_click',user_id=user)
        from ded_moroz_family import entry
        await entry(event,context,admin_user_id)

    @router.message_callback(F.callback.payload=='dm_family_start')
    async def ded_moroz_family_start(event:MessageCallback,context:MemoryContext):
        await event.ack(notification='Количество детей')
        if event.get_ids()[1] is None or event.message is None:return
        from ded_moroz_family import count_buttons
        from ded_moroz_sales import enabled,family_price_at
        if not enabled() or family_price_at() is None:
            await _reply(event,'Новые семейные поздравления сейчас недоступны.');return
        b=await count_buttons(context)
        await _reply(event,'👧👦 Сколько детей поздравим? После выбора выставим счёт. Данные детей заполним после оплаты.',attachments=[b.as_markup()])

    @router.message_callback(F.callback.payload.startswith('dm_family_paid:') | F.callback.payload.startswith('dm_family_count:') | F.callback.payload.startswith('dm_family_field:') | F.callback.payload.startswith('dm_family_confirm:') | F.callback.payload.startswith('dm_family_no_photo:'))
    async def ded_moroz_family_action(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Семейное поздравление')
        if event.get_ids()[1] is None or event.message is None:return
        from ded_moroz_family import callback
        try:await callback(event,context,admin_user_id,payments=payments)
        except ValueError as exc:await _reply(event,str(exc))
        except Exception:
            logger.exception('Не удалось обработать семейное поздравление')
            await _reply(event,'Не удалось завершить обработку. Данные сохранены; откройте раздел снова.')

    @router.message_callback(F.callback.payload == 'cat_ded_moroz')
    async def ded_moroz_menu(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Поздравление Деда Мороза')
        user_id = event.get_ids()[1]
        if event.message is None or user_id is None:
            return
        await increment_counter('click_ded_moroz', user_id=user_id)
        await context.clear();await context.set_state(PosterStates.waiting_for_mode)
        from ded_moroz_sales import offer
        await offer(event,admin=admin_user_id)

    @router.message_callback(F.callback.payload.startswith('dm_open:') | F.callback.payload.startswith('dm_single_new:'))
    async def ded_moroz_order_action(event: MessageCallback,context:MemoryContext):
        await event.ack(notification='Поздравление Деда Мороза')
        user=event.get_ids()[1]
        if user is None:return
        from ded_moroz import begin,enter
        action,key=event.callback.payload.split(':',1)
        if not re.fullmatch(r'[a-f0-9]{32}',key):return
        if action=='dm_single_new':
            if admin_user_id is None or user!=admin_user_id:return
            row=await begin(user,new=True,creation_key='single:'+key)
            key=row['id']
        await enter(event,context,admin_user_id,key=key)

    @router.message_callback(F.callback.payload.in_({'dm_start','dm_another','dm_continue','dm_launch_start'}))
    async def ded_moroz_start(event: MessageCallback,context:MemoryContext):
        await event.ack(notification='Мастерская Деда Мороза')
        if event.get_ids()[1] is None:return
        from ded_moroz_sales import start
        try:
            if event.callback.payload=='dm_launch_start':await increment_counter('dm_launch_click',user_id=event.get_ids()[1])
            if event.callback.payload=='dm_continue':
                from ded_moroz import enter
                await enter(event,context,admin_user_id)
            else:await start(event,context,admin_user_id,payments,new=event.callback.payload=='dm_another')
        except Exception:
            logger.exception('Не удалось открыть заказ Деда Мороза')
            await _reply(event,'Сейчас не удалось открыть заказ. Если оплата уже прошла, повторно платить не нужно — нажмите «Продолжить» позже.')

    @router.message_created(Command('dm_test'))
    async def ded_moroz_test(event:MessageCreated,context:MemoryContext):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from ded_moroz import enter
        await enter(event,context,admin_user_id)

    @router.message_callback(F.callback.payload=='dm_test')
    async def ded_moroz_test_callback(event:MessageCallback,context:MemoryContext):
        await event.ack(notification='Мастерская Деда Мороза')
        if admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from ded_moroz import enter
        await enter(event,context,admin_user_id)

    @router.message_callback(F.callback.payload.startswith('dm_share:') | F.callback.payload.startswith('dm_review:') | F.callback.payload.startswith('dm_mobile:'))
    async def ded_moroz_result_action(event:MessageCallback,context:MemoryContext):
        await event.ack(notification='Поздравление')
        from ded_moroz_customer import action
        await action(event,context,admin_user_id,Config.from_env())

    @router.message_created(Command('dm_last'))
    async def ded_moroz_last(event:MessageCreated):
        if is_bot_message(event):return
        from ded_moroz_customer import last_result
        await last_result(event,admin_user_id,Config.from_env())

    @router.message_callback(F.callback.payload=='dm_last')
    async def ded_moroz_last_callback(event:MessageCallback):
        await event.ack(notification='Готовое поздравление')
        from ded_moroz_customer import last_result
        await last_result(event,admin_user_id,Config.from_env())

    @router.message_created(PosterStates.ded_moroz_review)
    async def ded_moroz_review(event:MessageCreated,context:MemoryContext):
        if is_bot_message(event):return
        from ded_moroz_customer import review
        await review(event,context,admin_user_id)

    @router.message_created(Command('broadcast_black_friday_preview'))
    @router.message_created(Command('broadcast_black_friday'))
    async def broadcast_black_friday_preview(event: MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from black_friday_broadcast import preview
        await preview(event,confirm=(event.message.body.text or '').split()[0]=='/broadcast_black_friday')

    @router.message_created(Command('broadcast_black_friday_status'))
    async def broadcast_black_friday_status(event: MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from black_friday_broadcast import report
        await report(event)

    @router.message_callback(F.callback.payload=='black_friday_broadcast_confirm')
    async def black_friday_broadcast_confirm(event: MessageCallback):
        if admin_user_id is None or event.get_ids()[1]!=admin_user_id:
            await event.ack(notification='Недоступно.');return
        await event.ack(notification='Начинаю рассылку…')
        from black_friday_broadcast import send
        try:await send(event,broadcast_lock)
        except Exception:
            logger.exception('Рассылка Чёрной пятницы остановлена:')
            await _reply(event,'Рассылка остановлена. Прогресс сохранён; неизвестные результаты требуют проверки перед повтором.')

    @router.message_created(Command('broadcast_mother_preview'))
    @router.message_created(Command('broadcast_mother'))
    async def broadcast_mother_preview(event: MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from mother_broadcast import preview
        try:
            await preview(event,confirm=(event.message.body.text or '').split()[0]=='/broadcast_mother')
        except Exception:
            logger.exception('Не удалось подготовить рассылку ко Дню матери:')
            await _reply(event,'Рассылка не запущена. Не удалось загрузить пример; проверьте examples/den_mama.mp4.')

    @router.message_callback(F.callback.payload=='mother_broadcast_confirm')
    async def mother_broadcast_confirm(event: MessageCallback):
        if admin_user_id is None or event.get_ids()[1]!=admin_user_id:
            await event.ack(notification='Недоступно.');return
        await event.ack(notification='Отправляю рассылку…')
        from mother_broadcast import send
        try:await send(event,broadcast_lock)
        except Exception:
            logger.exception('Рассылка ко Дню матери остановлена:')
            await _reply(event,'Рассылка остановлена. Прогресс сохранён, можно продолжить той же командой.')

    @router.message_created(Command('broadcast_mother_music_preview'))
    @router.message_created(Command('broadcast_mother_music'))
    async def broadcast_mother_music_preview(event: MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from mother_music_broadcast import preview
        try:
            await preview(event,confirm=(event.message.body.text or '').split()[0]=='/broadcast_mother_music')
        except Exception:
            logger.exception('Не удалось подготовить рассылку музыкальной открытки «День мамы»:')
            await _reply(event,'Рассылка не запущена. Проверьте, доступен ли файл examples/mother-musical-card.mp4.')

    @router.message_callback(F.callback.payload=='mother_music_broadcast_confirm')
    async def mother_music_broadcast_confirm(event: MessageCallback):
        if admin_user_id is None or event.get_ids()[1]!=admin_user_id:
            await event.ack(notification='Недоступно.');return
        await event.ack(notification='Начинаю рассылку…')
        from mother_music_broadcast import send
        try:await send(event,broadcast_lock)
        except Exception:
            logger.exception('Рассылка музыкальной открытки «День мамы» остановлена:')
            await _reply(event,'Рассылка остановлена. Прогресс сохранён. Повторный запуск пропустит уже отправленные сообщения.')

    @router.message_callback(F.callback.payload.in_({'mother_card_start','mother_music_broadcast_start'}))
    async def mother_card_start(event: MessageCallback,context: MemoryContext):
        if event.message is None or event.get_ids()[1] is None:
            await event.ack(notification='Откройте меню через /start.');return
        if await context.get_state() in (PosterStates.generating,PosterStates.cartoon_generating,
                PosterStates.generating_video_teacher,PosterStates.waiting_for_audio_generation):
            await event.ack(notification='Текущая генерация ещё не завершена. Пожалуйста, подождите.');return
        await event.ack(notification='Создаём подарок маме…')
        if event.callback.payload=='mother_music_broadcast_start':
            await start_card_song_review(event,context,'music','mode_mother')
            return
        await increment_counter('mother_broadcast_start',user_id=event.get_ids()[1])
        await increment_counter('theme_mother_click',user_id=event.get_ids()[1])
        await start_card_song_review(event,context,'cartoon','theme_mother')

    @router.message_created(Command('broadcast_ded_moroz_kids_preview'))
    @router.message_created(Command('broadcast_ded_moroz_kids'))
    async def ded_moroz_family_broadcast_preview(event:MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from ded_moroz_family_broadcast import preview
        try:await preview(event,confirm=(event.message.body.text or '').split()[0]=='/broadcast_ded_moroz_kids')
        except Exception:
            logger.exception('Не удалось подготовить семейный анонс')
            await _reply(event,'Рассылка не запущена. Добавьте видео-пример examples/ded_moroz_kids.mp4 и повторите предпросмотр.')

    @router.message_callback(F.callback.payload=='dm_family_broadcast_confirm')
    async def ded_moroz_family_broadcast_confirm(event:MessageCallback):
        await event.ack(notification='Рассылка')
        if admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from ded_moroz_family_broadcast import send
        try:await send(event,broadcast_lock)
        except Exception:
            logger.exception('Не удалось отправить семейный анонс')
            await _reply(event,'Рассылка остановлена. Проверьте видео-пример и журнал; прогресс сохранён.')

    @router.message_created(Command('broadcast_ded_moroz_preview'))
    @router.message_created(Command('broadcast_ded_moroz'))
    async def ded_moroz_broadcast_preview(event:MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from ded_moroz_broadcast import preview
        try:await preview(event,confirm=(event.message.body.text or '').split()[0]=='/broadcast_ded_moroz')
        except Exception:
            logger.exception('Не удалось подготовить анонс Деда Мороза')
            await _reply(event,'Рассылка не запущена. Сначала подготовьте короткий видео-пример командой ded_moroz_prepare_example.')

    @router.message_callback(F.callback.payload=='dm_broadcast_confirm')
    async def ded_moroz_broadcast_confirm(event:MessageCallback):
        await event.ack(notification='Рассылка')
        if admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        from ded_moroz_broadcast import send
        await send(event,broadcast_lock)

    @router.message_created(PosterStates.ded_moroz_input)
    @router.message_created(PosterStates.ded_moroz_photo)
    @router.message_created(PosterStates.ded_moroz_edit)
    async def ded_moroz_input(event: MessageCreated, context: MemoryContext):
        from ded_moroz import collect
        try:
            await collect(event,context,admin_user_id)
        except ValueError as exc:
            await _reply(event,str(exc))
        except Exception:
            logger.exception('Не удалось сохранить данные Деда Мороза:')
            await _reply(event,'Не удалось завершить обработку. Данные сохранены; попробуйте ещё раз.')

    @router.message_callback(F.callback.payload.in_({'dm_audio_ok','dm_audio_edit','dm_audio_approve','dm_audio_regenerate'}) | F.callback.payload.startswith('dm_audio_ok:') | F.callback.payload.startswith('dm_audio_edit:') | F.callback.payload.startswith('dm_audio_approve:') | F.callback.payload.startswith('dm_audio_regenerate:') | F.callback.payload.startswith('dm_manual_regenerate:') | F.callback.payload.startswith('dm_fact_edit:') | F.callback.payload.startswith('dm_facts_apply:') | F.callback.payload.startswith('dm_facts_cancel:') | F.callback.payload.startswith('dm_audio_choose:'))
    async def ded_moroz_audio_action(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Дед Мороз')
        from ded_moroz import callback
        await callback(event,context,admin_user_id)

    @router.message_created(Command('dm_resume'))
    async def ded_moroz_resume(event: MessageCreated):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:
            return
        from ded_moroz import resume
        parts=(event.message.body.text or '').split()
        try:
            if len(parts)!=2:raise ValueError('Используйте /dm_resume ID_заказа')
            state=await resume(parts[1],admin_user_id,admin=admin_user_id)
            await _reply(event,'Заказ восстановлен на этапе '+state+'.')
        except ValueError as exc:
            await _reply(event,str(exc))

    def cartoon_style_keyboard(screen='cat_cards'):
        return navigation_keyboard((*((label+(' — 590 ₽' if key in MOTHER_THEMES else ' — 390 ₽'), key) for key, label in CARTOON_THEMES.items()), ('⬅️ Назад', 'back_to_main')), columns=2, sale_prices=True)

    async def ensure_cartoon_access(event, context, *, acknowledged=False):
        user_id = event.get_ids()[1]
        if user_id is None:
            if hasattr(event, 'callback') and not acknowledged:
                await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return False
        data = await context.get_data()
        if data.get('cartoon_video_failed'):
            if hasattr(event, 'callback') and not acknowledged:
                await event.ack(notification='Материалы сохранены. Обратитесь в поддержку.')
                if event.message is None:
                    return False
            await cartoon_video_support(event)
            return False
        if admin_user_id is not None and user_id == admin_user_id:
            return True
        order = await get_cartoon_order(data.get('cartoon_order_id', ''))
        if order and order['status'] == 'manual' and order['user_id'] == user_id:
            await context.update_data(cartoon_video_failed=True)
            await context.set_state(PosterStates.cartoon_manual_review)
            if hasattr(event, 'callback') and not acknowledged:
                await event.ack(notification='Материалы сохранены. Обратитесь в поддержку.')
                if event.message is None:
                    return False
            await cartoon_video_support(event)
            return False
        if (order and order['status'] == 'paid' and order['user_id'] == user_id
                and order['theme'] == data.get('cartoon_theme') and order['tariff'] == data.get('cartoon_flow')):
            return True
        if hasattr(event, 'callback') and not acknowledged:
            await event.ack(notification='Сначала оплатите выбранную мульт-открытку.')
            if event.message is None:
                return False
        await _reply(event, 'Сначала выберите тему и оплатите мульт-открытку.',
                     attachments=[navigation_keyboard((('🎬 Мульт-открытка', 'cat_cartoon'), ('⬅️ Назад', 'back_to_main')))])
        return False

    async def persist_cartoon_state(context):
        data = await context.get_data()
        order_id = data.get('cartoon_order_id')
        if admin_user_id is not None and data.get('song_review_user')==admin_user_id and data.get('cartoon_theme') in MOTHER_THEMES:
            from mother_admin_sessions import save
            await save(admin_user_id,data,await context.get_state())
        if order_id:
            await update_cartoon_order(order_id, fsm_data=json.dumps(data, ensure_ascii=False),
                                       fsm_state=str(await context.get_state()))

    async def activate_cartoon_order(context, order):
        saved = json.loads(order['fsm_data']) if order.get('fsm_data') else None
        await context.clear()
        if saved:
            await context.set_data(saved)
            state = order['fsm_state']
            if saved.get('_song_seed') and state==str(PosterStates.waiting_for_cartoon_payment):state=str(PosterStates.waiting_for_avatar_photo)
            if state == str(PosterStates.cartoon_generating):
                # Resume the same stage and cached task, rather than issuing another paid request.
                state = (PosterStates.waiting_for_cartoon_song_phrase if saved.get('cartoon_auto_pipeline') else
                         PosterStates.waiting_for_cartoon_music_review if saved.get('cartoon_kling_task_id') or saved.get('cartoon_kling_story')
                         else PosterStates.waiting_for_cartoon_song_phrase if saved.get('chosen_song_phrase')
                         else PosterStates.waiting_for_avatar_photo)
            await context.set_state(state)
            return
        await context.update_data(cartoon_order_id=order['order_id'], cartoon_flow=order['tariff'],
            cartoon_amount_kopecks=order['amount_kopecks'], cartoon_session_id=uuid4().hex,
            cartoon_theme=order['theme'], cartoon_mode=order['theme'], avatar_attempt=1,
            avatar_urls={}, avatar_preview_urls={})
        await context.set_state(PosterStates.waiting_for_avatar_photo)
        await persist_cartoon_state(context)

    async def send_cartoon_checkout(event,context,theme,product):
        if product[0] == 'long':
            await show_custom_order(event, context)
            return
        user_id=event.get_ids()[1]
        if theme in MOTHER_THEMES:
            product=CARTOON_PRODUCTS['cat_cartoon_'+mother_suffix(theme)]
            await _reply(event,friday.menu_text(mother_description(theme)))
        try:
            data=await context.get_data()
            quoted,name=await quote_repeat_price(user_id,'cartoon',product[1],CARTOON_TARIFFS[product[0]][1])
            order=await get_cartoon_order(data.get('cartoon_order_id',''))
            if (not order or order['user_id']!=user_id or order['theme']!=theme or order['tariff']!=product[0]
                    or (order['status']=='pending' and (order['amount_kopecks'],order['product_name'])!=(quoted,name))):
                if await resume_repeat_checkout(event,user_id,'cartoon'):
                    return
                order_id=await create_cartoon_order(f'cartoon_{user_id}_{theme}_{time_ns()}',user_id,theme,product[0])
                order=await get_cartoon_order(order_id)
            await context.clear()
            await context.update_data(cartoon_order_id=order['order_id'],cartoon_flow=product[0],
                                      cartoon_amount_kopecks=order['amount_kopecks'],cartoon_theme=theme)
            await context.set_state(PosterStates.waiting_for_cartoon_payment)
            if order['status']=='paid':
                await activate_cartoon_order(context,order)
                await _reply(event,CARTOON_PHOTO_PROMPT if await context.get_state()==PosterStates.waiting_for_avatar_photo
                             else 'Оплата подтверждена. Продолжайте по последнему сообщению.')
                return
            if order['status']!='pending':
                await _reply(event,'Этот заказ уже завершён. Выберите новую мульт-открытку.',attachments=[main_keyboard()])
                return
            if payments is None:
                raise RuntimeError('Не настроена интеграция Prodamus.')
            amount=order['amount_kopecks']//100
            link=await payments.create_payment_link(user_id,order_id=order['order_id'],amount=amount,description=order['product_name'])
            text=(f"{mother_title(theme)} — мульт-открытка (60 секунд) стоит {amount} ₽. Оплатите, чтобы начать создание." if product[0] in ('mother','mother_bday') else f"🎬 Мульт-открытка стоит {amount} ₽. Оплатите, чтобы начать создание." if product[0]=='short'
                  else f"🎬 Мульт-поздравление (до 30 сек) стоит {amount} ₽. Оплатите, чтобы начать создание.")
            if order.get('promo_token'):
                text+=' Скидка 20%.'
            keyboard=InlineKeyboardBuilder().row(LinkButton(text=f'Оплатить {amount} ₽',url=link)).row(
                CallbackButton(text='Проверить оплату / продолжить',payload='cartoon_resume:'+order['order_id'])).as_markup()
            await _reply(event,text,attachments=[keyboard])
        except PromoReservedError:
            await resume_repeat_checkout(event,user_id,'cartoon')
        except Exception:
            logger.exception('Не удалось выставить счёт мульт-заказа:')
            await _reply(event,'Не удалось создать платёжную ссылку. Попробуйте ещё раз; фото понадобится только после оплаты.',
                         attachments=[navigation_keyboard((('Повторить оплату',theme),('⬅️ Назад','back_to_main')))])

    @router.message_callback(F.callback.payload.startswith('cartoon_resume:'))
    async def resume_paid_cartoon(event: MessageCallback, context: MemoryContext):
        order_id = event.callback.payload.removeprefix('cartoon_resume:')
        order = await get_cartoon_order(order_id)
        if event.message is None or not order or order['user_id'] != event.get_ids()[1]:
            await event.ack(notification='Заказ недоступен.')
            return
        recovered_alignment = False
        if order['status'] == 'manual':
            from mother_recovery import recover_order
            recovered_alignment = await recover_order(order, PosterStates.waiting_for_cartoon_song_phrase)
            order = await get_cartoon_order(order_id)
        if order['status'] == 'manual':
            await activate_cartoon_order(context, order)
            await context.update_data(cartoon_video_failed=True)
            await context.set_state(PosterStates.cartoon_manual_review)
            await event.ack(notification='Материалы сохранены для поддержки.')
            await cartoon_video_support(event)
            return
        if order['status'] != 'paid':
            await event.ack(notification='Оплата ещё не подтверждена.' if order['status'] == 'pending' else 'Заказ уже завершён.')
            return
        data = await context.get_data()
        await event.ack(notification='Оплата подтверждена.')
        if recovered_alignment or data.get('cartoon_order_id') != order_id or await context.get_state() == PosterStates.waiting_for_cartoon_payment:
            await activate_cartoon_order(context, order)
            await _reply(event, CARTOON_PHOTO_PROMPT if await context.get_state() == PosterStates.waiting_for_avatar_photo
                         else 'Данные заказа восстановлены. Продолжайте по последнему сообщению.')
        else:
            await _reply(event, 'Продолжайте создание по последнему сообщению. Данные заказа сохранены.')
        restored=await context.get_data()
        if (restored.get('cartoon_auto_pipeline') and restored.get('chosen_avatar') and
                song_review.approved(restored,restored.get('chosen_song_phrase')) and
                await context.get_state()==PosterStates.waiting_for_cartoon_song_phrase):
            lock=cartoon_locks.setdefault(event.get_ids()[1],asyncio.Lock())
            if not lock.locked():
                async with lock:await prepare_cartoon_music_preview(event,context)
        if (await context.get_data()).get('cartoon_video_failed'):
            await cartoon_video_support(event)

    async def resume_cartoon_photo(event, context):
        body = event.message.body
        if not any(item.type == 'image' for item in (getattr(body, 'attachments', None) or [])):
            return False
        data = await context.get_data()
        order = (await get_cartoon_order(data['cartoon_order_id']) if data.get('cartoon_order_id')
                 else await latest_paid_cartoon(event.get_ids()[1]))
        if order and order['status'] == 'paid' and order['user_id'] == event.get_ids()[1]:
            await activate_cartoon_order(context, order)
            if await context.get_state() == PosterStates.waiting_for_avatar_photo:
                await collect_cartoon_photo(event, context)
            else:
                await _reply(event, 'Данные заказа восстановлены. Продолжайте по последнему сообщению.')
            return True
        return False

    def cartoon_product(data):
        return next((value for value in CARTOON_PRODUCTS.values() if value[0] == data.get('cartoon_flow')), None)

    def avatar_keyboard(attempt, themed=False, *, session=''):
        if attempt == 2:
            return navigation_keyboard((('✅ Выбрать вариант 1', 'cartoon_avatar_pick:1:' + session),
                                        ('✅ Выбрать вариант 2', 'cartoon_avatar_pick:2:' + session)))
        return navigation_keyboard((('✅ Да', 'avatar_ok_1'), ('❌ Нет', 'avatar_bad_1')))

    async def cartoon_video_support(event):
        await _reply(event, CARTOON_VIDEO_ERROR, attachments=[
            InlineKeyboardBuilder().row(LinkButton(text='🆘 Написать в поддержку', url=SUPPORT_URL)).as_markup()])


    async def show_cartoon_songs(event, context):
        data=await context.get_data()
        if data.get('_song_seed') and song_review.approved(data,data.get('chosen_song_phrase')):
            await context.set_state(PosterStates.waiting_for_cartoon_song_phrase)
            await prepare_cartoon_music_preview(event,context)
            return
        if data.get('cartoon_theme') in MOTHER_THEMES:
            await context.update_data(chosen_song='audio_fun_'+mother_suffix(data.get('cartoon_theme')),video_song_phrase=None)
            await context.set_state(PosterStates.waiting_for_cartoon_song_phrase)
            await persist_cartoon_state(context)
            await _reply(event,MOTHER_DETAILS_PROMPT)
            return
        await context.set_state(PosterStates.waiting_for_cartoon_song)
        buttons = [(label, 'cartoon_song:' + key) for key, (label, _) in AUDIO_FUN_SCENARIOS.items()]
        await _reply(event, 'Теперь выберите песню для вашего мультфильма:',
                     attachments=[navigation_keyboard((*buttons, ('⬅️ Назад', 'back_to_main')), columns=2, max_pair_label=18)])


    async def resume_repeat_checkout(event,user_id,category):
        if category=='photo':
            # A photo invoice is shown only by the plot handler, after its preview.
            return False
        reserved=await get_promo_reservation(user_id,category)
        if not reserved:
            return False
        getter={'music_card':get_musical_order,'cartoon':get_cartoon_order,'photo':get_photo_order}[category]
        order=await getter(reserved)
        if not order or order['user_id']!=user_id or order['status']!='pending':
            return False
        if payments is None:
            await _reply(event,'Оплата временно недоступна. Ваш скидочный заказ сохранён.')
            return True
        if category=='music_card':
            link=await payments.create_musical_payment_link(order_id=reserved,amount=order['amount_kopecks']//100,
                                                          description=order['product_name'])
        else:
            link=await payments.create_payment_link(user_id,order_id=reserved,amount=order['amount_kopecks']//100,
                                                    description=order['product_name'])
        await _reply(event,'Скидка уже закреплена за этим заказом. Завершите оплату:',
            attachments=[InlineKeyboardBuilder().row(LinkButton(text=f"Оплатить {order['amount_kopecks']//100} ₽",url=link)).as_markup()])
        return True

    @router.message_callback(F.callback.payload.in_({'promo_music_card','promo_cartoon','promo_photo'}))
    async def repeat_promo_entry(event: MessageCallback,context: MemoryContext):
        await event.ack(notification='Открываю предложение…')
        user_id=event.get_ids()[1]
        if event.message is None or user_id is None:
            return
        if user_id==admin_user_id:
            await _reply(event,'Для администратора доступен бесплатный режим в главном меню.',attachments=[main_keyboard()])
            return
        if await context.get_state() in (PosterStates.generating,PosterStates.cartoon_generating):
            await _reply(event,'Текущая генерация ещё не завершена. Пожалуйста, подождите.')
            return
        category={'promo_music_card':'music_card','promo_cartoon':'cartoon','promo_photo':'photo'}[event.callback.payload]
        if await get_active_promo(user_id,category) is None:
            await _reply(event,'Срок действия скидки истёк. Доступны обычные цены.')
        if await resume_repeat_checkout(event,user_id,category):
            return
        await context.clear()
        await context.set_state(PosterStates.waiting_for_mode)
        if category=='music_card':
            await open_music_menu(event,context)
        elif category=='cartoon':
            await context.update_data(cartoon_flow='short',cartoon_amount_kopecks=CARTOON_TARIFFS['short'][0],
                                      cartoon_session_id=uuid4().hex,cartoon_promo_choose_tariff=True)
            await context.set_state(PosterStates.waiting_for_cartoon_style)
            await _reply(event,'🎬 Выберите тему следующей мульт-открытки:',attachments=[cartoon_style_keyboard()])
        else:
            await context.update_data(photo_promo_flow=True)
            files,text,buttons=CATEGORY_MENUS['cat_photo']
            await send_menu_examples(event,files)
            await _reply(event,text,attachments=[navigation_keyboard(buttons)])

    @router.message_callback(F.callback.payload.startswith('promo_cartoon_tariff:'))
    async def repeat_cartoon_tariff(event: MessageCallback,context: MemoryContext):
        await event.ack(notification='Готовлю счёт…')
        data=await context.get_data()
        tariff=event.callback.payload.removeprefix('promo_cartoon_tariff:')
        if tariff == 'long':
            await show_custom_order(event, context)
            return
        if event.message is None or tariff != 'short' or not data.get('cartoon_promo_choose_tariff') or data.get('cartoon_theme') not in CARTOON_THEMES:
            return
        await start_card_song_review(event,context,'cartoon',data['cartoon_theme'])

    async def show_animation_photo_request(event, context, order):
        rows = await animation_orders_for_user(order['user_id'])
        remaining = next((row['remaining'] for row in rows if row['order_id'] == order['order_id']), 0)
        if remaining <= 0:
            await _reply(event, 'Все фотографии этого пакета уже приняты. Готовые видео придут в этот чат.',
                attachments=[navigation_keyboard((('✨ Купить ещё оживление', 'cat_animation'), ('⬅️ Назад', 'back_to_main')))])
            return
        await context.clear()
        await context.update_data(animation_order_id=order['order_id'])
        await context.set_state(PosterStates.waiting_for_animation_photo)
        await update_animation_order(order['order_id'], notified=1)
        await _reply(event, f'📷 Отправьте одну фотографию как изображение. На фото должно быть не более 5 человек. Осталось в пакете: {remaining}. '
            'Мы бережно сохраним внешность и добавим естественные движения. Видео — 5 секунд. /cancel — отмена.',
            attachments=[navigation_keyboard((('⬅️ Назад', 'back_to_main'),))])

    @router.message_callback(F.callback.payload.in_({'cat_animation', 'cat_animate'}))
    async def animation_menu(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Открываю оживление фотографий…')
        user_id = event.get_ids()[1]
        if event.message is None or user_id is None:
            return
        await show_animation_menu(event, context, user_id)

    async def show_animation_menu(event, context, user_id):
        if await context.get_state() in (PosterStates.generating, PosterStates.cartoon_generating,
                                         PosterStates.waiting_for_audio_generation):
            await _reply(event, 'Текущая генерация ещё не завершена. Пожалуйста, подождите.')
            return
        await promo_image_credit_notice(event)
        await animation_example(event)
        await increment_counter('click_animation', user_id=user_id)
        await context.clear()
        price = await animation_first_price(user_id)
        user=await get_user(user_id)
        choices = [(f'1 фотография — {price} ₽', 'animation_buy:one'),
                   ('3 фотографии — 599 ₽', 'animation_buy:three'),
                   ('5 фотографий — 899 ₽', 'animation_buy:five')]
        if user and user['free_animation_count']>0:
            choices.insert(0,(f"🎁 Использовать подарок (доступно {user['free_animation_count']})",'animation_free_1111'))
        for order in await animation_orders_for_user(user_id):
            if order['remaining'] > 0:
                choices.append((f"📷 Продолжить пакет (осталось {order['remaining']})", 'animation_resume:' + order['order_id']))
        choices.append(('⬅️ Назад', 'back_to_main'))
        await _reply(event, friday.menu_text('✨ Оживление фотографий\n\n'
            'Превратим вашу фотографию в живое видео: естественные улыбки, моргание и лёгкие движения. '
            'Сохраняем лица и исходный стиль фотографии.\n\n'
            '• 1 оживлённая фотография, 5 секунд видео — 249 ₽\n'
            '• При первом запуске — 199 ₽ (один раз)\n'
            '• 3 фотографии — 599 ₽\n• 5 фотографий — 899 ₽\n\n'
            'Каждая фотография — отдельный ролик на 5 секунд. Выберите пакет:'),
            attachments=[navigation_keyboard(choices,sale_prices=True)])

    @router.message_callback(F.callback.payload == 'animation_free_1111')
    async def animation_free_1111(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Открываю подарок…')
        if event.message is None or event.get_ids()[1] is None: return
        if await context.get_state() in (PosterStates.generating,PosterStates.cartoon_generating,PosterStates.waiting_for_audio_generation):
            await _reply(event,'Текущая генерация ещё не завершена. Пожалуйста, подождите.'); return
        try:
            order=await promo1111.claim_animation(event.get_ids()[1])
            await show_animation_photo_request(event,context,order)
        except ValueError as exc:
            await _reply(event,str(exc))

    @router.message_callback(F.callback.payload.startswith('animation_buy:'))
    async def animation_buy(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Готовлю пакет…')
        user_id = event.get_ids()[1]
        package = event.callback.payload.removeprefix('animation_buy:')
        if event.message is None or user_id is None or package not in ('one', 'three', 'five'):
            return
        if await context.get_state() in (PosterStates.generating, PosterStates.cartoon_generating,
                                         PosterStates.waiting_for_audio_generation):
            await _reply(event, 'Текущая генерация ещё не завершена. Пожалуйста, подождите.')
            return
        if user_id != admin_user_id and payments is None:
            await _reply(event, 'Оплата временно недоступна. Пожалуйста, попробуйте позже.')
            return
        try:
            order = await create_animation_order(user_id, package, admin=user_id == admin_user_id)
            if user_id == admin_user_id:
                await _reply(event, '👑 Режим администратора: Оплата пропущена.')
                await show_animation_photo_request(event, context, order)
                return
            link = await payments.create_payment_link(user_id, order_id=order['order_id'],
                amount=order['amount_kopecks'] // 100, description=order['product_name'])
            await _reply(event, f"Пакет: {order['quantity']} фото, по 5 секунд видео. Стоимость — {order['amount_kopecks'] // 100} ₽. "
                'После оплаты вернитесь в бот — я пришлю кнопку загрузки фотографии.',
                attachments=[InlineKeyboardBuilder().row(LinkButton(
                    text=f"Оплатить {order['amount_kopecks'] // 100} ₽", url=link)).row(CallbackButton(
                    text='📷 Продолжить после оплаты', payload='animation_resume:' + order['order_id'])).as_markup()])
        except Exception:
            logger.exception('Не удалось создать счёт оживления фото для %s:', user_id)
            await _reply(event, 'Не удалось создать ссылку оплаты. Попробуйте ещё раз — сохранённый счёт будет использован повторно.')

    @router.message_callback(F.callback.payload.startswith('animation_resume:'))
    async def animation_resume(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Проверяю пакет…')
        if event.message is None:
            return
        order = await get_animation_order(event.callback.payload.removeprefix('animation_resume:'))
        if not order or order['user_id'] != event.get_ids()[1] or order['status'] != 'paid':
            await _reply(event, 'Оплата ещё не подтверждена или пакет недоступен. Дождитесь подтверждения и попробуйте снова.')
            return
        if await context.get_state() in (PosterStates.generating, PosterStates.cartoon_generating,
                                         PosterStates.waiting_for_audio_generation):
            await _reply(event, 'Текущая генерация ещё не завершена. Пожалуйста, подождите.')
            return
        await show_animation_photo_request(event, context, order)

    async def show_custom_order(event, context):
        if (not isinstance(event, BotStarted) and event.message is None) or event.get_ids()[1] is None:
            return
        if await context.get_state() in (PosterStates.generating, PosterStates.cartoon_generating,
                                         PosterStates.waiting_for_audio_generation):
            await _reply(event, 'Текущая генерация ещё не завершена. Пожалуйста, подождите.')
            return
        await context.clear()
        await _reply(event, friday.menu_text(CUSTOM_ORDER_TEXT), attachments=[navigation_keyboard((
            ('📝 Заполнить заявку', 'custom_start_form'), ('⬅️ Назад', 'back_to_main')))])

    # Старые неоплаченные кнопки длинного продукта ведут в ручной заказ.
    @router.message_callback(F.callback.payload.in_({'custom_order', 'cat_cartoon_long'}))
    async def custom_order_menu(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Открываю эксклюзивные заказы…')
        if event.message is None or event.get_ids()[1] is None:
            return
        if event.callback.payload == 'custom_order':
            await increment_counter('click_custom_order', user_id=event.get_ids()[1])
        await show_custom_order(event, context)

    @router.message_callback(F.callback.payload == 'custom_start_form')
    async def custom_start_form(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Открываю анкету…')
        if event.message is None or event.get_ids()[1] is None:
            return
        if await context.get_state() in (PosterStates.generating, PosterStates.cartoon_generating,
                                         PosterStates.waiting_for_audio_generation):
            await _reply(event, 'Текущая генерация ещё не завершена. Пожалуйста, подождите.')
            return
        if admin_user_id is None:
            await _reply(event, 'Приём заявок временно недоступен. Пожалуйста, обратитесь в поддержку.',
                         attachments=[navigation_keyboard((('⬅️ Назад', 'back_to_main'),))])
            return
        await context.clear()
        await context.set_state(PosterStates.waiting_for_custom_occasion)
        await context.update_data(custom_lifecycle_opened=time_ns() // 1_000_000_000)
        if friday.active():
            await context.update_data(custom_sale_campaign=friday.CAMPAIGN)
        await _reply(event, CUSTOM_FORM_STEPS[0][3])

    @router.message_callback(F.callback.payload.in_(set(CUSTOM_DEADLINES)))
    async def custom_submit(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Отправляю заявку…')
        user_id = event.get_ids()[1]
        if event.message is None or user_id is None:
            return
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            data = await context.get_data()
            if (await context.get_state() != PosterStates.waiting_for_custom_deadline
                    or not all(data.get('custom_' + field) for field in ('occasion', 'contact', 'names', 'idea', 'materials'))):
                await _reply(event, 'Анкета не заполнена или уже отправлена. Откройте раздел «Эксклюзив» заново.',
                             attachments=[navigation_keyboard((('👑 Эксклюзив', 'custom_order'),))])
                return
            deadline = data.get('custom_deadline') or CUSTOM_DEADLINES[event.callback.payload]
            await context.update_data(custom_deadline=deadline)
            text = ('🚨 НОВАЯ ЗАЯВКА НА ЭКСКЛЮЗИВ!\n\n'
                    f'👤 Клиент ID: {user_id}\n📞 Контакт: {data["custom_contact"]}\n'
                    f'🎉 Повод: {data["custom_occasion"]}\n🏢 Имена/Бренд: {data["custom_names"]}\n'
                    f'💡 Идея: {data["custom_idea"]}\n⏳ Срок: {deadline}')
            if data.get('custom_sale_campaign')==friday.CAMPAIGN:
                text+='\n🖤 Чёрная пятница: скидка 20% на согласованную стоимость, без суммирования с другими скидками.'
            try:
                if admin_user_id is None:
                    raise RuntimeError('ADMIN_USER_ID не настроен.')
                materials = data['custom_materials']
                from media_dependency_inventory import observe_manual_handoff
                case = data.get('custom_lifecycle_case') or uuid4().hex
                await context.update_data(custom_lifecycle_case=case)
                await observe_manual_handoff(case, materials)
                from media_lifecycle_runtime import configured, hold_manual

                await asyncio.to_thread(hold_manual, case, user_id, materials, data.get('custom_lifecycle_opened'))
                if configured():
                    text += '\nКод заявки: ' + case
                # Не повторяем уже доставленные части при сбое следующей отправки.
                for index in range(data.get('custom_delivery_index', 0), (len(materials) + 2) // 3):
                    images = []
                    from private_media import is_private, Access, upload_for_max
                    from legacy_media import is_bucket_url
                    for item in materials[index * 3:(index + 1) * 3]:
                        if is_private(item.get('url')):
                            image = await upload_for_max(event.bot,item['url'],Access(None,'admin',admin_id=admin_user_id,reason='support'),kind='image')
                        elif is_bucket_url(item.get('url')):
                            image = await upload_image_for_max(event.bot, item['url'])
                        else: image = AttachmentUpload(type=UploadType.IMAGE, payload={'token':item['token']})
                        images.append(image)
                    sent = await event.bot.send_message(user_id=admin_user_id,
                        text=text if index == 0 else f'Материалы к заявке клиента {user_id}',
                        attachments=images)
                    if sent is None:
                        raise RuntimeError('MAX не подтвердил доставку заявки администратору.')
                    await context.update_data(custom_delivery_index=index + 1)
                if not data.get('custom_submission_counted'):
                    await increment_counter('submit_custom_order', user_id=user_id)
                    await context.update_data(custom_submission_counted=True)
            except Exception:
                logger.exception('Не удалось отправить эксклюзивную заявку пользователя %s:', user_id)
                await _reply(event, 'Не удалось отправить заявку. Ваши ответы сохранены. Нажмите, чтобы повторить:',
                             attachments=[navigation_keyboard((('Отправить ещё раз', event.callback.payload),))])
                return
            await _reply(event, '✅ Спасибо! Ваша заявка принята. Менеджер свяжется с вами по указанному контакту в течение часа.')
            await context.clear()

    @router.message_callback(F.callback.payload == 'cat_cartoon')
    async def cartoon_menu(event: MessageCallback, context: MemoryContext):
        user_id = event.get_ids()[1]
        if event.message is None or user_id is None:
            await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return
        await event.ack(notification='Выберите стиль…')
        await show_cartoon_menu(event, context, user_id)

    async def show_cartoon_menu(event, context, user_id):
        await promo_image_credit_notice(event)
        flow, price, text, _ = CARTOON_PRODUCTS['cat_cartoon']
        await increment_counter('click_cartoon_short' if flow == 'short' else 'click_cartoon_long', user_id=user_id)
        await context.clear()
        await context.update_data(cartoon_flow=flow, cartoon_amount_kopecks=price, cartoon_session_id=uuid4().hex)
        await context.set_state(PosterStates.waiting_for_cartoon_style)
        if flow == 'short':
            await send_cartoon_video_examples(event)
        await _reply(event, friday.menu_text(text), attachments=[cartoon_style_keyboard()])

    @router.message_callback(F.callback.payload.startswith('cartoon_style:') | F.callback.payload.in_(set(CARTOON_THEMES)))
    async def cartoon_style(event: MessageCallback, context: MemoryContext):
        user_id = event.get_ids()[1]
        if user_id is None:
            await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return
        data = await context.get_data()
        target = event.callback.payload.removeprefix('cartoon_style:')
        if data.get('cartoon_video_failed'):
            await event.ack(notification='Материалы сохранены. Обратитесь в поддержку.')
            await cartoon_video_support(event)
            return
        if event.message is not None and data.get('cartoon_flow') == 'long' and target in CARTOON_THEMES:
            order = await get_cartoon_order(data.get('cartoon_order_id', ''))
            if (order and order['user_id'] == user_id and order['tariff'] == 'long'
                    and order['status'] in {'paid', 'manual', 'completed'}):
                await event.ack(notification='Откройте сохранённый заказ.')
                await _reply(event, 'Продолжите оформленный ранее заказ.', attachments=[navigation_keyboard((
                    ('Проверить оплату / продолжить', 'cartoon_resume:' + order['order_id']),
                ))])
            else:
                await event.ack(notification='Открываю ручное оформление.')
                await show_custom_order(event, context)
            return
        product = cartoon_product(data)
        if product and target in CARTOON_THEMES:
            if target in MOTHER_THEMES:product=CARTOON_PRODUCTS['cat_cartoon_'+mother_suffix(target)]
            elif product[0] in ('mother','mother_bday'):product=CARTOON_PRODUCTS['cat_cartoon']
        if event.message is None or product is None or target not in VIDEO_CARD_SCREENS | set(CARTOON_THEMES) | (set(POSTCARD_PROMPTS) - set(ROLE_CARD_FIELDS)):
            await event.ack(notification='Откройте раздел мульт-открыток заново.')
            return
        if await context.get_state() == PosterStates.cartoon_generating:
            await event.ack(notification='Аватар уже создаётся, пожалуйста, подождите.')
            return
        if target in CARTOON_THEMES and not data.get('cartoon_promo_choose_tariff'):
            await event.ack(notification='Выбираем голос и текст')
            await increment_counter(target + '_click', user_id=user_id)
            await start_card_song_review(event,context,'cartoon',target)
            return
        if user_id != admin_user_id:
            if target not in CARTOON_THEMES:
                await event.ack(notification='Выберите одну из новых тем.')
                await _reply(event, product[2], attachments=[cartoon_style_keyboard()])
                return
            await event.ack(notification='Готовлю оплату…')
            await increment_counter(target + '_click', user_id=user_id)
            if data.get('cartoon_promo_choose_tariff'):
                await context.update_data(cartoon_theme=target)
                short,_=await quote_repeat_price(user_id,'cartoon',product[1],CARTOON_TARIFFS[product[0]][1])
                await _reply(event,'Выберите тариф:',attachments=[navigation_keyboard((
                    (f'Мульт-открытка — {short//100} ₽','promo_cartoon_tariff:short'),
                    ('👑 Эксклюзив (ручная работа)','custom_order'),
                    ('⬅️ Назад','promo_cartoon')))])
                return
            await send_cartoon_checkout(event, context, target, product)
            return
        await event.ack(notification='Выбираю стиль…')
        await context.clear()
        await context.update_data(cartoon_flow=product[0], cartoon_amount_kopecks=product[1], cartoon_session_id=uuid4().hex)
        if target in CARTOON_THEMES:
            await increment_counter(target + '_click', user_id=event.get_ids()[1])
            await context.update_data(cartoon_theme=target, cartoon_mode=target, avatar_attempt=1, avatar_urls={}, avatar_preview_urls={})
            await context.set_state(PosterStates.waiting_for_avatar_photo)
            await _reply(event, (friday.menu_text(mother_description(target))+'\n\n'+CARTOON_PHOTO_PROMPT) if target in MOTHER_THEMES else CARTOON_PHOTO_PROMPT)
        elif target in POSTCARD_PROMPTS:
            await context.update_data(cartoon_mode=target, avatar_attempt=1, avatar_urls={})
            await context.set_state(PosterStates.waiting_for_avatar_photo)
            await _reply(event, photo_request('Отправьте фото для первого мульт-аватара. /cancel — отмена.'))
        else:
            await context.set_state(PosterStates.waiting_for_cartoon_style)
            filenames, text, _ = CATEGORY_MENUS[target]
            if target == 'cat_cards':
                text = product[2]
            await send_menu_examples(event, filenames)
            await _reply(event, friday.menu_text(text), attachments=[cartoon_style_keyboard(target)])

    async def collect_cartoon_photo(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event) or not await ensure_cartoon_access(event, context):
            return
        user_id = event.get_ids()[1]
        if is_bot_message(event) or user_id is None:
            return
        lock = cartoon_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await _reply(event, 'Аватар уже создаётся. Пожалуйста, подождите.')
            return
        async with lock:
            data = await context.get_data()
            if (await context.get_state() != PosterStates.waiting_for_avatar_photo or not cartoon_product(data)
                    or data.get('cartoon_mode') not in set(POSTCARD_PROMPTS) | set(CARTOON_THEMES) or data.get('avatar_attempt') not in (1, 2)):
                await _reply(event, 'Выберите мульт-открытку заново.', attachments=[main_keyboard()])
                return
            body = event.message.body
            photos = [item for item in (getattr(body, 'attachments', None) or [])
                      if item.type == 'image' and isinstance(item.payload, PhotoAttachmentPayload) and item.payload.url]
            if len(photos) != 1:
                await _reply(event, photo_request('Нужно одно фото, отправленное как изображение.'))
                return
            photo_url = await retain_image_url(photos[0].payload.url)
            if data.get('cartoon_theme') in MOTHER_THEMES and await count_people_in_photo(photo_url)!=1:
                await _reply(event,'Для этого мультфильма нужно фото только одной мамы. Пришлите её отдельный портрет.');return
            await context.update_data(avatar_reference_url=photo_url)
            await generate_cartoon_avatar_choice(event, context, photo_url)

    async def generate_cartoon_avatar_choice(event, context, photo_url):
        data = await context.get_data()
        attempt = data['avatar_attempt']
        session = data['cartoon_session_id']
        await context.set_state(PosterStates.cartoon_generating)
        try:
            urls = dict(data.get('avatar_urls', {}))
            url = urls.get(str(attempt))
            if not url:
                await _reply(event, f'🎨 Создаю мульт-аватар {attempt} из 2... Пожалуйста, подождите.')
                theme = data.get('cartoon_theme')
                mode = theme if theme in MOTHER_THEMES else data['cartoon_mode']
                url = await avatar_generator(photo_url, mode)
                if not isinstance(url, str) or not (url.startswith('https://') or is_private(url)):
                    raise ValueError('Генератор не вернул допустимую ссылку аватара.')
                if (await context.get_data()).get('cartoon_session_id') != session:
                    return
                urls[str(attempt)] = url
                await context.update_data(avatar_urls=urls, **{f'avatar_{attempt}_url': url},
                    **({'avatar_first_photo_url': photo_url} if attempt == 1 else {}))
                from cartoon_avatar_archive import remember
                try:await remember(event.get_ids()[1],await context.get_data())
                except Exception:logger.exception('Не удалось сохранить ссылку мульт-аватара в архив')
                await persist_cartoon_state(context)
                await send_offline_conversion(event.get_ids()[1], goal_id='bot_generation')
            previews = dict(data.get('avatar_preview_urls', {}))
            images = []
            for index in range(1, attempt + 1):
                clean = urls[str(index)]
                display = clean
                if data.get('cartoon_theme'):
                    display = previews.get(str(index))
                    if not display:
                        display = await create_cartoon_avatar_preview(clean)
                        if (await context.get_data()).get('cartoon_session_id') != session:
                            return
                        previews[str(index)] = display
                        await context.update_data(avatar_preview_urls=previews)
                images.append(await upload_image_for_max(event.bot, display))
                if (await context.get_data()).get('cartoon_session_id') != session:
                    return
            await context.update_data(original_image_url=url, watermarked_image_url=previews.get(str(attempt), url),
                                      **{f'avatar_{i}_url': value for i,value in urls.items()})
            text = 'Вам нравится?' if attempt == 1 else 'Вот два варианта вашего персонажа. Какой вам нравится больше?'
            sent = await _reply(event, text, attachments=[*images, avatar_keyboard(attempt, session=session)])
            if sent is None:
                raise RuntimeError('MAX не подтвердил отправку аватара.')
            if (await context.get_data()).get('cartoon_session_id') == session:
                await context.set_state(PosterStates.waiting_for_avatar_review)
        except Exception:
            logger.exception('Ошибка генерации или отправки мульт-аватара:')
            if (await context.get_data()).get('cartoon_session_id') == session:
                await context.set_state(PosterStates.waiting_for_avatar_photo)
                await _reply(event, 'Не удалось создать или отправить аватар. Отправьте фото ещё раз; готовые варианты будут отправлены повторно.')
        finally:
            if (await context.get_data()).get('cartoon_session_id') == session:
                await persist_cartoon_state(context)

    async def handoff_cartoon(event, context, user_id):
        data = await context.get_data()
        if not data.get('cartoon_handoff_sent'):
            try:
                if admin_user_id is None:
                    raise RuntimeError('Не задан ADMIN_USER_ID для передачи художнику.')
                sent = await event.bot.send_message(user_id=admin_user_id,
                    text=f'🎨 Нужен художник для мульт-открытки. ID клиента: {user_id}. Формат: {data["cartoon_flow"]}. Второй аватар не подошёл.')
                if sent is None:
                    raise RuntimeError('MAX не подтвердил уведомление художника.')
                await context.update_data(cartoon_handoff_sent=True)
            except Exception:
                logger.exception('Не удалось передать мульт-открытку художнику:')
                await _reply(event, 'Не удалось отправить заявку художнику. Повторите передачу или обратитесь в поддержку.',
                             attachments=[navigation_keyboard((('Повторить передачу', 'cartoon_retry_handoff'), ('🆘 Помощь', 'show_help')))])
                return
        await _reply(event, 'Понимаем вас. Передаем заказ нашему художнику для ручной обработки. Он свяжется с вами в течение часа.' if data.get('cartoon_theme') else
                     'Понимаем вас. Передаем заказ нашему художнику, он свяжется с вами в течение часа.')
        if data.get('cartoon_order_id'):
            await finish_cartoon_order(data['cartoon_order_id'], user_id, manual=True)
        if data.get('cartoon_theme'):
            await context.clear()
            await context.set_state(None)

    @router.message_callback(F.callback.payload.in_(set(CARTOON_AVATAR_EVENTS)) | F.callback.payload.startswith('cartoon_avatar_pick:'))
    async def cartoon_avatar_review(event: MessageCallback, context: MemoryContext):
        if not await ensure_cartoon_access(event, context):
            return
        user_id = event.get_ids()[1]
        if event.message is None or user_id is None:
            await event.ack(notification='Откройте раздел мульт-открыток заново.')
            return
        lock = cartoon_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await event.ack(notification='Персонаж уже создаётся. Подождите.')
            return
        async with lock:
            data = await context.get_data()
            payload = event.callback.payload
            pick = payload.startswith('cartoon_avatar_pick:')
            if pick:
                parts = payload.split(':')
                if len(parts) != 3 or parts[1] not in ('1','2') or parts[2] != data.get('cartoon_session_id'):
                    await event.ack(notification='Используйте кнопки под текущими вариантами.')
                    return
                attempt = 2
                selected = int(parts[1])
            else:
                attempt = int(payload[-1])
                selected = attempt
            urls = data.get('avatar_urls', {})
            if (not cartoon_product(data) or data.get('avatar_attempt') != attempt or not urls.get(str(selected))
                    or await context.get_state() != PosterStates.waiting_for_avatar_review):
                await event.ack(notification='Эта кнопка уже недоступна. Используйте кнопки под текущим аватаром.')
                return
            await event.ack(notification='Выбор сохранён.')
            if payload == 'avatar_bad_2':
                await _reply(event, 'Вот два варианта вашего персонажа. Какой вам нравится больше?',
                             attachments=[avatar_keyboard(2, session=data['cartoon_session_id'])])
                return
            event_key = 'avatar_bad_1' if payload == 'avatar_bad_1' else f'avatar_ok_{attempt}'
            await increment_counter(CARTOON_AVATAR_EVENTS[event_key], user_id=user_id)
            if data.get('cartoon_theme'):
                await increment_counter(event_key, user_id=user_id)
            if payload == 'avatar_bad_1':
                await context.update_data(avatar_attempt=2)
                await generate_cartoon_avatar_choice(event, context,
                    data.get('avatar_reference_url') or data['avatar_first_photo_url'])
                return
            url = urls[str(selected)]
            await context.update_data(chosen_avatar=url, original_image_url=url, chosen_avatar_variant=selected,
                                      song_attempt=1, selected_song_variant=None)
            await show_cartoon_songs(event, context)
            await persist_cartoon_state(context)

    @router.message_callback(F.callback.payload == 'cartoon_retry_handoff')
    async def cartoon_retry_handoff(event: MessageCallback, context: MemoryContext):
        if not await ensure_cartoon_access(event, context):
            return
        user_id = event.get_ids()[1]
        if event.message is None or user_id is None:
            await event.ack(notification='Заявка недоступна.')
            return
        async with cartoon_locks.setdefault(user_id, asyncio.Lock()):
            data = await context.get_data()
            if data.get('cartoon_video_failed'):
                await cartoon_video_support(event)
                return
            if not cartoon_product(data) or await context.get_state() != PosterStates.cartoon_manual_review:
                await event.ack(notification='Заявка недоступна.')
                return
            await event.ack(notification='Отправляю заявку…')
            await handoff_cartoon(event, context, user_id)

    @router.message_callback(F.callback.payload.startswith('cartoon_song:'))
    async def cartoon_song(event: MessageCallback, context: MemoryContext):
        if not await ensure_cartoon_access(event, context):
            return
        user_id = event.get_ids()[1]
        if user_id is None:
            await event.ack(notification='Откройте раздел мульт-открыток заново.')
            return
        lock = cartoon_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await event.ack(notification='Заказ уже обрабатывается. Подождите.')
            return
        async with lock:
            await select_cartoon_song(event, context)

    async def select_cartoon_song(event, context):
        data = await context.get_data()
        product = cartoon_product(data)
        song = event.callback.payload.removeprefix('cartoon_song:')
        if (event.message is None or not product or song not in AUDIO_FUN_SCENARIOS or not data.get('chosen_avatar')
                or (data.get('cartoon_theme') in MOTHER_THEMES and song!='audio_fun_'+mother_suffix(data.get('cartoon_theme')))
                or await context.get_state() not in (PosterStates.waiting_for_cartoon_song, PosterStates.waiting_for_cartoon_payment)):
            await event.ack(notification='Сначала выберите и одобрите аватар.')
            return
        await event.ack(notification='Песня выбрана.')
        if data.get('chosen_song') != song:
            await context.update_data(chosen_song_url=None, chosen_song_phrase=None)
        await context.update_data(chosen_song=song, video_song_phrase=None)
        await context.set_state(PosterStates.waiting_for_cartoon_song_phrase)
        await _reply(event, AUDIO_FUN_SCENARIOS[song][1])

    def cartoon_music_keyboard(token, attempt=1, *, admin=False):
        if attempt==2:
            rows=[('🎵 Выбрать вариант 1','cartoon_song_pick:1:'+token),('🎵 Выбрать вариант 2','cartoon_song_pick:2:'+token),('🎬 Создать видео','confirm_video_2')]
        else:rows=[('✅ Да, создать видео!','cartoon_music_ok:'+token),('🔄 Нет, изменить текст','cartoon_music_bad:'+token)]
        if admin:rows.append(('✍️ Переписать текст песни','admin_song_rewrite:'+token))
        return navigation_keyboard(rows)


    async def prepare_mother_song_variants(event, context):
        if not await ensure_cartoon_access(event, context):
            return
        import mother_song_variants
        data = dict(await context.get_data())
        session = data['cartoon_session_id']
        await context.set_state(PosterStates.cartoon_generating)
        if event.get_ids()[1] != admin_user_id:
            data['cartoon_auto_pipeline'] = True
            await context.update_data(cartoon_auto_pipeline=True)
        async def checkpoint():
            if (await context.get_data()).get('cartoon_session_id') != session:
                raise asyncio.CancelledError
            fields = {k:v for k,v in data.items() if k.startswith(('mother_song_variants', 'song_1_', 'song_2_'))
                      or k in ('selected_song_variant', 'video_song_url', 'chosen_song_url', 'audio_url')}
            await context.update_data(**fields)
            await persist_cartoon_state(context)
        error = None
        unknown = False
        try:
            await _reply(event, '🎵 Подготовлю два исполнения одного текста: тёплое и спокойное, второе — чуть веселее. Затем вы выберете песню для мультфильма.')
            await mother_song_variants.prepare(data, generator=song_generator, waiter=song_waiter, checkpoint=checkpoint)
        except asyncio.CancelledError:
            await asyncio.shield(checkpoint())
            raise
        except mother_song_variants.UnknownSongSubmission as exc:
            error = str(exc)
            unknown = True
        except Exception:
            logger.exception('Не удалось подготовить исполнения песни ко Дню матери:')
            error = 'Не удалось подготовить оба исполнения. Готовая песня и картинка сохранены. Можно выбрать доступный вариант или продолжить ожидание.'
        if (await context.get_data()).get('cartoon_session_id') != session:
            return
        variants = data.get('mother_song_variants') or {'items': {}}
        token = uuid4().hex
        keyboard = InlineKeyboardBuilder()
        for index in ('1', '2'):
            item = variants['items'].get(index, {})
            url = item.get('audio_url')
            if not url:
                continue
            try:
                if not item.get('preview_url'):
                    preview = await create_audio_preview(url)
                    if not isinstance(preview, str) or not (preview.startswith('https://') or is_private(preview)):
                        raise ValueError('Не получен фрагмент песни.')
                    item['preview_url'] = preview
                    await checkpoint()
                audio = await upload_audio_for_max(event.bot, item['preview_url'])
                await _reply(event, f'🎧 Вариант {index}: '+item['label'], attachments=[audio])
            except Exception:
                logger.warning('Не удалось отправить фрагмент исполнения; полная песня сохранена.')
                await _reply(event, f'🎧 Вариант {index}: '+item['label']+'\n'+url)
            keyboard.row(CallbackButton(text=f'🎵 Выбрать вариант {index}', payload=f'cartoon_song_pick:{index}:{token}'))
        if error and not unknown:
            keyboard.row(CallbackButton(text='🔄 Продолжить подготовку песен', payload='mother_songs_retry:'+token))
        if error:
            keyboard.row(LinkButton(text='🆘 Поддержка', url=SUPPORT_URL))
        if any(item.get('audio_url') for item in variants['items'].values()):
            keyboard.row(CallbackButton(text='🎬 Создать видео', payload='confirm_video_2'))
        keyboard.row(home_button())
        if event.get_ids()[1] == admin_user_id:
            keyboard.row(CallbackButton(text='✍️ Переписать текст песни', payload='admin_song_rewrite:'+token))
        sent = await _reply(event, error or 'Слова одинаковые, музыкальное исполнение разное. Выберите вариант 1 или 2, затем нажмите «Создать видео».', attachments=[keyboard.as_markup()])
        message_id = getattr(getattr(sent, 'body', None), 'mid', None)
        avatar = data.get('chosen_avatar')
        await context.update_data(song_attempt=2, cartoon_preview_token=token,
            cartoon_confirm_message_id=message_id if isinstance(message_id,str) else None,
            selected_song_variant=None, chosen_avatar_variant=data.get('chosen_avatar_variant') or 1,
            avatar_1_url=data.get('avatar_1_url') or avatar)
        await context.set_state(PosterStates.waiting_for_cartoon_music_review)
        await checkpoint()

    @router.message_callback(F.callback.payload.startswith('mother_songs_retry:'))
    async def mother_songs_retry(event: MessageCallback, context: MemoryContext):
        data = await context.get_data()
        if (event.message is None or event.callback.payload.split(':')[-1] != data.get('cartoon_preview_token')
                or data.get('cartoon_theme') not in MOTHER_THEMES
                or await context.get_state() != PosterStates.waiting_for_cartoon_music_review):
            await event.ack(notification='Используйте текущие кнопки песни.'); return
        lock = cartoon_locks.setdefault(event.get_ids()[1], asyncio.Lock())
        if lock.locked():
            await event.ack(notification='Подготовка уже выполняется.'); return
        await event.ack(notification='Продолжаю сохранённые задания…')
        async with lock:
            await prepare_mother_song_variants(event, context)

    async def prepare_cartoon_music_preview(event, context):
        data = dict(await context.get_data())
        story = data.get('cartoon_kling_story') or {}
        started_visuals = any(shot.get('image_url') or shot.get('task_id') or shot.get('video_submitting')
                              for shot in story.get('shots', []))
        if (data.get('cartoon_theme') in MOTHER_THEMES
                and song_review.approved(data, data.get('chosen_song_phrase'))
                and data.get('song_review_tags') and data.get('song_review_title')
                and not data.get('song_review_no_preview')
                and (data.get('mother_song_variants') or not started_visuals)):
            await prepare_mother_song_variants(event, context)
            return
        session = data.get('cartoon_session_id')
        attempt = data.get('song_attempt', 1)
        if attempt not in (1,2) or data.get('cartoon_video_failed'):
            return
        await context.set_state(PosterStates.cartoon_generating)
        if (event.get_ids()[1]!=admin_user_id or data.get('song_review_no_preview')) and song_review.approved(data,data.get('chosen_song_phrase')):
            data['cartoon_auto_pipeline']=True
            await context.update_data(cartoon_auto_pipeline=True)
            await persist_cartoon_state(context)
        try:
            await _reply(event, '🎵 Создаю песню... Подождите немного.')
            audio_url = data.get(f'song_{attempt}_url')
            if not audio_url:
                audio_url = await prepare_video_song(data, data['chosen_song'])
                if (await context.get_data()).get('cartoon_session_id') != session:
                    return
                data[f'song_{attempt}_url'] = audio_url
                data[f'song_{attempt}_phrase'] = data.get('chosen_song_phrase')
                await context.update_data(**video_cache(data), **{key:value for key,value in data.items() if key.startswith('song_')})
                await persist_cartoon_state(context)
            if ((event.get_ids()[1]!=admin_user_id or data.get('song_review_no_preview')) and
                    song_review.approved(data,data.get('chosen_song_phrase'))):
                data.update(selected_song_variant=attempt,cartoon_auto_pipeline=True)
                await context.update_data(selected_song_variant=attempt,cartoon_auto_pipeline=True)
                await persist_cartoon_state(context)
                await generate_confirmed_cartoon_video(event,context,data)
                return
            preview = data.get(f'song_{attempt}_preview_url')
            if not preview:
                preview = await create_audio_preview(audio_url)
                data[f'song_{attempt}_preview_url'] = preview
            if (await context.get_data()).get('cartoon_session_id') != session:
                return
            await context.update_data(**video_cache(data), **{key:value for key,value in data.items() if key.startswith('song_')})
            audio = await upload_audio_for_max(event.bot, preview)
            if (await context.get_data()).get('cartoon_session_id') != session:
                return
            token = uuid4().hex
            text = ('🎧 Вот ваш первый вариант песни. Всё нравится?' if attempt == 1
                    else '🎧 Вот второй вариант песни. Какой вам нравится больше?')
            sent = await _reply(event, text, attachments=[audio, cartoon_music_keyboard(token, attempt,admin=event.get_ids()[1]==admin_user_id)])
            if sent is None:
                raise RuntimeError('MAX не подтвердил отправку превью песни.')
            if (await context.get_data()).get('cartoon_session_id') == session:
                message_id = getattr(getattr(sent, 'body', None), 'mid', None)
                await context.update_data(cartoon_preview_token=token, selected_song_variant=1 if attempt == 1 else None,
                    cartoon_confirm_message_id=message_id if attempt == 2 and isinstance(message_id,str) else None)
                await context.set_state(PosterStates.waiting_for_cartoon_music_review)
        except Exception:
            logger.exception('Ошибка подготовки песни для мульт-открытки:')
            if (await context.get_data()).get('cartoon_session_id') == session:
                await context.set_state(PosterStates.waiting_for_cartoon_song_phrase)
                await _reply(event, 'Не удалось завершить подготовку песни. Данные и готовая песня сохранены. Обратитесь в поддержку, повторно оплачивать не нужно.')
        finally:
            if (await context.get_data()).get('cartoon_session_id') == session:
                await context.update_data(**video_cache(data), **{key:value for key,value in data.items() if key.startswith('song_')})
                await persist_cartoon_state(context)

    @router.message_callback(F.callback.payload.startswith('cartoon_music_ok:') | F.callback.payload.startswith('cartoon_music_bad:') | F.callback.payload.startswith('cartoon_song_pick:'))
    async def cartoon_music_review(event: MessageCallback, context: MemoryContext):
        if not await ensure_cartoon_access(event, context):
            return
        user_id = event.get_ids()[1]
        lock = cartoon_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await event.ack(notification='Мульт-открытка уже создаётся. Подождите.')
            return
        async with lock:
            data = dict(await context.get_data())
            # Upgrade an already issued preview without discarding its first song.
            if not data.get('song_1_url') and data.get('video_song_url'):
                data.update(song_1_url=data['video_song_url'], song_1_preview_url=data.get('video_song_preview_url'),
                            song_1_phrase=data.get('chosen_song_phrase'), song_attempt=data.get('song_attempt',1))
                await context.update_data(**{key:value for key,value in data.items() if key.startswith('song_')})
            parts = event.callback.payload.split(':')
            action, token = parts[0], parts[-1]
            if action == 'cartoon_song_pick' and (len(parts) != 3 or parts[1] not in ('1','2')):
                await event.ack(notification='Выберите один из двух вариантов.')
                return
            if (event.message is None or not cartoon_product(data) or not token or token != data.get('cartoon_preview_token')
                    or await context.get_state() != PosterStates.waiting_for_cartoon_music_review):
                await event.ack(notification='Используйте кнопки под текущим фрагментом песни.')
                return
            if action == 'cartoon_song_pick':
                selected = int(parts[1])
                url = data.get(f'song_{selected}_url')
                if data.get('song_attempt') != 2 or not url:
                    await event.ack(notification='Вариант недоступен.')
                    return
                await event.ack(notification=f'Выбран вариант {selected}. Нажмите «Создать видео».')
                await context.update_data(selected_song_variant=selected, chosen_song_url=url, video_song_url=url,
                    chosen_song_phrase=data.get(f'song_{selected}_phrase'), video_song_phrase=data.get(f'song_{selected}_phrase'))
                if data.get('mother_song_variants'):
                    from mother_stats import record
                    await record(user_id, mother_event(data,'mother_song_pick_'+str(selected)),
                                 str(data.get('cartoon_order_id') or data['cartoon_session_id'])+':'+data['mother_song_variants']['source'])
                await persist_cartoon_state(context)
                return
            if action == 'cartoon_music_bad' and (data.get('song_attempt',1) >= 2 or data.get('song_2_url')):
                await event.ack(notification='Доступно два варианта. Выберите один и создайте видео.')
                return
            if action == 'cartoon_music_ok' and data.get('song_attempt') == 2 and data.get('selected_song_variant') not in (1,2):
                await event.ack(notification='Сначала выберите вариант 1 или 2.')
                return
            await event.ack(notification='Выбор сохранён.')
            if action == 'cartoon_music_bad':
                await increment_counter('song_bad', user_id=user_id)
                await context.update_data(cartoon_preview_token=None, chosen_song_url=None, song_attempt=2, selected_song_variant=None)
                await context.set_state(PosterStates.waiting_for_cartoon_song_phrase)
                await _reply(event, MOTHER_DETAILS_PROMPT if data.get('cartoon_theme') in MOTHER_THEMES else CARTOON_SONG_PHRASE_PROMPT)
                await persist_cartoon_state(context)
                return
            await generate_confirmed_cartoon_video(event, context, data)

    async def generate_confirmed_cartoon_video(event, context, data, *, use_avatar_service=False):
        user_id = event.get_ids()[1]
        selected = data.get('selected_song_variant') or 1
        full_song = data.get(f'song_{selected}_url') or data.get('video_song_url')
        data.update(video_song_url=full_song, chosen_song_url=full_song, selected_song_variant=selected)
        await context.update_data(video_song_url=full_song, chosen_song_url=full_song, selected_song_variant=selected)
        await increment_counter('cartoon_auto_render' if data.get('cartoon_auto_pipeline') else 'song_ok', user_id=user_id)
        session = data['cartoon_session_id']
        await context.set_state(PosterStates.cartoon_generating)
        try:
            await _reply(event, '🎬 Продолжаю сохранённую версию мультфильма.' if data.get('cartoon_theme') in MOTHER_THEMES and (data.get('cartoon_kling_story') or {}).get('source',[None])[0]=='mother-one-character-heygen-seven-shots-v1' else '🎬 Создаю минутный мультфильм для мамы. Это займёт несколько минут; буду сообщать о готовности сцен.' if data.get('cartoon_theme') in MOTHER_THEMES else CARTOON_VIDEO_WAIT if data.get('cartoon_theme') else VIDEO_GENERATION_MESSAGE)
            original = data.get('original_image_url') or data['chosen_avatar']
            await context.update_data(original_image_url=original,
                **{f'avatar_{index}_url': url for index,url in data.get('avatar_urls',{}).items() if index in ('1','2')})
            full_song = data['video_song_url']
            prompt = CARTOON_VIDEO_PROMPTS.get(data.get('cartoon_theme')) or build_video_prompt(data.get('cartoon_mode',''))
            if not default_cartoon_video:
                if not data.get('video_merged_url'):
                    data['video_merged_url'] = await cartoon_video_generator(original, full_song)
            elif data.get('cartoon_theme') in MOTHER_THEMES and (data.get('cartoon_kling_story') or not (data.get('cartoon_kling_task_id') or data.get('cartoon_kling_video_url'))):
                if not data.get('video_merged_url'):
                    from mother_story import generate as generate_mother_story
                    async def checkpoint_story():
                        if (await context.get_data()).get('cartoon_session_id')!=session:raise asyncio.CancelledError
                        await context.update_data(**{key:value for key,value in data.items() if key.startswith('cartoon_kling_')})
                        await persist_cartoon_state(context)
                    data['video_merged_url']=await generate_mother_story(data,original,full_song,
                        checkpoint=checkpoint_story,progress=lambda text:_reply(event,text))
            elif not data.get('cartoon_theme'):
                data['video_merged_url'] = await render_video_with_song(data, original, data['chosen_song'])
            else:
                source = [original, prompt]
                if data.get('cartoon_kling_source') != source:
                    data.update(cartoon_kling_source=source, cartoon_kling_task_id=None, cartoon_kling_video_url=None)
                async def save_created_task(task_id):
                    if (await context.get_data()).get('cartoon_session_id') != session:
                        raise asyncio.CancelledError
                    data['cartoon_kling_task_id'] = task_id
                    await context.update_data(**{key:value for key,value in data.items() if key.startswith('cartoon_kling_')})
                    await persist_cartoon_state(context)

                if not data.get('cartoon_kling_video_url'):
                    if use_avatar_service:
                        data['cartoon_kling_video_url'] = await generate_video_from_avatar(
                            original, prompt, mode=data.get('cartoon_theme') or data.get('cartoon_mode',''),
                            people_count=0, task_id=data.get('cartoon_kling_task_id'), on_task_created=save_created_task)
                    else:
                        if not data.get('cartoon_kling_task_id'):
                            await save_created_task(await create_video_task(original, prompt))
                        data['cartoon_kling_video_url'] = await poll_video_task(data['cartoon_kling_task_id'], timeout=1200)
                if (await context.get_data()).get('cartoon_session_id') != session:
                    return
                key = [data['cartoon_kling_video_url'], full_song, VIDEO_MERGE_POLICY]
                if data.get('video_merged_source') != key or not data.get('video_merged_url'):
                    data['video_merged_url'] = await create_musical_video(original, full_song, animated_video_url=data['cartoon_kling_video_url'])
                    data['video_merged_source'] = key
            if (await context.get_data()).get('cartoon_session_id') != session:
                return
            if (not isinstance(data.get('video_merged_url'), str)
                    or not (data['video_merged_url'].startswith('https://') or is_private(data['video_merged_url'])) or is_video_placeholder(data['video_merged_url'])):
                raise ValueError('Не получена HTTPS-ссылка на готовое мульт-видео.')
            await context.update_data(**video_cache(data))
            video = await upload_video_for_max(event.bot, data['video_merged_url'])
            if (await context.get_data()).get('cartoon_session_id') != session:
                return
            sent = await _reply(event, '🎬 Ваша мульт-открытка готова! ' + data['video_merged_url'], attachments=[video,
                InlineKeyboardBuilder().row(download_button(text='⬇️ Скачать MP4', url=data['video_merged_url'])).row(
                    home_button()).as_markup()])
            if sent is None:
                raise RuntimeError('MAX не подтвердил отправку мульт-открытки.')
            if (await context.get_data()).get('cartoon_session_id') == session:
                await observe_delivery('cartoon', data.get('cartoon_order_id') or session, user_id, sent, video,
                                       inputs=(original, full_song, data.get('cartoon_kling_video_url'),
                                               data.get('cartoon_avatar_url'), data.get('photo')),
                                       outputs=(data['video_merged_url'],))
                if data.get('cartoon_order_id'):
                    await finish_cartoon_order(data['cartoon_order_id'], user_id)
                await increment_counter('video_success', user_id=user_id)
                if data.get('cartoon_theme') in MOTHER_THEMES:
                    from mother_stats import record
                    await record(user_id,mother_event(data,'mother_cartoon_ready'),str(data.get('cartoon_order_id') or session))
                await context.set_state(PosterStates.waiting_for_mode)
                await mark_completed_context(context, (original, full_song, data.get('cartoon_kling_video_url'),
                                                       data.get('cartoon_avatar_url'), data.get('photo'), data.get('video_merged_url')))
                await send_repeat_offer(event.bot,user_id,'cartoon','cartoon:'+str(data.get('cartoon_order_id') or session),admin_user_id=admin_user_id)
                await send_video_share(event.bot, user_id, bot_link=bot_link)
        except Exception:
            logger.exception('Ошибка генерации тематической мульт-открытки:')
            if (await context.get_data()).get('cartoon_session_id') == session:
                await increment_counter('video_fail', user_id=user_id)
                await context.update_data(cartoon_video_failed=True, cartoon_preview_token=None)
                if data.get('cartoon_order_id'):
                    await finish_cartoon_order(data['cartoon_order_id'], user_id, manual=True)
                await context.set_state(PosterStates.cartoon_manual_review)
                await cartoon_video_support(event)
        finally:
            if (await context.get_data()).get('cartoon_session_id') == session:
                await context.update_data(**video_cache(data), **{key:value for key,value in data.items() if key.startswith('cartoon_kling_')})
                await persist_cartoon_state(context)

    @router.message_callback(F.callback.payload == 'confirm_video_2')
    async def confirm_video_2(event: MessageCallback, context: MemoryContext):
        try:
            await event.ack(notification='Запускаю видео…')
            logger.info("Нажата кнопка 'Создать видео' после выбора второй песни")
            data = dict(await context.get_data())
            if not cartoon_product(data) or event.message is None or event.get_ids()[1] is None:
                logger.error("Данные из FSM потеряны")
                if event.message is not None:
                    await _reply(event, "❌ Ошибка данных. Пожалуйста, начните заново /start")
                return
            if not await ensure_cartoon_access(event, context, acknowledged=True):
                return
            lock = cartoon_locks.setdefault(event.get_ids()[1], asyncio.Lock())
            if lock.locked():
                await _reply(event, 'Мульт-открытка уже создаётся. Подождите.')
                return
            async with lock:
                data = dict(await context.get_data())
                if await context.get_state() != PosterStates.waiting_for_cartoon_music_review:
                    await _reply(event, 'Используйте кнопки под текущим сообщением мульт-открытки.')
                    return
                issued_message = data.get('cartoon_confirm_message_id')
                clicked_message = getattr(getattr(event.message, 'body', None), 'mid', None)
                if issued_message and clicked_message != issued_message:
                    await _reply(event, 'Используйте кнопку под текущими вариантами песни.')
                    return
                avatar_variant = data.get('chosen_avatar_variant')
                if avatar_variant not in (1,2):
                    avatar_variant = next((i for i in (1,2)
                        if data.get('chosen_avatar') and data['chosen_avatar'] ==
                        (data.get(f'avatar_{i}_url') or data.get('avatar_urls',{}).get(str(i)))), None)
                song_variant = data.get('selected_song_variant')
                avatar_url = (data.get(f'avatar_{avatar_variant}_url') or data.get('avatar_urls',{}).get(str(avatar_variant))
                              or data.get('chosen_avatar'))
                song_url = data.get(f'song_{song_variant}_url') or data.get('chosen_song_url')
                if (data.get('song_attempt') != 2 or avatar_variant not in (1,2) or song_variant not in (1,2)
                        or not data.get('cartoon_session_id')
                        or not all(isinstance(url,str) and url.startswith('https://') and urlsplit(url).hostname
                                   for url in (avatar_url,song_url))):
                    logger.error("Данные из FSM потеряны")
                    await _reply(event, "❌ Ошибка данных. Пожалуйста, начните заново /start")
                    return
                data.update(chosen_avatar_variant=avatar_variant, chosen_avatar=avatar_url, original_image_url=avatar_url,
                            selected_song_variant=song_variant, chosen_song_url=song_url, video_song_url=song_url)
                await context.update_data(chosen_avatar=avatar_url, original_image_url=avatar_url,
                                          chosen_song_url=song_url, video_song_url=song_url)
                await generate_confirmed_cartoon_video(event, context, data, use_avatar_service=True)
        except Exception:
            logger.exception("Ошибка обработчика confirm_video_2:")
            if event.message is not None:
                await cartoon_video_support(event)

    async def collect_card_role_info(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event):
            return
        data = await context.get_data()
        mode = data.get('mode')
        if mode not in ROLE_CARD_FIELDS:
            await context.clear()
            await context.set_state(PosterStates.waiting_for_mode)
            await _reply(event, 'Выберите шаблон открытки заново.', attachments=[main_keyboard()])
            return
        body = event.message.body
        text = (body.text or '').strip() if body else ''
        if not text or len(text) > MAX_THEME_INFO_LENGTH:
            await _reply(event, ROLE_CARD_QUESTIONS[mode] + f' До {MAX_THEME_INFO_LENGTH} символов. /cancel — отмена.')
            return
        await context.update_data(**{ROLE_CARD_FIELDS[mode]: text})
        await context.set_state(PosterStates.waiting_for_photo)
        await _reply(event, photo_request('Теперь загрузите фото для открытки. Затем напишите поздравление. /cancel — отмена.'))

    async def generate_role_video_preview(event, context):
        if not await ensure_music_access(event,context):
            return
        user_id = event.get_ids()[1]
        if user_id is None:
            return
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await _reply(event, 'Превью уже создаётся. Пожалуйста, подождите.')
            return
        async with lock:
            data = await context.get_data()
            mode = data['mode']
            session = data.get('card_role_session')
            info = data[ROLE_CARD_FIELDS[mode]]
            key = [mode, data['photo']['url'], info, data['card_text']]
            await context.set_state(PosterStates.generating)
            try:
                if data.get('video_preview_key') != key or not data.get('video_preview_url'):
                    await _reply(event, '🎨 Создаю превью открытки для видео...')
                    fixed = data.get('fixed_card_text') if data.get('fixed_card_text_source') == data['card_text'] else None
                    fixed = fixed or await fix_text_with_ai(data['card_text'])
                    if (await context.get_data()).get('card_role_session') != session:
                        return
                    urls = await postcard_generator(data['photo']['url'], mode, fixed, theme_info=info, preview=True)
                    if len(urls) != 1 or not isinstance(urls[0], str) or not (urls[0].startswith('https://') or is_private(urls[0])):
                        raise ValueError('Генератор не вернул HTTPS-ссылку превью.')
                    if (await context.get_data()).get('card_role_session') != session:
                        return
                    await context.update_data(video_preview_key=key, video_preview_url=urls[0], video_preview_counted=False,
                                              fixed_card_text=fixed, fixed_card_text_source=data['card_text'])
                    data = await context.get_data()
                if not data.get('video_preview_counted'):
                    await increment_generations(user_id, event_name=GENERATION_EVENTS[mode])
                    await context.update_data(video_preview_counted=True)
                    await send_offline_conversion(user_id, goal_id='bot_generation')
                image = await upload_image_for_max(event.bot, data['video_preview_url'])
                if (await context.get_data()).get('card_role_session') != session:
                    return
                sent = await _reply(event, 'Превью открытки для видео (PREVIEW):', attachments=[image])
                if sent is None:
                    raise RuntimeError('MAX не подтвердил отправку превью.')
                await show_video_songs(event, context)
            except Exception:
                logger.exception('Ошибка создания или отправки предметного превью для видео:')
                if (await context.get_data()).get('card_role_session') == session:
                    await context.set_state(PosterStates.waiting_for_card_text)
                    await persist_music_draft(event,context,'text')
                    await _reply(event, 'Не удалось создать или отправить превью. Отправьте поздравление ещё раз или /cancel; готовое превью будет использовано повторно.')

    def video_style_keyboard(screen):
        buttons = []
        for label, payload in CATEGORY_MENUS[screen][2]:
            if payload == 'mode_mother':
                label = '🤱 ' + MOTHER_MUSIC_TITLE
            target = ('back_to_main' if payload == 'back_to_main' else
                      'video_style:cat_cards' if payload == 'back_to_cards' else 'video_style:' + payload)
            buttons.append((label, target))
        if screen=='cat_cards':buttons.insert(1,(BIRTHDAY_TITLE,'video_style:mode_mother_bday'))
        return navigation_keyboard(buttons, columns=2,
            wide_payloads=('video_style:sub_bday','video_style:mode_mother_bday'))

    async def show_video_songs(event, context):
        await context.update_data(video_teacher_session_id=None, video_audio_delivery_session=None)
        await context.set_state(PosterStates.waiting_for_video_song)
        await persist_music_draft(event,context,'song')
        data = await context.get_data()
        if data.get('_song_seed') and song_review.approved(data,data.get('song_custom_text')):
            await context.update_data(video_song_scenario='audio_fun_'+mother_suffix(data.get('mode')) if data.get('mode') in MOTHER_MODES else 'audio_fun_universal')
            await finish_video_selection(event,context)
            return
        scenarios = VIDEO_SHORT_SCENARIOS if data.get('video_product') in {'animate', 'upsell'} else VIDEO_SONG_SCENARIOS
        if data.get('mode') in MOTHER_MODES:scenarios={key:AUDIO_FUN_SCENARIOS[key] for key in ('audio_fun_'+mother_suffix(data.get('mode')),)}
        buttons = [(label, key if key == 'audio_video_teacher' else 'video_song:' + key) for key, (label, _) in scenarios.items()]
        await _reply(event, '🎵 Выберите сценарий песни для видео-поздравления:',
                     attachments=[navigation_keyboard((*buttons, ('⬅️ Назад', 'cat_video')), columns=2, max_pair_label=18)])

    @router.message_callback(F.callback.payload == 'cat_video')
    async def video_menu(event: MessageCallback, context: MemoryContext):
        if event.message is None:
            await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return
        await event.ack(notification='Выберите стиль…')
        await open_music_menu(event,context)

    async def open_music_menu(event,context):
        await promo_image_credit_notice(event)
        user_id = event.get_ids()[1]
        if user_id is not None:
            await increment_counter('click_video_menu', user_id=user_id)
        await context.clear()
        await context.update_data(video_flow=True, video_amount_kopecks=29900, video_product='direct')
        await context.set_state(PosterStates.waiting_for_mode)
        try:
            video=await event.bot.upload_media(InputMedia(path=str(EXAMPLES_DIR/MUSICAL_EXAMPLE_FILE),type=UploadType.VIDEO))
            if not isinstance(video.payload.token,str) or not video.payload.token.strip():
                raise RuntimeError('MAX не вернул токен видео-примера.')
            await _reply(event,'🎵 Пример музыкальной открытки:',attachments=[video])
        except Exception:
            logger.exception('Не удалось отправить пример музыкальной открытки:')
            await _reply(event,'Видео-пример временно недоступен.')
        await _reply(event, '🎵 Создаем музыкальную открытку! Выберите стиль открытки:',
                     attachments=[video_style_keyboard('cat_cards')])

    async def persist_music_draft(event,context,stage):
        data=await context.get_data()
        if data.get('music_prepaid_id'):
            await save_musical_draft(data['music_prepaid_id'],event.get_ids()[1],data,stage)

    async def music_upfront_checkout(event,context,mode):
        user_id=event.get_ids()[1]
        if mode in MOTHER_MODES and user_id is not None:await increment_counter('click_'+mother_suffix(mode)+'_music',user_id=user_id)
        if user_id is None or mode not in POSTCARD_PROMPTS:
            await _reply(event,'Выберите сюжет музыкальной открытки заново.',attachments=[main_keyboard()])
            return
        if user_id==admin_user_id:
            await start_mode_photo(event,context,mode,video=True)
            return
        if payments is None:
            await _reply(event,'Оплата временно недоступна. Попробуйте позже.')
            return
        try:
            data=await context.get_data()
            order=await get_musical_order(data.get('music_prepaid_id',''))
            if not order or order['user_id']!=user_id or not order['prepaid'] or order['mode']!=mode:
                if await resume_repeat_checkout(event,user_id,'music_card'):
                    return
                key=await create_prepaid_musical_order(f'music_{user_id}_{uuid4().hex}',user_id,mode)
                order=await get_musical_order(key)
            if order['status']=='paid':
                await resume_music_inputs(event,context,order)
                return
            await context.clear()
            await context.update_data(video_flow=True,video_product='direct',mode=mode,
                                      video_amount_kopecks=order['amount_kopecks'],music_prepaid_id=order['order_id'])
            await context.set_state(PosterStates.waiting_for_video_payment)
            link=await payments.create_musical_payment_link(order_id=order['order_id'],
                amount=order['amount_kopecks']//100,description=order['product_name'])
            await _reply(event,f"Стоимость музыкальной открытки — {order['amount_kopecks']//100} ₽. "
                         'После оплаты загрузите фото, напишите поздравление и выберите песню. '
                         'Вы получите готовый MP4-файл.',attachments=[InlineKeyboardBuilder().row(
                             LinkButton(text=f"Оплатить {order['amount_kopecks']//100} ₽",url=link)).row(
                             CallbackButton(text='✅ Продолжить после оплаты',payload='music_resume:'+order['order_id'])).as_markup()])
        except Exception:
            logger.exception('Не удалось создать предварительный счёт музыкальной открытки:')
            await _reply(event,'Не удалось создать ссылку на оплату. Выберите сюжет ещё раз.')

    async def ensure_music_access(event,context):
        data=await context.get_data()
        if data.get('video_product')!='direct' or event.get_ids()[1]==admin_user_id:
            return True
        order=await get_musical_order(data.get('music_prepaid_id',''))
        if not order and data.get('music_checkout_id'):
            legacy=await get_musical_order(data['music_checkout_id'])
            if legacy and legacy['user_id']==event.get_ids()[1] and not legacy['prepaid']:
                if legacy['status']=='paid':
                    await _reply(event,'Этот заказ уже оплачен. Музыкальная открытка будет отправлена автоматически.')
                elif payments:
                    link=await payments.create_musical_payment_link(order_id=legacy['order_id'],
                        amount=legacy['amount_kopecks']//100,description=legacy['product_name'])
                    await _reply(event,'Продолжите оплату сохранённого заказа.',attachments=[InlineKeyboardBuilder().row(
                        LinkButton(text=f"Оплатить {legacy['amount_kopecks']//100} ₽",url=link)).as_markup()])
                return False
        if (order and order['user_id']==event.get_ids()[1] and order['status']=='paid'
                and order['prepaid'] and order['mode']==data.get('mode') and not order['input_ready']):
            return True
        if order and order['user_id']==event.get_ids()[1] and order['status']=='paid' and order['input_ready']:
            await _reply(event,'Этот заказ уже передан в сборку. Готовая музыкальная открытка придёт автоматически.')
            return False
        await music_upfront_checkout(event,context,data.get('mode'))
        return False

    async def resume_music_inputs(event,context,order):
        if order['input_ready']:
            await _reply(event,'Музыкальная открытка уже в очереди на создание или отправлена.')
            return
        draft=json.loads(order['draft'])
        if order['input_stage']=='photo' or not draft.get('photo'):
            await start_mode_photo(event,context,order['mode'],video=True,music_order_id=order['order_id'],seed=draft if draft.get('_song_seed') else None)
            return
        draft.update(music_prepaid_id=order['order_id'],video_flow=True,video_product='direct',mode=order['mode'])
        await context.set_data(draft)
        if order['input_stage']=='text':
            await context.set_state(PosterStates.waiting_for_card_text)
            await _reply(event,CARD_TEXT_PROMPT)
        elif order['input_stage']=='phrase' and draft.get('video_song_scenario') in VIDEO_SONG_SCENARIOS:
            await context.set_state(PosterStates.waiting_for_video_song_phrase)
            await _reply(event,MOTHER_DETAILS_PROMPT if draft.get('video_song_scenario') in MOTHER_SCENARIOS else VIDEO_SONG_CUSTOM_TEXT_PROMPT)
        else:
            await show_video_songs(event,context)

    async def show_saved_music_upsell(event, order):
        if order['status'] != 'paid':
            markup = InlineKeyboardBuilder()
            if order['payment_link']:
                markup.row(LinkButton(text=f"Оплатить {order['amount_kopecks'] // 100} ₽", url=order['payment_link']))
            markup.row(CallbackButton(text='Проверить оплату', payload='music_resume:'+order['order_id']))
            markup.row(CallbackButton(text='🏠 Главная страница', payload='back_to_main'))
            await _reply(event, 'Для этой открытки уже есть счёт. Если ссылка не открывается, обратитесь в поддержку.',
                         attachments=[markup.as_markup()])
            return
        if can_replace_paid_upsell_image(order, event.get_ids()[1]) and not order['running']:
            await _reply(event, 'Оплата и готовая песня сохранены. Можно загрузить открытку для повторной сборки.',
                         attachments=[navigation_keyboard((('📷 Загрузить готовую открытку',
                                                             'music_replace_image:'+order['order_id']),))])
            return
        text = ('Оплата подтверждена. Песня и музыкальная открытка создаются автоматически. Готовое видео пришлём сюда.'
                if not order['failed'] else 'Оплата сохранена. Не удалось завершить заказ, напишите в поддержку: '+order['order_id'])
        if order['delivered'] and order['result_url']:
            text = 'Ваша музыкальная открытка готова: '+order['result_url']
        await _reply(event, text, attachments=[main_keyboard()])

    @router.message_callback(F.callback.payload.startswith('music_replace_image:'))
    async def start_paid_music_reupload(event, context):
        await event.ack(notification='Проверяю заказ…')
        if event.message is None or event.message.recipient.chat_type != 'dialog':
            return
        user = event.get_ids()[1]
        order_id = event.callback.payload.removeprefix('music_replace_image:')
        order = await get_musical_order(order_id)
        if not can_replace_paid_upsell_image(order, user) or order['running']:
            await _reply(event, 'Этот заказ сейчас не принимает замену фото.')
            return
        await context.clear()
        await context.update_data(music_reupload_order=order_id)
        await context.set_state(PosterStates.waiting_for_paid_music_reupload)
        await _reply(event, 'Отправьте ранее полученную открытку как одно изображение. Повторной оплаты не будет. /cancel — отмена.')

    async def collect_paid_music_reupload(event, context):
        user = event.get_ids()[1]
        if user is None or event.message is None or event.message.recipient.chat_type != 'dialog' or is_bot_message(event):
            return
        lock = generation_locks.setdefault(user, asyncio.Lock())
        async with lock:
            if await context.get_state() != PosterStates.waiting_for_paid_music_reupload:
                return
            order_id = (await context.get_data()).get('music_reupload_order')
            order = await get_musical_order(order_id) if order_id else None
            if not can_replace_paid_upsell_image(order, user) or order['running']:
                await _reply(event, 'Заказ уже изменился. Откройте его по прежней кнопке продолжения.')
                return
            photos = [item.payload for item in (event.message.body.attachments or ())
                      if item.type == 'image' and isinstance(item.payload, PhotoAttachmentPayload) and item.payload.url]
            if len(photos) != 1:
                await _reply(event, 'Пришлите одну готовую открытку изображением.')
                return
            try:
                replacement = await retain_image_url(photos[0].url)
                if (await context.get_data()).get('music_reupload_order') != order_id:
                    return
                changed = await replace_paid_upsell_image(order_id, user, order['image_url'], replacement)
            except Exception:
                await _reply(event, 'Не удалось сохранить открытку. Отправьте её ещё раз.')
                return
            if not changed:
                await _reply(event, 'Заказ уже изменился. Откройте его по прежней кнопке продолжения.')
                return
            await context.clear()
            await context.set_state(PosterStates.waiting_for_mode)
            await _reply(event, 'Открытка сохранена. Бот соберёт видео с уже готовой песней по вашему оплаченному заказу.')

    @router.message_callback(F.callback.payload.startswith('music_resume:'))
    async def music_resume(event: MessageCallback,context: MemoryContext):
        await event.ack(notification='Проверяю оплату…')
        order=await get_musical_order(event.callback.payload.removeprefix('music_resume:'))
        if not order or order['user_id']!=event.get_ids()[1] or (not order['prepaid'] and order['tariff']!='upsell'):
            await _reply(event,'Музыкальный заказ недоступен.')
            return
        if order['status']!='paid':
            await _reply(event,'Оплата ещё не подтверждена. После оплаты нажмите «Продолжить после оплаты».')
            return
        if order['tariff']=='upsell':
            await show_saved_music_upsell(event, order)
            return
        if await context.get_state() in (PosterStates.generating,PosterStates.generating_video_teacher):
            await _reply(event,'Создание уже выполняется. Пожалуйста, подождите.')
            return
        await resume_music_inputs(event,context,order)

    @router.message_callback(F.callback.payload.startswith('video_style:'))
    async def video_style(event: MessageCallback, context: MemoryContext):
        if event.message is None:
            await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return
        data = await context.get_data()
        target = event.callback.payload.removeprefix('video_style:')
        if not data.get('video_flow') or target not in VIDEO_CARD_SCREENS | set(POSTCARD_PROMPTS):
            await event.ack(notification='Выберите видео заново.')
            await _reply(event, 'Откройте раздел видео заново.', attachments=[main_keyboard()])
            return
        await event.ack(notification='Выбираю стиль…')
        if target in POSTCARD_PROMPTS:
            user_id = event.get_ids()[1]
            if target == 'mode_mother' and user_id is not None:
                await increment_counter('click_mother_music_menu', user_id=user_id)
            await start_card_song_review(event, context, 'music', target)
        else:
            await context.clear()
            await context.update_data(video_flow=True, video_amount_kopecks=29900, video_product='direct')
            await context.set_state(PosterStates.waiting_for_mode)
            filenames, text, _ = CATEGORY_MENUS[target]
            if target == 'cat_cards':
                text = '🎵 Создаем музыкальную открытку! Выберите стиль открытки:'
            await send_menu_examples(event, filenames)
            await _reply(event, text, attachments=[video_style_keyboard(target)])

    @router.message_callback(F.callback.payload == 'music_attach_saved')
    async def start_saved_music_image(event, context):
        await event.ack(notification='Открываю…')
        user = event.get_ids()[1]
        if not user or event.message is None or event.message.recipient.chat_type != 'dialog':
            return
        existing = await recent_open_musical_upsells(user)
        if len(existing) == 1:
            await show_saved_music_upsell(event, existing[0])
            return
        if existing:
            await _reply(event, 'У вас есть незавершённые музыкальные открытки. Откройте нужный заказ по прежней кнопке.')
            return
        await context.clear()
        await context.update_data(music_saved_reload=True)
        await context.set_state(PosterStates.waiting_for_saved_music_image)
        await _reply(event, 'Прикрепите ранее полученную открытку как одно изображение. /cancel — отмена.')

    @router.message_created(PosterStates.waiting_for_saved_music_image)
    async def collect_saved_music_image(event, context):
        user = event.get_ids()[1]
        if not user or event.message is None or event.message.recipient.chat_type != 'dialog' or is_bot_message(event):
            return
        async with generation_locks.setdefault(user, asyncio.Lock()):
            if await context.get_state() != PosterStates.waiting_for_saved_music_image:
                return
            if await recent_open_musical_upsells(user):
                await _reply(event, 'Продолжите существующий заказ по прежней кнопке в чате.')
                return
            photos = [item.payload.url for item in (event.message.body.attachments or ())
                      if item.type == 'image' and isinstance(item.payload, PhotoAttachmentPayload) and item.payload.url]
            if len(photos) != 1:
                await _reply(event, 'Прикрепите одну открытку изображением.')
                return
            try:
                image_url = await retain_image_url(photos[0])
            except Exception:
                await _reply(event, 'Не удалось сохранить открытку. Прикрепите её ещё раз.')
                return
            if await context.get_state() != PosterStates.waiting_for_saved_music_image:
                return
            await context.update_data(mode='mode_modern_card', video_flow=True, video_product='upsell',
                                      video_amount_kopecks=14900, video_source_image=image_url)
            await show_video_songs(event, context)

    @router.message_callback(F.callback.payload.in_({'upsell_music', 'upsell_animate', 'upsell_video'}))
    async def video_upsell(event: MessageCallback, context: MemoryContext):
        if event.message is None:
            await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return
        await event.ack(notification='Открываю…')
        user_id = event.get_ids()[1]
        animate = event.callback.payload == 'upsell_animate'
        if user_id is not None:
            await increment_counter('click_music_upsell_149', user_id=user_id)
            if event.callback.payload != 'upsell_music':
                await increment_counter('click_video_animate_199' if animate else 'click_video_full_249', user_id=user_id)
        data = await context.get_data()
        image_url = data.get('last_image_url')
        if data.get('mode') not in POSTCARD_PROMPTS or not isinstance(image_url, str) or not (image_url.startswith('https://') or is_private(image_url)):
            await _reply(event, 'Сначала создайте открытку, затем выберите её анимацию или видео.', attachments=[main_keyboard()])
            return
        await context.update_data(video_flow=True, video_source_image=image_url,
                                  video_amount_kopecks=14900, video_product='upsell')
        await show_video_songs(event, context)

    @router.message_callback(F.callback.payload.startswith('video_song:') | (F.callback.payload == 'audio_video_teacher'))
    async def video_song(event: MessageCallback, context: MemoryContext):
        if event.message is None:
            await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return
        data = await context.get_data()
        if data.get('video_product')=='direct' and event.get_ids()[1]!=admin_user_id:
            order=await get_musical_order(data.get('music_prepaid_id',''))
            if not order or order['user_id']!=event.get_ids()[1] or order['status']!='paid' or order['input_ready']:
                await event.ack(notification='Проверяю оплату…')
                await ensure_music_access(event,context)
                return
        scenario = event.callback.payload.removeprefix('video_song:')
        scenarios = VIDEO_SHORT_SCENARIOS if data.get('video_product') in {'animate', 'upsell'} else VIDEO_SONG_SCENARIOS
        expected_price = {'direct': 29900, 'upsell': 14900, 'animate': 14900}.get(data.get('video_product'))
        if (not data.get('video_flow') or scenario not in scenarios or expected_price is None
                or data.get('video_amount_kopecks') not in (expected_price,friday.discount(expected_price))
                or await context.get_state() not in (PosterStates.waiting_for_video_song, PosterStates.waiting_for_video_payment)):
            await event.ack(notification='Выберите видео и заполните данные заново.')
            return
        user_id = event.get_ids()[1]
        if data.get('video_product') == 'direct':
            await event.ack(notification='Расскажите о герое песни…')
            if scenario == 'audio_video_teacher' and user_id is not None:
                await increment_counter('audio_scen_teacher_video', user_id=user_id)
            elif scenario in {'audio_fun_ny', 'audio_gift_ny'} and user_id is not None:
                await increment_counter('audio_scen_ny_video', user_id=user_id)
            await context.update_data(video_song_scenario=scenario, song_custom_text=None, video_song_phrase=None,
                                      video_teacher_details=None, video_song_lyrics=None, video_teacher_session_id=None,
                                      video_teacher_lyrics_source=None, video_song_tags=None, video_song_title=None)
            await context.set_state(PosterStates.waiting_for_video_song_phrase)
            await persist_music_draft(event,context,'phrase')
            await _reply(event, MOTHER_DETAILS_PROMPT if scenario in MOTHER_SCENARIOS else VIDEO_SONG_CUSTOM_TEXT_PROMPT)
            return
        if scenario == 'audio_video_teacher':
            await event.ack(notification='Жду данные учителя или тренера…')
            if user_id is not None:
                await increment_counter('audio_scen_teacher_video', user_id=user_id)
            await context.update_data(video_song_scenario=scenario, video_teacher_session_id=uuid4().hex,
                                      video_teacher_details=None, video_song_lyrics=None, video_teacher_lyrics_source=None,
                                      video_song_tags=None, video_song_title=None, video_song_phrase=None)
            await context.set_state(PosterStates.waiting_for_video_teacher_details)
            await _reply(event, TEACHER_DETAILS_PROMPT)
            return
        await event.ack(notification='Расскажите о герое песни…')
        if scenario in {'audio_fun_ny', 'audio_gift_ny'} and user_id is not None:
            await increment_counter('audio_scen_ny_video', user_id=user_id)
        await context.update_data(video_song_scenario=scenario, video_song_lyrics=None, video_song_tags=None,
                                  video_song_title=None, video_teacher_details=None, video_teacher_lyrics_source=None,
                                  video_teacher_session_id=None, video_song_phrase=None)
        await context.set_state(PosterStates.waiting_for_video_song_phrase)
        await _reply(event, scenarios[scenario][1])

    async def collect_video_song_phrase(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event):
            return
        state = await context.get_state()
        cartoon = state == PosterStates.waiting_for_cartoon_song_phrase
        if cartoon and not await ensure_cartoon_access(event, context):
            return
        if state not in (PosterStates.waiting_for_cartoon_song_phrase, PosterStates.waiting_for_video_song_phrase):
            return
        user_id = event.get_ids()[1]
        if user_id is None:
            return
        lock = (cartoon_locks if cartoon else video_text_locks).setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await _reply(event, 'Песня уже создаётся. Пожалуйста, подождите.')
            return
        async with lock:
            data = await context.get_data()
            await context.update_data(song_review_user=user_id)
            scenario = data.get('chosen_song' if cartoon else 'video_song_scenario')
            scenarios = AUDIO_FUN_SCENARIOS if cartoon else VIDEO_SONG_SCENARIOS
            if scenario not in scenarios:
                await _reply(event, 'Выберите сценарий песни заново.', attachments=[main_keyboard()])
                return
            body = event.message.body
            phrase = (body.text or '').strip() if body else ''
            if not phrase or len(phrase) > (500 if scenario in MOTHER_SCENARIOS else 1000):
                await _reply(event, (MOTHER_DETAILS_PROMPT if scenario in MOTHER_SCENARIOS else CARTOON_SONG_PHRASE_PROMPT if cartoon and data.get('cartoon_theme') else
                                     VIDEO_SONG_CUSTOM_TEXT_PROMPT if not cartoon and data.get('video_product') == 'direct'
                                     else scenarios[scenario][1]) + ' /cancel — отмена.')
                return
            if cartoon and data.get('song_2_url') and data.get('song_attempt') == 2:
                await prepare_cartoon_music_preview(event, context)
                return
            changes = {'video_song_phrase': phrase}
            if not cartoon and data.get('video_product') == 'direct':
                changes['song_custom_text'] = phrase
            if cartoon:
                if data.get('chosen_song_phrase') != phrase:
                    changes['chosen_song_url'] = None
                changes['chosen_song_phrase'] = phrase
            await context.update_data(**changes)
            if await song_review.prepare(event,context,flow='cartoon' if cartoon else 'video',details=phrase,label=CARTOON_THEMES[data['cartoon_theme']] if cartoon and data.get('cartoon_theme') else scenarios[scenario][0],audio_format='fun',style=data.get('song_style'),writer=lyric_writer,admin=admin_user_id):
                if cartoon:await persist_cartoon_state(context)
                else:await persist_music_draft(event,context,'phrase')
                return
            if not cartoon:
                await persist_music_draft(event,context,'phrase')
            if cartoon:
                await prepare_cartoon_music_preview(event, context)
            else:
                await finish_video_selection(event, context)

    async def collect_video_teacher_details(event: MessageCreated, context: MemoryContext):
        user_id = event.get_ids()[1]
        if is_bot_message(event) or user_id is None:
            return
        if not await ensure_music_access(event,context):
            return
        lock = video_text_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await _reply(event, 'Текст песни уже создаётся. Пожалуйста, подождите.')
            return
        async with lock:
            data = await context.get_data()
            session = data.get('video_teacher_session_id')
            if not session or data.get('video_song_scenario') != 'audio_video_teacher' or await context.get_state() != PosterStates.waiting_for_video_teacher_details:
                await _reply(event, 'Выберите сценарий для видео заново.', attachments=[main_keyboard()])
                return
            body = event.message.body
            details = (body.text or '').strip() if body else ''
            if not details or len(details)>1000:
                await _reply(event, TEACHER_DETAILS_PROMPT)
                return
            await context.update_data(video_teacher_details=details,video_song_phrase=details)
            if await song_review.prepare(event,context,flow='teacher',details=details,label=TEACHER_SCENARIO_TITLE,audio_format='fun',writer=lyric_writer,admin=admin_user_id):return
            try:
                prompt, tags, title = build_song_request(details, TEACHER_SCENARIO_TITLE, 'fun')
                await context.set_state(PosterStates.generating_video_teacher)
                await _reply(event, '🎵 Создаю песню-благодарность на «Вы» для видео...')
                lyrics = data.get('video_song_lyrics') if data.get('video_teacher_lyrics_source') == details else None
                lyrics = lyrics or await lyric_writer(prompt, tags, title)
                validate_song_arguments(lyrics, tags, title)
                if (await context.get_data()).get('video_teacher_session_id') != session:
                    return
                await context.update_data(video_teacher_details=details, video_song_phrase=details, video_teacher_lyrics_source=details,
                                          video_song_lyrics=lyrics, video_song_tags=tags, video_song_title=title)
                await finish_video_selection(event, context)
            except Exception:
                logger.exception('Ошибка генерации текста благодарности для видео:')
                if (await context.get_data()).get('video_teacher_session_id') == session:
                    await context.set_state(PosterStates.waiting_for_video_teacher_details)
                    await _reply(event, 'Не удалось создать текст песни. Отправьте данные ещё раз или /cancel для отмены.')

    async def finish_video_selection(event, context):
        user_id = event.get_ids()[1]
        if user_id is None:
            return
        lock = video_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await _reply(event, 'Видео уже создаётся. Пожалуйста, подождите.')
            return
        async with lock:
            await run_selected_video(event, context)

    @router.message_callback(F.callback.payload == 'retry_video_song_audio')
    async def retry_video_song_audio(event: MessageCallback, context: MemoryContext):
        data = await context.get_data()
        if (event.message is None or not data.get('video_flow') or data.get('video_song_scenario') not in VIDEO_SONG_SCENARIOS
                or await context.get_state() != PosterStates.waiting_for_video_song):
            await event.ack(notification='Откройте раздел видео заново.')
            return
        await event.ack(notification='Продолжаю создание открытки…')
        await finish_video_selection(event, context)

    async def run_selected_video(event, context):
        if not await ensure_music_access(event,context):
            return
        user_id = event.get_ids()[1]
        data = await context.get_data()
        scenario = data['video_song_scenario']
        scenarios = VIDEO_SHORT_SCENARIOS if data.get('video_product') in {'animate', 'upsell'} else VIDEO_SONG_SCENARIOS
        await context.set_state(PosterStates.waiting_for_video_payment)
        if admin_user_id is not None and user_id == admin_user_id:
            await context.set_state(PosterStates.generating)
            generation_id = uuid4().hex
            await context.update_data(video_generation_id=generation_id)
            video_data = dict(await context.get_data())
            try:
                if default_card_video:
                    result = await generate_card_video(video_data, progress=lambda: _reply(event, MUSICAL_VIDEO_WAIT_MESSAGE))
                else:
                    await _reply(event, MUSICAL_VIDEO_WAIT_MESSAGE)
                    if video_data.get('video_product') == 'direct' or scenario == 'audio_video_teacher':
                        await prepare_video_song(video_data, scenario)
                    if (await context.get_data()).get('video_generation_id') != generation_id:
                        return
                    result = await video_generator(video_data)
                if (await context.get_data()).get('video_generation_id') != generation_id:
                    return
                if is_video_placeholder(result):
                    image_url = (video_data.get('video_source_image') or video_data.get('chosen_avatar')
                                 or (video_data.get('photo') or {}).get('url'))
                    song_url = video_data.get('chosen_song_url') or video_data.get('video_song_url') or ''
                    await save_pending_video(event.get_ids()[1], image_url, song_url, mode=video_data.get('mode') or '', render_kind='musical')
                    await _reply(event, PENDING_VIDEO_MESSAGE, attachments=[main_keyboard()])
                    await context.set_state(PosterStates.waiting_for_mode)
                    return
                if not isinstance(result, str) or not (result.startswith('https://') or is_private(result)):
                    raise ValueError('Генератор видео не вернул HTTPS-ссылку.')
                video_attachment = await upload_video_for_max(event.bot, result)
                if (await context.get_data()).get('video_generation_id') != generation_id:
                    return
                sent = await _reply(event, '🎵 Ваша музыкальная открытка готова: ' + result, attachments=[
                    InlineKeyboardBuilder().row(download_button(text='⬇️ Скачать видео', url=result)).row(
                        home_button()).as_markup(), video_attachment])
                if sent is None:
                    raise RuntimeError('MAX не подтвердил отправку музыкальной открытки.')
                await observe_delivery('musical_card', generation_id, user_id, sent, video_attachment,
                                       inputs=(video_data.get('video_source_image'), video_data.get('photo'),
                                               video_data.get('chosen_song_url'), video_data.get('video_song_url')),
                                       outputs=(result,))
                await context.update_data(video_complete=True, video_result_url=result)
                if data.get('mode') in MOTHER_MODES:
                    from mother_stats import record
                    await record(user_id,mother_event(data,'mother_music_ready'),str(data.get('music_prepaid_id') or data.get('video_generation_id') or result))
                await context.set_state(PosterStates.waiting_for_mode)
                await mark_completed_context(context, (video_data.get('video_source_image'), video_data.get('photo'),
                                                        video_data.get('chosen_song_url'), video_data.get('video_song_url'), result))
                await send_video_share(event.bot, event.get_ids()[1], bot_link=bot_link)
            except Exception:
                logger.exception('Ошибка создания музыкальной открытки:')
                if (await context.get_data()).get('video_generation_id') != generation_id:
                    return
                await context.set_state(PosterStates.waiting_for_video_song)
                await _reply(event, 'Не удалось создать видео. Подробности записаны в журнал. Выберите песню ещё раз.')
            finally:
                if video_data.get('video_source_image') and (await context.get_data()).get('video_generation_id') == generation_id:
                    await context.update_data(video_source_image=video_data['video_source_image'])
                if (await context.get_data()).get('video_generation_id') == generation_id:
                    await context.update_data(**video_cache(video_data))
            return
        if data.get('video_product')=='direct':
            await context.set_state(PosterStates.generating)
            token=uuid4().hex
            await context.update_data(music_material_session=token)
            await _reply(event,MUSICAL_VIDEO_WAIT_MESSAGE)
            try:
                image_url=await prepare_card_video_image(data)
                if (await context.get_data()).get('music_material_session')!=token:
                    await save_musical_draft(data['music_prepaid_id'],event.get_ids()[1],data,'phrase')
                    return
                async def checkpoint():
                    await save_musical_draft(data['music_prepaid_id'],event.get_ids()[1],data,'phrase')
                await checkpoint()
                audio_url=await prepare_video_song(data,scenario,checkpoint=checkpoint)
                if (await context.get_data()).get('music_material_session')!=token:
                    await save_musical_draft(data['music_prepaid_id'],event.get_ids()[1],data,'phrase')
                    return
                await set_musical_inputs(data['music_prepaid_id'],event.get_ids()[1],image_url,audio_url)
                await context.update_data(video_source_image=image_url,**video_cache(data))
                await context.set_state(PosterStates.waiting_for_mode)
            except asyncio.CancelledError:
                await asyncio.shield(save_musical_draft(data['music_prepaid_id'],event.get_ids()[1],data,'phrase'))
                raise
            except Exception:
                logger.exception('Не удалось подготовить материалы оплаченной музыкальной открытки:')
                await save_musical_draft(data['music_prepaid_id'],event.get_ids()[1],data,'phrase')
                if (await context.get_data()).get('music_material_session')!=token:
                    return
                await context.update_data(video_source_image=data.get('video_source_image'),**video_cache(data))
                await context.set_state(PosterStates.waiting_for_video_song_phrase)
                await persist_music_draft(event,context,'phrase')
                await _reply(event,'Не удалось завершить создание. Оплата и материалы сохранены. '
                             'Продолжите заказ по кнопке.',attachments=[navigation_keyboard((
                                 ('Продолжить','music_resume:'+data['music_prepaid_id']),))])
            return
        price = data['video_amount_kopecks'] // 100
        text = (f'Стоимость музыкальной открытки — {price} ₽. '
                'Вы получите готовый MP4-файл с вашей открыткой и персональной песней, который можно отправить в мессенджере.')
        if payments is None:
            await _reply(event, text + '\n\nОплата временно недоступна. Попробуйте позже.',
                attachments=[navigation_keyboard(((f'Повторить оплату {price} ₽', 'retry_music_checkout'), ('⬅️ Назад', 'back_to_main')))])
            return
        token = uuid4().hex
        await context.update_data(music_checkout_session=token)
        await context.set_state(PosterStates.generating)
        checkout = dict(await context.get_data())
        try:
            source = checkout.get('music_builder_request')
            from_saved = checkout.get('music_saved_reload') is True
            if from_saved:
                existing_orders = await recent_open_musical_upsells(event.get_ids()[1])
                if existing_orders:
                    await show_saved_music_upsell(event, existing_orders[0])
                    return
            if source:
                user = event.get_ids()[1]
                from database import get_postcard_request

                card = await get_postcard_request(source, user)
                if not card or card['status'] not in ('generated', 'delivered'):
                    await _reply(event, 'Открытка недоступна.')
                    return
                existing = await get_open_upsell_for_postcard(source, user, card['result_url'])
                if existing and (existing['status'] == 'paid' or existing['payment_link']):
                    await show_saved_music_upsell(event, existing)
                    return
            # The finished postcard already exists. No image/music generation before payment.
            image_url = checkout.get('video_source_image')
            details = (checkout.get('video_song_phrase') or checkout.get('video_teacher_details')
                       or checkout.get('song_details') or checkout.get('card_text')
                       or checkout.get('teacher_info') or checkout.get('coach_info')
                       or 'Пожелания счастья, радости и исполнения мечты')
            label = VIDEO_SONG_SCENARIOS[scenario][0]
            notes, tags, title = build_song_request(details, label, 'fun',
                TEACHER_MUSIC_TAGS if checkout.get('mode') == 'mode_coach' else None)
            notes, tags, title = song_review.arguments(checkout, details, (notes, tags, title))
            lyrics = (checkout.get('song_review_lyrics') if song_review.approved(checkout, details)
                      else checkout.get('video_song_lyrics'))
            if not lyrics:
                lyrics = await lyric_writer(notes, tags, title)
            validate_song_arguments(lyrics, tags, title)
            cached_lyrics = checkout.get('video_song_lyrics')
            checkout['video_song_lyrics'] = lyrics
            draft = {'lyrics': lyrics, 'tags': tags, 'title': title}
            key = [image_url, lyrics, tags, title]
            previous = checkout.get('music_checkout_source')
            order = await get_musical_order(checkout['music_checkout_id']) if checkout.get('music_checkout_id') else None
            # Preserve invoices/materials prepared by the previous release too.
            legacy_match = (order and not order['prepaid'] and isinstance(previous, list)
                            and cached_lyrics == lyrics
                            and checkout.get('video_song_source') == [scenario, details]
                            and previous[:3] == [image_url, checkout.get('video_song_url'), 'upsell']
                            and (order['image_url'], order['audio_url']) == (image_url, previous[1]))
            if (not order or order['user_id'] != event.get_ids()[1] or order['tariff'] != 'upsell'
                    or (previous != key and not legacy_match)
                    or friday.base_order(order)['amount_kopecks'] != 14900):
                order = None
            order_id = order['order_id'] if order else None
            if (await context.get_data()).get('music_checkout_session') != token:
                return
            if order and order['status'] == 'paid':
                keyboard = InlineKeyboardBuilder().row(CallbackButton(text='⬅️ Главное меню', payload='back_to_main'))
                if order['result_url']:
                    keyboard.row(download_button(text='⬇️ Скачать MP4', url=order['result_url']))
                await _reply(event, 'Этот заказ уже оплачен. Музыкальная открытка будет отправлена автоматически.', attachments=[keyboard.as_markup()])
                return
            if not order:
                new_order_id = f'music_{event.get_ids()[1]}_{uuid4().hex}'
                order_id = await create_prepaid_musical_upsell(
                    new_order_id, event.get_ids()[1], image_url, draft,
                    **({'source_postcard_id': source} if source else {}),
                    **({'exclusive_active': True} if from_saved else {}),
                )
                order = await get_musical_order(order_id)
                if order['status'] == 'paid' or (from_saved and order_id != new_order_id):
                    await show_saved_music_upsell(event, order)
                    return
            if (await context.get_data()).get('music_checkout_session') != token:
                return
            await context.update_data(music_checkout_id=order_id, music_checkout_source=key)
            price=order['amount_kopecks']//100
            text=(f'Стоимость музыкальной открытки — {price} ₽. Вы получите готовый MP4-файл с вашей открыткой и персональной песней, который можно отправить в мессенджере.')
            if order.get('promo_token'):
                text+=' Скидка 20%.'
            link = await payments.create_musical_payment_link(order_id=order_id, amount=price, description=order['product_name'])
            if source or from_saved:
                await update_musical_order(order_id, payment_link=link)
            if (await context.get_data()).get('music_checkout_session') != token:
                return
            sent = await _reply(event, text, attachments=[InlineKeyboardBuilder().row(
                LinkButton(text=f'Оплатить {price} ₽', url=link)).row(
                CallbackButton(text='Продолжить после оплаты', payload='music_resume:'+order_id)).row(
                CallbackButton(text='⬅️ Назад', payload='back_to_main')).as_markup()])
            if sent is None:
                raise RuntimeError('MAX не подтвердил отправку платёжной ссылки.')
        except Exception:
            logger.exception('Ошибка подготовки оплаты музыкальной открытки:')
            if (await context.get_data()).get('music_checkout_session') == token:
                await _reply(event, 'Не удалось создать ссылку на оплату. Данные сохранены, попробуйте ещё раз.',
                    attachments=[navigation_keyboard((('Повторить оплату', 'retry_music_checkout'),))])
        finally:
            if (await context.get_data()).get('music_checkout_session') == token:
                if checkout.get('video_source_image'):
                    await context.update_data(video_source_image=checkout['video_source_image'])
                await context.update_data(**video_cache(checkout))
                await context.set_state(PosterStates.waiting_for_video_payment)

    @router.message_callback(F.callback.payload == 'retry_music_checkout')
    async def retry_music_checkout(event: MessageCallback, context: MemoryContext):
        data = await context.get_data()
        if (event.message is None or not data.get('video_flow') or not data.get('video_song_scenario')
                or await context.get_state() != PosterStates.waiting_for_video_payment):
            await event.ack(notification='Откройте музыкальные открытки заново.')
            return
        await event.ack(notification='Готовлю оплату…')
        lock = video_locks.setdefault(event.get_ids()[1], asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            await run_selected_video(event, context)

    @router.message_callback(F.callback.payload.in_({*CATEGORY_MENUS, "back_to_cards", OPEN_NEWYEAR_CARDS}))
    async def category_menu(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Открываю…")
        await show_category_menu(event, context, event.callback.payload)

    async def show_category_menu(event, context, payload):
        if payload in ('cat_cards', 'back_to_cards'):
            # Isolated postcard funnel; music/video and all other category routes stay unchanged.
            from postcard_builder import open_builder
            user_id = event.get_ids()[1]
            lock = generation_locks.setdefault(user_id, asyncio.Lock())
            if lock.locked():
                await _reply(event, 'Открытка уже создаётся. Пожалуйста, подождите.')
                return
            async with lock:
                await send_menu_examples(event, CATEGORY_MENUS['cat_cards'][0])
                await open_builder(event, context, _reply)
            return
        await context.clear()
        await context.set_state(PosterStates.waiting_for_mode)
        screen = {"back_to_cards": "cat_cards", OPEN_NEWYEAR_CARDS: "sub_ny"}.get(payload, payload)
        if screen in ('cat_audio','cat_photo'):
            await promo_image_credit_notice(event)
        filenames, text, buttons = CATEGORY_MENUS[screen]
        if screen == 'sub_ny':
            newyear_buttons = tuple((scene.title, TEMPLATE_PAYLOAD + key) for key, scene in NEWYEAR_CARD_TEMPLATES.items())
            buttons = (*buttons[:-1], *newyear_buttons, buttons[-1])
        interest_event = {"cat_photo": "click_photo", "cat_audio": "click_audio",
                          "cat_meditation": "click_meditation"}.get(screen)
        user_id = event.get_ids()[1]
        if screen == 'sub_ny' and event.message.recipient.chat_type == 'dialog' and user_id is not None:
            await increment_counter(OPEN_NEWYEAR_CARDS, user_id=user_id)
        if interest_event is not None and user_id is not None:
            await increment_counter(interest_event, user_id=user_id)
        await send_menu_examples(event, filenames)
        await _reply(event, text=friday.menu_text(text), attachments=[navigation_keyboard(buttons, columns=2 if screen in ('cat_cards','cat_vision','cat_audio') or screen.startswith('sub_') else 1, max_pair_label=18 if screen=='cat_audio' else 28, sale_prices=True)])

    @router.message_callback(F.callback.payload.in_(set(AUDIO_CLICK_EVENTS)))
    async def audio_tariff_soon(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Показываю тариф…")
        user_id = event.get_ids()[1]
        if user_id is not None:
            await increment_counter(AUDIO_CLICK_EVENTS[event.callback.payload], user_id=user_id)
        await context.clear()
        await context.set_state(PosterStates.waiting_for_mode)
        if event.callback.payload == "audio_tariff_fun":
            buttons = [(label, payload) for payload, (label, _) in AUDIO_FUN_SCENARIOS.items()]
            await _reply(event, friday.menu_text(AUDIO_FUN_MENU_TEXT),
                         attachments=[navigation_keyboard((*buttons, ("⬅️ Назад", "cat_audio")), columns=2, max_pair_label=18)])
            return
        await _reply(
            event,
            AUDIO_GIFT_TEXT,
            attachments=[navigation_keyboard((("Выбрать сценарий", "gift_choose_scenario"),
                                              ("⬅️ Назад", "cat_audio")))],
        )

    @router.message_callback(F.callback.payload.in_(set(AUDIO_FUN_SCENARIOS)))
    async def audio_fun_scenario(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Жду детали песни…")
        scenario = event.callback.payload.removeprefix("audio_fun_")
        user_id = event.get_ids()[1]
        if user_id is not None:
            await increment_counter(AUDIO_FUN_COUNTERS[event.callback.payload], user_id=user_id)
        await context.clear()
        if 'audio_fun_'+scenario in MOTHER_SCENARIOS:
            await _reply(event,friday.menu_text('🎵 Для мамы подготовим полную песню. Стоимость — 290 ₽.'))
        await context.update_data(song_scenario=scenario)
        if await song_review.start_questions(event,context,flow='fun',prompt=AUDIO_FUN_SCENARIOS[event.callback.payload][1],state=PosterStates.waiting_for_song_details):return
        await context.set_state(PosterStates.waiting_for_song_details)
        await _reply(event, AUDIO_FUN_SCENARIOS[event.callback.payload][1],
                     attachments=[navigation_keyboard((("⬅️ Назад", "audio_tariff_fun"),))])

    @router.message_callback(F.callback.payload == "gift_choose_scenario")
    async def gift_choose_scenario(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Выберите сценарий…")
        await context.clear()
        await context.set_state(PosterStates.waiting_for_mode)
        buttons = [(label, payload) for payload, (label, _) in AUDIO_GIFT_SCENARIOS.items()]
        await _reply(event, AUDIO_GIFT_SCENARIO_TEXT,
                     attachments=[navigation_keyboard((*buttons, ("⬅️ Назад", "audio_tariff_gift")), columns=2, max_pair_label=18)])

    @router.message_callback(F.callback.payload.in_(set(AUDIO_GIFT_SCENARIOS)))
    async def gift_scenario(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Жду детали песни…")
        payload = event.callback.payload
        scenario = gift_scenario_name(payload)
        user_id = event.get_ids()[1]
        if user_id is not None:
            await increment_counter(AUDIO_GIFT_COUNTERS[payload], user_id=user_id)
        await context.clear()
        await context.update_data(gift_scenario=scenario)
        if await song_review.start_questions(event,context,flow='gift',prompt=AUDIO_GIFT_SCENARIOS[payload][1],state=GIFT_SCENARIO_STATES[payload]):return
        await context.set_state(GIFT_SCENARIO_STATES[payload])
        await _reply(event, AUDIO_GIFT_SCENARIOS[payload][1],
                     attachments=[navigation_keyboard((("⬅️ Назад", "gift_choose_scenario"),))])

    async def send_song_result(event, tracks: list[dict], audio_format: str, *, can_regenerate=True, operation=None) -> None:
        text = "🎧 Ваши треки готовы!" if len(tracks) > 1 else "🎧 Ваша песня готова!"
        from commercial_recovery import active
        buttons = []
        media = []
        for index, track in enumerate(tracks, 1):
            text += f"\n\nВариант {index}: {track['title']}"
            if active():
                media.append(await upload_audio_for_max(event.bot, track['audioUrl']))
            else:
                text += '\n' + track['audioUrl']
            payload = f"audio_download_fun_{index}" if audio_format == "fun" else f"audio_download_gift_{index}"
            buttons.append((f"Скачать вариант {index}", payload))
        if can_regenerate:
            buttons.append(('🔄 Не то, ещё раз (бесплатно)', 'audio_regenerate'))
        buttons.append(('🆘 Написать в поддержку', 'help_support'))
        buttons.append(("⬅️ Назад", "cat_audio"))
        buttons.append(("🏠 Главный экран", "back_to_main"))
        keyboard = InlineKeyboardBuilder()
        for label, payload in buttons:
            keyboard.row(LinkButton(text=label, url=SUPPORT_URL) if payload == 'help_support' else CallbackButton(text=label, payload=payload))
        sent = await _reply(event, text, attachments=[*media, keyboard.as_markup()])
        if operation and sent is not None:
            for index, (track, uploaded) in enumerate(zip(tracks, media)):
                await observe_delivery('song', operation, event.get_ids()[1], sent, uploaded, slot=index,
                                       slots=len(tracks), outputs=(track['audioUrl'],))

    async def generate_gift_preview(event, context):
        user_id = event.get_ids()[1]
        if user_id is None:
            return
        lock = preview_locks.setdefault(user_id, asyncio.Lock())
        claimed = False
        order_id = None
        try:
            async with lock:
                data = await context.get_data()
                scenario, details = data.get('gift_scenario'), data.get('gift_details')
                key = audio_scenario_key(scenario, 'gift')
                if key not in AUDIO_GIFT_SCENARIOS or not isinstance(details, str) or not details.strip():
                    raise InvalidSongArguments('Выберите сценарий и заполните детали песни заново.')
                style_key=data['song_review_tags'] if song_review.approved(data,details) else data.get('song_style')
                order = await find_gift_preview_order(user_id, scenario, details, style_key)
                if order and song_review.approved(data,details) and order.get('lyrics')!=data['song_review_lyrics']:order=None
                if not order:
                    prompt, tags, title = build_song_request(details, AUDIO_GIFT_SCENARIOS[key][0], 'gift', data.get('song_style'))
                    prompt,tags,title=song_review.arguments(data,details,(prompt,tags,title))
                    validate_song_arguments(prompt, tags, title)
                    order_id = f'audio-{user_id}-{uuid4().hex}'
                    await create_audio_order(order_id, user_id, 'gift', scenario, details, style_key, prompt, tags, title)
                    if song_review.approved(data,details):await update_audio_order(order_id,lyrics=data['song_review_lyrics'])
                    order = await get_audio_order(order_id)
                order_id = order['order_id']
                await context.update_data(audio_checkout_id=order_id)
                if order['preview_url']:
                    await PaidAudioWorker(event.bot, payments=payments, admin_user_id=admin_user_id).deliver_preview(order)
                    return
                # Превью не публикуется в фоновую очередь. Этот обработчик ждёт результат сам.
                claimed = await claim_audio_order(order_id, inline_preview=True)
                if not claimed:
                    await _reply(event, 'Этот заказ уже обрабатывается. Дождитесь результата, повторно оплачивать не нужно.')
                    return
                await _reply(event, '🎵 Создаю песню и фрагмент для прослушивания. Пришлю превью, как только оно будет готово. Оплачивать пока ничего не нужно.')
                tracks = json.loads(order['tracks_json']) if order['tracks_json'] else None
                if not tracks:
                    job_id = order['job_id']
                    if not job_id:
                        if order['submit_started']:
                            raise AudioNotConfigured('Отправка в TTAPI не подтверждена. Обратитесь в поддержку; не создавайте повторный заказ.')
                        prompt, tags, title = order['prompt'], order['tags'], order['title']
                        validate_song_arguments(prompt, tags, title)
                        logger.info('Готовлю текст песни для пользователя %s', user_id)
                        prompt = order['lyrics'] or await lyric_writer(prompt, tags, title)
                        validate_song_arguments(prompt, tags, title)
                        await update_audio_order(order_id, lyrics=prompt, submit_started=1)
                        logger.info('Запускаю audio_service.generate_song для пользователя %s', user_id)
                        job_id = await song_generator(prompt, tags, title)
                        await update_audio_order(order_id, job_id=job_id)
                    audio_url = await song_waiter(job_id)
                    tracks = song_tracks(audio_url)
                    await update_audio_order(order_id, tracks_json=json.dumps(tracks, ensure_ascii=False))
                preview_url = await make_protected_preview(tracks[0]['audioUrl'])
                if preview_url in {track['audioUrl'] for track in tracks}:
                    raise ValueError('Превью не должно быть полным треком.')
                await update_audio_order(order_id, preview_url=preview_url, error=None)
                order = await get_audio_order(order_id)
                await PaidAudioWorker(event.bot, payments=payments, admin_user_id=admin_user_id).deliver_preview(order)
                await update_audio_order(order_id, preview_delivered=1)
        except Exception as exc:
            logger.exception('ОШИБКА ГЕНЕРАЦИИ ПЕСНИ: %s', exc)
            data = await context.get_data()
            scenario_state = GIFT_SCENARIO_STATES.get(audio_scenario_key(data.get('gift_scenario'), 'gift'))
            if scenario_state is not None:
                await context.set_state(scenario_state)
            await _reply(event, f'❌ Ошибка: {exc}')
        finally:
            if claimed:
                try:
                    await update_audio_order(order_id, running=0)
                except Exception as exc:
                    logger.exception('ОШИБКА ГЕНЕРАЦИИ ПЕСНИ: %s', exc)
                    await _reply(event, f'❌ Ошибка сохранения заказа: {exc}')

    async def prepare_audio_checkout(context, user_id, audio_format, data):
        order_id = data.get('audio_checkout_id') or f'audio-{user_id}-{uuid4().hex}'
        await context.update_data(audio_checkout_id=order_id)
        existing_order = await get_audio_order(order_id)
        if existing_order and existing_order['status'] == 'paid':
            return order_id, None
        if audio_format == 'gift' and not song_review.approved(data,data.get('gift_details')):
            if not existing_order or not existing_order['preview_url']:
                raise ValueError('Сначала необходимо создать превью.')
            existing_order = await song_checkout_order(order_id)
            if existing_order['order_id'] != order_id:
                order_id = existing_order['order_id']
                await context.update_data(audio_checkout_id=order_id, audio_checkout_link=None)
                data = await context.get_data()
            if existing_order['status'] == 'paid' or existing_order['free_access']:
                return order_id, None
        link = data.get('audio_checkout_link') or (existing_order['payment_link'] if existing_order else None)
        if not link:
            scenario = data['song_scenario' if audio_format == 'fun' else 'gift_scenario']
            details = data['song_details' if audio_format == 'fun' else 'gift_details']
            scenarios = AUDIO_FUN_SCENARIOS if audio_format == 'fun' else AUDIO_GIFT_SCENARIOS
            scenario_key = audio_scenario_key(scenario, audio_format)
            prompt, tags, title = build_song_request(details, scenarios[scenario_key][0], audio_format, data.get('song_style'))
            prompt,tags,title=song_review.arguments(data,details,(prompt,tags,title))
            style_key=data['song_review_tags'] if song_review.approved(data,details) else data.get('song_style')
            if song_review.approved(data,details):
                await create_audio_order(order_id,user_id,audio_format,scenario,details,style_key,prompt,tags,title)
                saved=await get_audio_order(order_id)
                if not saved.get('job_id') and not saved.get('submit_started'):
                    await update_audio_order(order_id,lyrics=data['song_review_lyrics'])
            link = await payments.create_audio_payment_link(user_id, audio_format, scenario, details, style_key, prompt, tags, title, order_id=order_id)
            if not isinstance(link, str) or not link.startswith('https://'):
                raise ValueError('Не получена ссылка Prodamus.')
            if (await context.get_data()).get('audio_checkout_id') == order_id:
                await context.update_data(audio_checkout_link=link)
        return order_id, link

    async def audio_payment_keyboard(event, context, audio_format, buttons):
        fallback = navigation_keyboard(buttons)
        user_id = event.get_ids()[1]
        if user_id is None or user_id == admin_user_id or payments is None:
            return fallback
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            return fallback
        try:
            async with lock:
                order_id, link = await prepare_audio_checkout(context, user_id, audio_format, await context.get_data())
                if link is None or (await context.get_data()).get('audio_checkout_id') != order_id:
                    return fallback
                keyboard = InlineKeyboardBuilder()
                pay_payload = 'audio_fun_payment_soon' if audio_format == 'fun' else 'gift_payment_soon'
                for text, payload in buttons:
                    if payload == pay_payload:
                        order=await get_audio_order(order_id)
                        text=re.sub(r'\d+ ₽',f"{order['amount_kopecks']//100} ₽",text)
                    keyboard.row(LinkButton(text=text, url=link) if payload == pay_payload else CallbackButton(text=text, payload=payload))
                return keyboard.as_markup()
        except Exception as exc:
            logger.error('Не удалось подготовить кнопку оплаты аудиопесни (%s).', type(exc).__name__)
            return fallback  # Старый callback позволит повторить получение ссылки.

    async def run_song_generation(event: MessageCallback, context: MemoryContext, audio_format: str) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        user_id = event.get_ids()[1]
        if user_id is None:
            await event.ack(notification="Не удалось определить пользователя.")
            return
        if await context.get_state() in (PosterStates.waiting_for_song_setup,PosterStates.waiting_for_song_review):
            await event.ack(notification='Сначала выберите голос и подтвердите текст песни.');return
        if admin_user_id is None or user_id != admin_user_id:
            if payments is None:
                await event.ack(notification="Оплата пока недоступна.")
                await _reply(event, "💳 Оплата аудиопесен пока недоступна. Мы скоро подключим оплату — следите за обновлениями!",
                             attachments=[navigation_keyboard((("⬅️ Назад", "audio_tariff_fun" if audio_format == "fun" else "gift_choose_scenario"),))])
                return
            if audio_format == 'gift':
                data = await context.get_data()
                order = await get_audio_order(data.get('audio_checkout_id', ''))
                if order and order['status'] == 'paid' and order['user_id'] == user_id:
                    await event.ack(notification='Оплата уже получена.')
                    await _reply(event, 'Оплата уже получена. Повторно платить не нужно.')
                    return
                if (not order or not order['preview_url']) and not song_review.approved(data,data.get('gift_details')):
                    await event.ack(notification='Сначала создаю превью…')
                    await generate_gift_preview(event, context)
                    return
            checkout_lock = generation_locks.setdefault(user_id, asyncio.Lock())
            if checkout_lock.locked():
                await event.ack(notification='Ссылка уже формируется. Пожалуйста, подождите.')
                return
            async with checkout_lock:
                await event.ack(notification='Готовлю ссылку на оплату…')
                data = await context.get_data()
                expected = PosterStates.waiting_for_audio_fun_payment if audio_format == 'fun' else PosterStates.waiting_for_gift_preview
                scenario = data.get('song_scenario' if audio_format == 'fun' else 'gift_scenario')
                details = data.get('song_details' if audio_format == 'fun' else 'gift_details')
                scenarios = AUDIO_FUN_SCENARIOS if audio_format == 'fun' else AUDIO_GIFT_SCENARIOS
                scenario_key = audio_scenario_key(scenario, audio_format)
                if await context.get_state() != expected or scenario_key not in scenarios or not isinstance(details, str) or not details.strip():
                    await _reply(event, 'Выберите сценарий и заполните детали песни заново.')
                    return
                try:
                    order_id, link = await prepare_audio_checkout(context, user_id, audio_format, data)
                    if link is None:
                        await _reply(event, 'Оплата уже получена. Я пришлю песню по этому заказу; повторно платить не нужно.')
                        return
                    if (await context.get_data()).get('audio_checkout_id') != order_id:
                        return
                    order = await get_audio_order(order_id)
                    label = f"Оплатить {order['amount_kopecks'] // 100} ₽ и получить 2 варианта" if audio_format == 'fun' else f"Оплатить {order['amount_kopecks'] // 100} ₽ и получить полный трек"
                    keyboard = InlineKeyboardBuilder().row(LinkButton(text=label, url=link)).row(
                        CallbackButton(text='⬅️ Назад', payload='audio_tariff_fun' if audio_format == 'fun' else 'gift_choose_scenario')).as_markup()
                    await _reply(event, f'💳 Для оплаты перейдите по ссылке ниже. После оплаты я автоматически пришлю песню.\nЗаказ: {order_id}', attachments=[keyboard])
                except Exception as exc:
                    logger.error('Не удалось создать аудиозаказ (%s).', type(exc).__name__)
                    await _reply(event, 'Не удалось сформировать ссылку на оплату. Попробуйте позже; повторно оплачивать ранее оплаченный заказ не нужно.')
            return
        if audio_format == 'gift':
            data = await context.get_data()
            order = await get_audio_order(data.get('audio_checkout_id', ''))
            if order and order['user_id'] == user_id:
                await grant_audio_admin_access(order['order_id'], user_id)
                await event.ack(notification='Оплата пропущена.')
                await _reply(event, '👑 Режим администратора: Оплата пропущена. Пришлю полный трек по этому заказу.')
                return
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await event.ack(notification="Генерация уже идёт. Пожалуйста, подождите.")
            return
        async with lock:
            data = await context.get_data()
            state = await context.get_state()
            if data.get("audio_format") == audio_format and data.get("audio_tracks"):
                await event.ack(notification="Показываю готовые треки…")
                await send_song_result(event, data["audio_tracks"], audio_format,
                                       can_regenerate=not data.get('audio_regeneration_used'), operation=data.get('audio_session_id'))
                return
            expected = PosterStates.waiting_for_audio_fun_payment if audio_format == "fun" else PosterStates.waiting_for_gift_preview
            scenario = data.get("song_scenario" if audio_format == "fun" else "gift_scenario")
            details = data.get("song_details" if audio_format == "fun" else "gift_details")
            scenarios = AUDIO_FUN_SCENARIOS if audio_format == "fun" else AUDIO_GIFT_SCENARIOS
            scenario_key = audio_scenario_key(scenario, audio_format)
            if state != expected or scenario_key not in scenarios or not isinstance(details, str) or not details.strip():
                await event.ack(notification="Выберите сценарий и заполните детали песни заново.")
                return
            if data.get("audio_submit_started") and not data.get("audio_job_id"):
                await event.ack(notification="Статус отправки неизвестен. Не запускаем повторную генерацию.")
                await _reply(event, "Не удалось подтвердить отправку в TTAPI. Обратитесь в поддержку перед новым запуском.",
                             attachments=[navigation_keyboard((("Написать в поддержку", "help_support"),))])
                return
            await event.ack(notification="Генерирую песню…")
            session = data.get("audio_session_id") or uuid4().hex
            await context.update_data(audio_session_id=session, audio_format=audio_format)
            await context.set_state(PosterStates.waiting_for_audio_generation)

            async def session_current():
                return (await context.get_data()).get("audio_session_id") == session

            try:
                if not data.get("audio_job_id"):
                    await _reply(event, "👑 Режим администратора: Оплата пропущена. Запускаю генерацию...")
                    if not await session_current():
                        return
                await _reply(event, "🎵 Генерирую ваши треки... Это займет около 1-2 минут.")
                if not await session_current():
                    return
                job_id = data.get("audio_job_id")
                if not job_id:
                    prompt, tags, title = build_song_request(details, scenarios[scenario_key][0], audio_format, data.get('song_style'))
                    prompt,tags,title=song_review.arguments(data,details,(prompt,tags,title))
                    logger.info('Начинаю подготовку текста песни для пользователя %s.', user_id)
                    prompt = data.get('audio_lyrics') or await lyric_writer(prompt, tags, title)
                    validate_song_arguments(prompt, tags, title)
                    await context.update_data(audio_lyrics=prompt)
                    await context.update_data(audio_submit_started=True)
                    logger.info("Запускаю audio_service.generate_song для пользователя %s", user_id)
                    job_id = await song_generator(prompt, tags, title)
                    if not await session_current():
                        return
                    await context.update_data(audio_job_id=job_id)
                result = await (fun_song_waiter if audio_format == 'fun' else song_waiter)(job_id)
                if not await session_current():
                    return
                tracks = song_tracks(result)
                await context.update_data(audio_tracks=tracks)
                await context.set_state(PosterStates.waiting_for_audio_result)
                await send_song_result(event, tracks, audio_format, can_regenerate=not data.get('audio_regeneration_used'),
                                       operation=session)
                await mark_completed_context(context, (tracks,))
            except InvalidSongArguments as exc:
                logger.exception("ОШИБКА ГЕНЕРАЦИИ ПЕСНИ: %s", exc)
                if await session_current():
                    await context.update_data(audio_submit_started=False)
                    await _reply(event, str(exc))
            except AudioNotConfigured:
                logger.exception("Не настроена генерация песни:")
                if await session_current():
                    await context.update_data(audio_submit_started=False)
                    await _reply(event, "Генерация музыки временно недоступна. Попробуйте позже.")
            except SongFailed:
                logger.exception("TTAPI сообщил об ошибке генерации песни:")
                if await session_current():
                    await _reply(event, "TTAPI сообщил об ошибке генерации песни. Обратитесь в поддержку.")
            except TimeoutError:
                if await session_current():
                    await _reply(event, "Песня ещё не готова. Нажмите ту же кнопку ещё раз: проверю уже созданную задачу без новой генерации.")
            except Exception as exc:
                logger.exception("ОШИБКА ГЕНЕРАЦИИ ПЕСНИ: %s", exc)
                if await session_current():
                    await _reply(event, f"❌ Ошибка: {exc}")
            finally:
                if await session_current() and await context.get_state() == PosterStates.waiting_for_audio_generation:
                    await context.set_state(expected)

    @router.message_callback(F.callback.payload == "gift_payment_soon")
    async def gift_payment_soon(event: MessageCallback, context: MemoryContext) -> None:
        await run_song_generation(event, context, "gift")

    @router.message_callback(F.callback.payload == "audio_fun_payment_soon")
    async def audio_fun_payment_soon(event: MessageCallback, context: MemoryContext) -> None:
        await run_song_generation(event, context, "fun")

    @router.message_callback(F.callback.payload.startswith('audio_paid_download:'))
    async def paid_audio_download(event: MessageCallback) -> None:
        if event.message is None:
            await event.ack(notification='Меню недоступно. Отправьте /start.')
            return
        parts = event.callback.payload.split(':')
        order = await get_audio_order(parts[1]) if len(parts) == 3 else None
        if (not order or order['user_id'] != event.get_ids()[1] or not (order['status'] == 'paid' or order['free_access'])
                or parts[2] not in {'0', '1'} or not (order['tracks_json'] or order['previous_tracks_json'])):
            await event.ack(notification='Трек недоступен.')
            return
        import json
        tracks = json.loads(order['tracks_json'] or order['previous_tracks_json'])
        index = int(parts[2])
        if index >= len(tracks):
            await event.ack(notification='Трек недоступен.')
            return
        await increment_counter('audio_download_mp3', user_id=order['user_id'])
        from commercial_recovery import active
        url = tracks[index]['audioUrl']
        if active():
            await event.ack(notification='Загружаю MP3')
            try:
                attachment = await upload_audio_for_max(event.bot, url)
            except Exception as exc:
                logger.event('delivery_failed', product='song', error=exc)
                await _reply(event, 'Готовый трек сейчас недоступен. Повторно платить не нужно. Обратитесь в поддержку.')
                return
            keyboard = PaidAudioWorker.result_actions(InlineKeyboardBuilder(), order)
            await _reply(event, 'Ваш MP3', attachments=[attachment, keyboard.as_markup()])
            return
        await event.ack(notification='Ссылка на MP3 готова.')
        keyboard = InlineKeyboardBuilder().row(download_button(text='Скачать MP3', url=url))
        PaidAudioWorker.result_actions(keyboard, order)
        await _reply(event, url, attachments=[keyboard.as_markup()])

    @router.message_callback(F.callback.payload == 'dismiss_upsell')
    async def dismiss_song_upsell(event: MessageCallback):
        await event.ack(notification='Хорошо!')
        await _reply(event, 'Хорошо! Если надумаете, мы всегда здесь 😊')

    async def send_gift_checkout_link(event, order, *, introductory_text=None):
        order = await song_checkout_order(order['order_id'])
        if order['status'] == 'paid' or order['free_access']:
            await _reply(event, 'Доступ к полной песне уже открыт. Повторно платить не нужно.')
            return
        if payments is None:
            await _reply(event, 'Оплата временно недоступна. Попробуйте позже.')
            return
        link = order['payment_link'] or await payments.create_audio_payment_link(
            order['user_id'], 'gift', order['scenario'], order['details'], order['style'],
            order['prompt'], order['tags'], order['title'], order_id=order['order_id'])
        label = f"Оплатить {order['amount_kopecks'] // 100} ₽ и получить полный трек"
        if introductory_text:
            introductory_text=re.sub(r'\d+ ₽',f"{order['amount_kopecks']//100} ₽",introductory_text)
        await _reply(event, introductory_text or 'Оплатите доступ к полной песне по ссылке ниже.',
                     attachments=[InlineKeyboardBuilder().row(LinkButton(text=label, url=link)).as_markup()])

    @router.message_callback(F.callback.payload == 'upsell_song_discount')
    async def upsell_song_discount(event: MessageCallback, context: MemoryContext):
        user_id = event.get_ids()[1]
        if event.message is None or user_id is None:
            await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return
        await event.ack(notification='Открываю подарок…')
        text = 'Песня в подарок стоит 290 ₽. Перейдите по ссылке для оплаты:'
        order = await latest_gift_preview(user_id)
        if order:
            try:
                await send_gift_checkout_link(event, order, introductory_text=text)
            except Exception:
                logger.error('Не удалось подготовить оплату подарочной песни для %s.', user_id)
                await _reply(event, 'Не удалось подготовить оплату. Попробуйте эту кнопку позже.')
            return
        # Без сценария и деталей оплачивать нечего: сохраняем обычный путь с превью.
        await context.clear()
        await context.set_state(PosterStates.waiting_for_mode)
        buttons = [(label, payload) for payload, (label, _) in AUDIO_GIFT_SCENARIOS.items()]
        await _reply(event, friday.menu_text('Песня в подарок стоит 290 ₽. ') +
                     'Сначала выберите сценарий и напишите детали песни. После превью я пришлю ссылку на оплату по действующей цене.',
                     attachments=[navigation_keyboard((*buttons, ('⬅️ Назад', 'cat_audio')), columns=2, max_pair_label=18)])

    @router.message_callback(F.callback.payload.startswith('audio_gift_checkout:'))
    async def gift_preview_checkout(event: MessageCallback):
        order = await get_audio_order(event.callback.payload.removeprefix('audio_gift_checkout:'))
        if event.message is None or not order or order['user_id'] != event.get_ids()[1] or not order['preview_url']:
            await event.ack(notification='Превью недоступно.')
            return
        if order['status']=='paid' or order['free_access']:
            await event.ack(notification='Доступ к полной песне уже открыт.')
            return
        if payments is None:
            await event.ack(notification='Оплата временно недоступна.')
            return
        await event.ack(notification='Готовлю ссылку на оплату…')
        try:
            await send_gift_checkout_link(event, order)
        except Exception:
            await _reply(event,'Не удалось подготовить оплату. Попробуйте эту кнопку позже.')

    @router.message_callback(F.callback.payload.startswith('audio_admin_full:'))
    async def admin_audio_full(event: MessageCallback):
        order_id = event.callback.payload.removeprefix('audio_admin_full:')
        order = await get_audio_order(order_id)
        if event.message is None or admin_user_id is None or event.get_ids()[1] != admin_user_id or not order or order['user_id'] != admin_user_id:
            await event.ack(notification='Доступ запрещён.')
            return
        await grant_audio_admin_access(order_id, admin_user_id)
        await event.ack(notification='Оплата пропущена.')
        await _reply(event, '👑 Режим администратора: Оплата пропущена. Пришлю полный трек по этому заказу.')

    @router.message_callback(F.callback.payload.startswith('audio_paid_lyrics:') | F.callback.payload.startswith('audio_paid_instrumental:'))
    async def paid_audio_extras(event: MessageCallback):
        order_id = event.callback.payload.split(':',1)[1]
        order = await get_audio_order(order_id)
        if event.message is None or not order or order['user_id'] != event.get_ids()[1] or not (order['status']=='paid' or order['free_access']):
            await event.ack(notification='Файл недоступен.')
            return
        await event.ack(notification='Открываю…')
        keyboard = PaidAudioWorker.result_actions(InlineKeyboardBuilder(), order).as_markup()
        if event.callback.payload.startswith('audio_paid_lyrics:'):
            lyrics = order['lyrics'] or order['prompt']
            for offset in range(0, len(lyrics), 3500):
                await _reply(event, lyrics[offset:offset+3500], attachments=[keyboard] if offset+3500 >= len(lyrics) else [])
        else:
            await _reply(event, 'Минусовка пока недоступна. Напишите в поддержку — поможем с вашим заказом.', attachments=[keyboard])

    @router.message_callback(F.callback.payload.in_({"audio_gift_preview", "audio_download_fun_1", "audio_download_fun_2", "audio_download_gift_1", "audio_download_gift_2",
                                                     "audio_download_gift_mp3", "audio_download_gift_instrumental"}))
    async def audio_file_placeholder(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        counter = {
            "audio_download_fun_1": "audio_download_mp3",
            "audio_download_fun_2": "audio_download_mp3",
            "audio_download_gift_mp3": "audio_download_mp3",
            "audio_download_gift_1": "audio_download_mp3",
            "audio_download_gift_2": "audio_download_mp3",
            "audio_download_gift_instrumental": "audio_download_inst",
        }.get(event.callback.payload)
        user_id = event.get_ids()[1]
        if counter is not None and user_id is not None:
            # Пока файлы не подключены, учитываем нажатие кнопки скачивания.
            await increment_counter(counter, user_id=user_id)
        data = await context.get_data()
        if event.callback.payload == 'audio_gift_preview':
            order = await get_audio_order(data.get('audio_checkout_id',''))
            if order and order['user_id'] == user_id and order['preview_url']:
                await event.ack(notification='Превью готово.')
                await _reply(event, order['preview_url'], attachments=[InlineKeyboardBuilder().row(download_button(text='▶️ Послушать превью', url=order['preview_url'])).as_markup()])
                return
        tracks = data.get("audio_tracks", [])
        index = {"audio_download_fun_1": ("fun", 0), "audio_download_fun_2": ("fun", 1),
                 "audio_download_gift_mp3": ("gift", 0), "audio_download_gift_1": ("gift", 0),
                 "audio_download_gift_2": ("gift", 1)}.get(event.callback.payload)
        if index and data.get("audio_format") == index[0] and len(tracks) > index[1]:
            url = tracks[index[1]]["audioUrl"]
            await event.ack(notification="Ссылка на MP3 готова.")
            keyboard = InlineKeyboardBuilder().row(download_button(text='Скачать MP3', url=url))
            if not data.get('audio_regeneration_used'):
                keyboard.row(CallbackButton(text='🔄 Не то, ещё раз (бесплатно)', payload='audio_regenerate'))
            keyboard.row(LinkButton(text='🆘 Написать в поддержку', url=SUPPORT_URL))
            await _reply(event, url, attachments=[completed_keyboard(keyboard)])
            return
        await event.ack(notification="Аудио скоро появится")
        await _reply(event, "Аудио скоро появится")

    def audio_fun_result_keyboard(*, can_regenerate: bool):
        buttons = [("Скачать вариант 1", "audio_download_fun_1"), ("Скачать вариант 2", "audio_download_fun_2")]
        if can_regenerate:
            buttons.append(("Не то, ещё раз (бесплатно)", "audio_regenerate"))
        return navigation_keyboard((*buttons,("🏠 Главный экран","back_to_main")))

    @router.message_created(Command("test_audio_fun_success"))
    async def test_audio_fun_success(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        await context.clear()
        await context.update_data(audio_test_format="fun", audio_regeneration_used=False)
        await context.set_state(PosterStates.waiting_for_audio_test_result)
        await _reply(event, AUDIO_FUN_SUCCESS_TEXT + "\n\n🧪 Тестовый экран: файлы ещё не созданы.",
                     attachments=[audio_fun_result_keyboard(can_regenerate=True)])

    @router.message_created(Command("test_audio_gift_success"))
    async def test_audio_gift_success(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        await context.clear()
        await context.update_data(audio_test_format="gift")
        await context.set_state(PosterStates.waiting_for_audio_test_result)
        await _reply(event, AUDIO_GIFT_SUCCESS_TEXT + "\n\n🧪 Тестовый экран: файлы ещё не созданы.",
                     attachments=[navigation_keyboard((("Скачать MP3", "audio_download_gift_mp3"),
                                                       ("Скачать минусовку", "audio_download_gift_instrumental"),
                                                       ("Написать в поддержку", "help_support"),("🏠 Главный экран","back_to_main")))])

    @router.message_callback((F.callback.payload == "audio_regenerate") | F.callback.payload.startswith('audio_regenerate:'))
    async def audio_regenerate(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        user_id = event.get_ids()[1]
        if user_id is not None:
            await increment_counter("audio_regenerate_click", user_id=user_id)
        data = await context.get_data()
        if event.callback.payload.startswith('audio_regenerate:'):
            order_id = event.callback.payload.removeprefix('audio_regenerate:')
            if user_id is None or not await request_audio_regeneration(order_id, user_id):
                await event.ack(notification='Перегенерация уже использована или заказ пока не готов.')
                return
            await event.ack(notification='Запускаю бесплатную перегенерацию.')
            await _reply(event, '🔄 Создаю новые варианты по вашим сохранённым данным. Повторно оплачивать не нужно.')
            return
        if (await context.get_state() == PosterStates.waiting_for_audio_result and data.get('audio_format') in {'fun','gift'}
                and admin_user_id is not None and user_id == admin_user_id):
            if data.get('audio_regeneration_used'):
                await event.ack(notification='Бесплатная перегенерация уже использована.')
                return
            kind = data['audio_format']
            await context.update_data(audio_regeneration_used=True, audio_job_id=None, audio_tracks=[], audio_submit_started=False, audio_session_id=uuid4().hex)
            await context.set_state(PosterStates.waiting_for_audio_fun_payment if kind=='fun' else PosterStates.waiting_for_gift_preview)
            await run_song_generation(event, context, kind)
            return
        if await context.get_state() != PosterStates.waiting_for_audio_test_result or data.get("audio_test_format") != "fun":
            await event.ack(notification="Треки ещё не созданы. Выберите формат в меню аудиопесен.")
            return
        if data.get("audio_regeneration_used"):
            await event.ack(notification="Бесплатная перегенерация уже использована.")
            return
        await context.update_data(audio_regeneration_used=True)
        await event.ack(notification="Бесплатная перегенерация: тестовый режим.")
        await _reply(event, "🎧 Ещё 2 варианта песни — тестовый экран. Аудио скоро появится.\n\n"
                     "Бесплатная перегенерация использована.",
                     attachments=[audio_fun_result_keyboard(can_regenerate=False)])

    async def show_photo_tariffs(event: MessageCallback, context: MemoryContext, style: str) -> None:
        promo_flow=(await context.get_data()).get('photo_promo_flow')
        await context.clear()
        if promo_flow:
            await context.update_data(photo_promo_flow=True)
        await context.set_state(PosterStates.waiting_for_mode)
        await context.update_data(photo_style=style)
        if style == "photo_style_ny":
            await send_menu_examples(event, PHOTO_NY_TARIFF_EXAMPLE_FILES)
        if promo_flow and event.get_ids()[1]!=admin_user_id:
            buttons=[]
            for tariff,(base,name) in PHOTO_TARIFFS.items():
                amount,_=await quote_repeat_price(event.get_ids()[1],'photo',base,name)
                buttons.append((f'{name} — {amount//100} ₽',f'photo_tariff_{tariff}'))
            await _reply(event,'Выберите фотопакет:',attachments=[navigation_keyboard((*buttons,('⬅️ Назад','promo_photo')))])
        else:
            await _reply(event,friday.menu_text(PHOTO_TARIFF_TEXT.format(style_name=PHOTO_STYLES[style])),
                         attachments=[navigation_keyboard(PHOTO_TARIFF_BUTTONS, sale_prices=True)])

    @router.message_callback(F.callback.payload.in_(set(PHOTO_STYLES)))
    async def photo_style_menu(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Показываю тарифы…")
        user_id = event.get_ids()[1]
        if user_id is not None:
            await increment_counter(PHOTO_CLICK_EVENTS[event.callback.payload], user_id=user_id)
        await show_photo_tariffs(event, context, event.callback.payload)

    async def show_photo_template_options(event: MessageCallback, *, with_intro: bool = True, tariff: int = 590) -> None:
        if with_intro:
            await _reply(event, f"Выберите сюжет новогодней фотосессии ({PHOTO_PACKAGE_SIZES[tariff]} фото):")
        if tariff==590:
            await send_menu_examples(event, PHOTO_FAMILY_EXAMPLE_FILES)
        elif tariff==990:
            await send_menu_examples(event, PHOTO_NY_STANDARD_EXAMPLE_FILES)
        table=PHOTO_NY_STANDARD_TEMPLATES if tariff==990 else PHOTO_NY_TRIAL_TEMPLATES
        buttons = tuple((label, payload) for payload, (label, _) in table.items())
        await _reply(
            event, "👇 Выберите подходящий сюжет:",
            attachments=[navigation_keyboard((*buttons, ("⬅️ Назад", "photo_tariff_back")))],
        )

    async def show_removed_birthday(event):
        await _reply(event, 'Эта фотосессия удалена из каталога. Выберите другой сюжет. '
                     'Ранее оплаченный заказ можно продолжить из сообщения об оплате.',
                     attachments=[navigation_keyboard((('📸 Фотосессии', 'cat_photo'),))])

    @router.message_callback(F.callback.payload == STUDIO_BIRTHDAY_CALLBACK)
    async def studio_birthday_choose(event: MessageCallback, context: MemoryContext):
        if event.message is None:
            await event.ack(notification='Отправьте /start, чтобы открыть меню.')
            return
        await event.ack(notification='Проверяю фотосессию…')
        data = await context.get_data()
        order = await get_photo_order(data.get('photo_order_id') or '')
        if (is_studio_birthday_selection(data) and is_studio_birthday_order(order)
                and order['user_id'] == event.get_ids()[1] and order['status'] == 'paid'):
            await run_family_photosession(event, context)
            return
        await show_removed_birthday(event)

    @router.message_created(PosterStates.waiting_for_birthday_number)
    async def collect_birthday_number(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event):
            return
        text = (event.message.body.text or '').strip() if event.message.body else ''
        if text in ('/cancel', '/start'):
            await send_welcome_message(event, context)
            return
        data = await context.get_data()
        if not is_studio_birthday_selection(data):
            await context.clear()
            await context.set_state(PosterStates.waiting_for_mode)
            await _reply(event, 'Выберите фотосессию заново.', attachments=[main_keyboard()])
            return
        order = await get_photo_order(data.get('photo_order_id') or '')
        if (not is_studio_birthday_order(order) or order['user_id'] != event.get_ids()[1]
                or order['status'] != 'paid'):
            await context.set_state(PosterStates.waiting_for_mode)
            await show_removed_birthday(event)
            return
        if not valid_birthday_number(text):
            await _reply(event, BIRTHDAY_NUMBER_QUESTION)
            return
        if order and await get_photo_results(order['order_id']):
            if order.get('birthday_number') != text:
                await _reply(event, 'В этом пакете уже начата генерация с другим числом на свечах. '
                             'Продолжите исходный заказ или обратитесь в поддержку.')
                return
        await context.update_data(birthday_number=text)
        if order:
            await update_photo_order(order['order_id'], birthday_number=text)
        if order and order['status'] == 'paid':
            await context.set_state(PosterStates.waiting_for_photosession_photo)
            await run_family_photosession(event, context)
            return
        await context.set_state(PosterStates.waiting_for_mode)
        await send_photo_trial_checkout(event, context, 590)

    @router.message_callback(F.callback.payload.in_({"photo_tariff_590", "photo_tariff_990", "photo_tariff_1490"}))
    async def photo_tariff_soon(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        data = await context.get_data()
        tariff=int(event.callback.payload.removeprefix('photo_tariff_'))
        ny_trial = data.get("photo_style") == "photo_style_ny" and tariff in NY_PHOTOSESSION_PROMPTS_BY_TARIFF
        await event.ack(notification="Показываю сюжеты…" if ny_trial else "Скоро будет доступно…")
        user_id = event.get_ids()[1]
        if user_id is not None:
            await increment_counter(PHOTO_CLICK_EVENTS[event.callback.payload], user_id=user_id)
        if ny_trial:
            await context.clear()
            await context.set_state(PosterStates.waiting_for_mode)
            await context.update_data(
                photo_style="photo_style_ny", photo_tariff=f"photo_tariff_{tariff}",
                tariff='trial_590' if tariff==590 else 'standard_990',
                photo_product_name=PHOTO_TARIFFS[tariff][1], photo_amount_kopecks=PHOTO_TARIFFS[tariff][0],
            )
            if data.get('photo_promo_flow'):
                await context.update_data(photo_promo_flow=True)
            await show_photo_template_options(event,tariff=tariff)
            return
        await _reply(
            event, PHOTO_TARIFF_SOON_TEXT,
            attachments=[navigation_keyboard((("⬅️ Назад", "cat_photo"),))],
        )


    @router.message_callback(F.callback.payload == 'photo_retry_current')
    async def retry_current_photosession(event: MessageCallback, context: MemoryContext):
        await event.ack(notification='Продолжаю фотосессию…')
        data = await context.get_data()
        if (event.message is None or event.get_ids()[1] != admin_user_id
                or not data.get('photosession_admin_bypass') or not selected_photo_prompts(data)):
            await _reply(event, 'Откройте сообщение об оплате и нажмите «Продолжить фотосессию».')
            return
        await run_family_photosession(event, context)

    @router.message_callback(F.callback.payload.startswith('photo_resume:'))
    async def resume_paid_photo(event: MessageCallback,context: MemoryContext):
        await event.ack(notification='Проверяю фотопакет…')
        user_id=event.get_ids()[1]
        order=await get_photo_order(event.callback.payload.removeprefix('photo_resume:'))
        if event.message is None or not order or order['user_id']!=user_id or order['status']!='paid':
            await _reply(event,'Оплаченный фотопакет недоступен.')
            return
        lock=generation_locks.setdefault(user_id,asyncio.Lock())
        if lock.locked():
            await _reply(event,'Фотосессия уже создаётся. Пожалуйста, подождите.')
            return
        if is_studio_birthday_order(order):
            await context.clear()
            await context.update_data(photo_order_id=order['order_id'], photo_style='photo_style_studio',
                                      photo_tariff='photo_tariff_590', tariff='trial_590',
                                      template=STUDIO_BIRTHDAY_TEMPLATE, birthday_number=order.get('birthday_number'),
                                      photo_preview_template=STUDIO_BIRTHDAY_TEMPLATE, photosession=True)
            await run_family_photosession(event, context)
            return
        if (order['tariff'] not in NY_PHOTOSESSION_PROMPTS_BY_TARIFF or order['style'] not in (None,'photo_style_ny')
                or (order['tariff']==990 and order['template'] not in (None,*NY_PHOTOSESSION_PROMPTS_BY_TARIFF[990]))):
            await _reply(event,'Ваш оплаченный фотопакет сохранён в очереди. Мы сообщим о готовности.')
            return
        await context.clear()
        tariff=order['tariff']
        await context.update_data(photo_order_id=order['order_id'],photo_style='photo_style_ny',
                                  photo_tariff=f'photo_tariff_{tariff}',tariff='trial_590' if tariff==590 else 'standard_990',
                                  template=order['template'],photosession=True)
        if order['reference_url']:
            await context.update_data(photo={'url':order['reference_url']})
        if order['template'] not in NY_PHOTOSESSION_PROMPTS_BY_TARIFF[tariff]:
            await context.set_state(PosterStates.waiting_for_mode)
            await show_photo_template_options(event,tariff=tariff)
            return
        await context.set_state(PosterStates.waiting_for_photosession_photo)
        await run_family_photosession(event,context)

    @router.message_created(Command('deliver_photo'))
    async def deliver_paid_photo(event: MessageCreated):
        if admin_user_id is None or event.get_ids()[1]!=admin_user_id or is_bot_message(event):
            return
        text=event.message.body.text if event.message and event.message.body else ''
        parts=(text or '').split()
        if len(parts)!=4 or not parts[2].isdigit():
            await _reply(event,'Формат: /deliver_photo order_id номер_кадра https://ссылка-на-фото')
            return
        order=await get_photo_order(parts[1])
        if not order or order['status']!='paid':
            await _reply(event,'Оплаченный фотопакет не найден.')
            return
        lock=generation_locks.setdefault(order['user_id'],asyncio.Lock())
        if lock.locked():
            await _reply(event,'Эта фотосессия уже обрабатывается. Подождите.')
            return
        async with lock:
            try:
                await deliver_photo_result(event.bot,order['order_id'],int(parts[2]),parts[3],
                                           admin_user_id=admin_user_id,uploader=upload_image_for_max)
                remaining=await get_photo_package_balance(order['order_id'])
                await _reply(event,f'Кадр отправлен. Осталось фото в пакете: {remaining}.')
            except Exception:
                logger.exception('Не удалось выдать кадр фотопакета %s:',order['order_id'])
                await _reply(event,'Не удалось отправить кадр. Данные сохранены, повторите команду.')

    @router.message_callback(F.callback.payload == "photo_choose_template")
    async def photo_choose_template(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Выберите сюжет…")
        data = await context.get_data()
        tariff=selected_photo_tariff(data)
        if data.get('photo_style') == 'photo_style_studio' and tariff == 590:
            await show_removed_birthday(event)
            return
        if data.get("photo_style") != "photo_style_ny" or tariff not in NY_PHOTOSESSION_PROMPTS_BY_TARIFF:
            await _reply(event, "Выберите стиль и тариф фотосессии заново.", attachments=[navigation_keyboard((("Фотосессия", "cat_photo"),))])
            return
        await show_photo_template_options(event,tariff=tariff)

    @router.message_callback(F.callback.payload == "photo_tariff_back")
    async def photo_tariff_back(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Показываю тарифы…")
        style = (await context.get_data()).get("photo_style")
        if style in PHOTO_STYLES:
            await show_photo_tariffs(event, context, style)
        else:
            await context.clear()
            await context.set_state(PosterStates.waiting_for_mode)
            _, text, buttons = CATEGORY_MENUS["cat_photo"]
            await _reply(event, text=text, attachments=[navigation_keyboard(buttons)])

    @router.message_callback(F.callback.payload.in_(set(PHOTO_NY_ALL_TEMPLATES)))
    async def photo_template_checkout(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        if await context.get_state() == PosterStates.generating:
            await event.ack(notification="Фотографии уже создаются. Пожалуйста, подождите.")
            return
        await event.ack(notification="Выбираю сюжет…")
        data = await context.get_data()
        if data.get("photo_style") not in (None, "photo_style_ny"):
            await _reply(event, PHOTO_TARIFF_SOON_TEXT, attachments=[navigation_keyboard((("⬅️ Назад", "cat_photo"),))])
            return
        tariff=990 if event.callback.payload in PHOTO_NY_STANDARD_TEMPLATES else 590
        prompts_by_template=NY_PHOTOSESSION_PROMPTS_BY_TARIFF[tariff]
        if data.get("photo_style") != "photo_style_ny" or data.get("photo_tariff") != f"photo_tariff_{tariff}":
            await _reply(
                event, "Выберите стиль и тариф фотосессии заново.",
                attachments=[navigation_keyboard((("📸 Фотосессия", "cat_photo"),))],
            )
            return
        template = PHOTO_NY_ALL_TEMPLATES[event.callback.payload][1]
        if template in prompts_by_template:
            user_id = event.get_ids()[1]
            if user_id is not None:
                await increment_counter("select_photo_" + template, user_id=user_id)
        paid = await get_photo_order(data.get('photo_order_id', ''))
        if paid and paid['user_id'] == event.get_ids()[1] and paid['status'] == 'paid':
            results = await get_photo_results(paid['order_id'])
            if results and paid['template'] != template:
                await context.update_data(template=paid['template'])
                await _reply(event, 'В этом пакете уже создан кадр другого сюжета. Продолжите исходную фотосессию.',
                    attachments=[navigation_keyboard((('Продолжить', 'photo_resume:' + paid['order_id']),))])
                return
        await context.update_data(
            template=template, photo_product_name=PHOTO_TARIFFS[tariff][1], photo_amount_kopecks=PHOTO_TARIFFS[tariff][0],
        )
        preview_sent=await send_menu_examples(event, (PHOTO_TEMPLATE_EXAMPLE_FILES[template],))
        await context.update_data(photo_preview_template=template if preview_sent else None)
        if (not preview_sent and event.get_ids()[1]!=admin_user_id
                and not (paid and paid['user_id']==event.get_ids()[1] and paid['status']=='paid' and paid['tariff']==tariff)):
            await _reply(event,'Пример этой фотосессии временно недоступен. Счёт не выставлен. '
                         'Попробуйте выбрать сюжет позже.',
                         attachments=[navigation_keyboard((('Выбрать сюжет','photo_choose_template'),))])
            return
        if template in prompts_by_template and admin_user_id is not None and event.get_ids()[1] == admin_user_id:
            if (data.get("template") == template and data.get("photosession_admin_bypass")
                    and data.get("photosession_session_id")):
                await run_family_photosession(event, context)
                return
            # Новый запуск администратора всегда запрашивает свежее общее фото.
            await context.clear()
            await context.update_data(
                photo_style="photo_style_ny", photo_tariff=f"photo_tariff_{tariff}", tariff="trial_590" if tariff==590 else 'standard_990',
                template=template, photosession=True, photosession_admin_bypass=True,
                photo_product_name=PHOTO_TARIFFS[tariff][1], photo_amount_kopecks=PHOTO_TARIFFS[tariff][0],
            )
            await context.set_state(PosterStates.waiting_for_photosession_photo)
            await _reply(
                event, "👑 Режим администратора: Оплата пропущена. Пожалуйста, загрузите общее фото семьи (3 человека) для генерации."
                if template == "fam3" else
                "👑 Режим администратора: Оплата пропущена. Пожалуйста, загрузите общее фото семьи с малышом или малышами для генерации."
                if template == "toddlers" else
                "👑 Режим администратора: Оплата пропущена. Загрузите одно общее фото мамы и дочки (2 человека). "
                "В пакете: два совместных кадра и один кадр мамы в полный рост."
                if template == "mom_daughter" else
                "👑 Режим администратора: Оплата пропущена. Загрузите одно общее фото мамы и дочки (2 человека). "
                "Создадим пять кадров: праздничные фото и студийные портреты с леденцом-петушком, без головных уборов."
                if template=='mom_daughter_5' else
                "👑 Режим администратора: Оплата пропущена. Загрузите одно фото женщины, "
                "где хорошо видны лицо и по возможности фигура. Создадим 5 кадров «Женщина в красном»."
                if template=='woman_red' else
                "👑 Режим администратора: Оплата пропущена. Загрузите одно общее фото мамы и сына (2 человека). "
                "Кролик на исходном фото не нужен. Создадим маму с кроликом, сына с кроликом и совместный кадр у ёлки."
                if template == "rabbit" else
                "👑 Режим администратора: Оплата пропущена. Пожалуйста, загрузите общее фото семьи (3 и более человек) для генерации."
            )
            return
        if paid and paid['user_id']==event.get_ids()[1] and paid['status']=='paid' and paid['tariff']==tariff and template in prompts_by_template:
            await update_photo_order(paid['order_id'],style='photo_style_ny',template=template)
            await context.update_data(photosession=True)
            await context.set_state(PosterStates.waiting_for_photosession_photo)
            await run_family_photosession(event,context)
            return
        # Подтверждение платежа учитывается как фотозаказ, без начисления кредитов.
        await send_photo_trial_checkout(event, context,tariff)

    @router.message_callback(F.callback.payload.in_({"show_examples", "show_help"}))
    async def utility_menu(event: MessageCallback) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Открываю…")
        back = ("⬅️ Назад", "back_to_main")
        if event.callback.payload == "show_examples":
            sent = await send_menu_examples(event, START_EXAMPLE_FILES)
            await _reply(
                event,
                "🖼 Карты желаний и открытки с твоим лицом. Вернуться к выбору можно кнопкой ниже."
                if sent else "Примеры временно недоступны. Попробуйте позже.",
                attachments=[navigation_keyboard((back,))],
            )
        else:
            await _reply(
                event, HELP_TEXT + "\n\n" + HELP_ANSWERS["help_support"],
                parse_mode=ParseMode.HTML, attachments=[navigation_keyboard((back,))],
            )

    @router.message_created(Command("buy"))
    async def buy(event: MessageCreated) -> None:
        if is_bot_message(event):
            return
        from service_recovery import enabled as selective_recovery
        await _reply(event,
            friday.menu_text(PACKAGES_TEXT)+(('\n\n🔥 Акция 11.11 — до 23:59 11 ноября по Москве. Генерации и подарки не сгорают.')
                           if not selective_recovery() and await promo1111.eligible(event.get_ids()[1]) else ''),
            attachments=[await purchase_keyboard(event.get_ids()[1])],
        )

    @router.message_callback(F.callback.payload == 'promo1111_menu')
    async def promo1111_menu(event: MessageCallback):
        await event.ack(notification='Акция 11.11')
        user_id=event.get_ids()[1]
        await _reply(event,promo1111.TEXT if await promo1111.eligible(user_id) else promo1111.EXPIRED,
                     attachments=[await purchase_keyboard(user_id)])

    @router.message_callback(F.callback.payload.in_({'buy_promo_111','buy_promo_333','buy_promo_799'}))
    async def buy_promo1111(event: MessageCallback, context: MemoryContext | None = None):
        await event.ack(notification='Создаю ссылку…')
        user_id=event.get_ids()[1]
        if event.message is None or user_id is None: return
        if payments is None:
            await _reply(event,'Оплата временно недоступна. Попробуйте позже.'); return
        lock=generation_locks.setdefault(user_id,asyncio.Lock())
        if lock.locked():
            await _reply(event,'Ссылка уже формируется. Пожалуйста, подождите.'); return
        async with lock:
            try:
                code=event.callback.payload.removeprefix('buy_promo_')
                link=await payments.create_promo1111_payment_link(user_id,code)
                keyboard = InlineKeyboardBuilder().row(LinkButton(text=f'Оплатить {code} ₽', url=link))
                continuation = await checkout_continuation(context)
                if continuation:
                    keyboard.row(CallbackButton(text=continuation[0], payload=continuation[1]))
                await _reply(event,f'🔥 Акция 11.11: {promo1111.PACKAGES[code][2]} — {code} ₽. '
                             'Оплата доступна до 23:59 11 ноября по Москве. Купленное можно использовать позже.',
                    attachments=[keyboard.as_markup()])
            except ValueError as exc:
                await _reply(event,str(exc))
            except Exception:
                logger.exception('Не удалось создать счёт акции 11.11:')
                await _reply(event,'Не удалось получить ссылку оплаты. Попробуйте ещё раз позже.')

    @router.message_callback(F.callback.payload.in_({"buy_1", "buy_3", "buy_3_promo", "buy_promo_149", "buy_5", "buy_15"}))
    async def buy_callback(event: MessageCallback, context: MemoryContext | None = None) -> None:
        if event.message is None:
            await event.ack(notification="Сообщение удалено. Отправьте /buy.")
            return
        await event.ack(notification="Создаю ссылку…")
        if payments is None:
            logger.error("Не настроен Prodamus для создания платёжной ссылки.")
            await _reply(event, "Не удалось создать ссылку на оплату. Обратитесь в поддержку.")
            return
        user_id = event.get_ids()[1]
        if user_id is None:
            await _reply(event, "Не удалось определить пользователя. Отправьте /start.")
            return
        promo_requested = event.callback.payload in {"buy_3_promo", "buy_promo_149"}
        credits = 3 if promo_requested else int(event.callback.payload.removeprefix("buy_"))
        promo = promo_requested and await is_promo_active(user_id)
        amount, title = PACKAGES[credits]
        try:
            if promo:
                try:
                    link = await payments.create_payment_link(user_id, credits, promo=True)
                    amount = 14900
                except PromoUnavailableError:
                    promo = False
                    link = await payments.create_payment_link(user_id, credits)
            else:
                link = await payments.create_payment_link(user_id, credits)
        except Exception as exc:
            logger.error("Не удалось создать ссылку Prodamus (%s).", type(exc).__name__)
            await _reply(event, "Не удалось создать ссылку на оплату. Попробуйте /buy позже.")
            return
        if not promo:
            amount=friday.price(amount)
        keyboard = InlineKeyboardBuilder().row(LinkButton(text=f"Оплатить {amount // 100} ₽", url=link))
        continuation = await checkout_continuation(context)
        if continuation:
            keyboard.row(CallbackButton(text=continuation[0], payload=continuation[1]))
        notice = "Скидка больше недоступна. Предлагаю обычный тариф.\n" if promo_requested and not promo else ""
        await _reply(event,
            notice + f"Для оплаты пакета «{title} — {amount // 100} ₽» перейдите по ссылке:\n{link}",
            attachments=[keyboard.as_markup()],
        )

    @router.message_created(Command("cancel"))
    async def cancel(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        data = await context.get_data()
        if data.get('postcard_builder') and data.get('token'):
            from database import cancel_postcard_draft
            await cancel_postcard_draft(data['token'], event.get_ids()[1])
        await context.clear()
        await context.set_state(PosterStates.waiting_for_mode)
        await _reply(event, "Сбор данных отменён.", attachments=[main_keyboard()])

    async def postcard_builder_examples(event, occasion):
        screen = {'birthday':'sub_bday','newyear':'sub_ny','halloween':'sub_halloween',
                  'morning':'sub_goodmorning'}.get(occasion)
        if screen:
            await send_menu_examples(event, CATEGORY_MENUS[screen][0])

    async def postcard_builder_music(event, context, request):
        # Bridge only: reuse the existing paid 149-ruble music scenario and queue unchanged.
        from commercial_recovery import allowed
        if not allowed('musical_card'):
            await _reply(event, 'Музыкальные открытки временно недоступны. Ваша открытка сохранена.')
            return
        user = event.get_ids()[1]
        old_result = request.get('original_result_url', request['result_url'])
        existing = await get_open_upsell_for_postcard(request['request_id'], user, old_result)
        if existing:
            await show_saved_music_upsell(event, existing)
            return
        draft = json.loads(request['data'])
        mode = draft.get('template')
        if mode not in POSTCARD_PROMPTS:
            mode = {'newyear':'mode_ny','birthday':'mode_bday_young','mother':'mode_mother',
                    'morning':'mode_goodmorning','teacher':'mode_teacher','coach':'mode_coach',
                    'halloween':'mode_halloween','march':'mode_8march'}.get(draft['event'],'mode_modern_card')
        await context.clear()
        await context.update_data(mode=mode, photo={'url': draft.get('photo') or request['result_url']},
            card_text=draft.get('text', ''), last_image_url=request['result_url'], video_source_image=request['result_url'],
            video_flow=True, video_product='upsell', video_amount_kopecks=14900,
            music_builder_request=request['request_id'])
        await increment_counter('click_music_upsell_149', user_id=event.get_ids()[1])
        await show_video_songs(event, context)

    from postcard_builder import register_builder
    register_builder(router, reply=_reply, purchase=purchase_keyboard, upload_image=upload_image_for_max,
                     generation_locks=generation_locks, admin_user_id=admin_user_id, show_examples=postcard_builder_examples, offer_music=postcard_builder_music,
                     **({'generator': builder_generator} if builder_generator is not None else {}))

    register_newyear_cards(
        router, reply=_reply, navigation=navigation_keyboard, purchase=purchase_keyboard,
        generation_locks=generation_locks, admin_user_id=admin_user_id,
        generator=newyear_card_generator, upload_image=upload_image_for_max,
        on_generation=lambda user_id: send_offline_conversion(user_id, goal_id="bot_generation"),
    )

    # Команды /start, /buy и /cancel должны обрабатываться раньше ожидания фото.
    router.message_created(PosterStates.waiting_for_card_role_info)(collect_card_role_info)
    router.message_created(PosterStates.waiting_for_avatar_photo)(collect_cartoon_photo)
    router.message_created(PosterStates.waiting_for_video_teacher_details)(collect_video_teacher_details)
    router.message_created(PosterStates.waiting_for_video_song_phrase)(collect_video_song_phrase)
    router.message_created(PosterStates.waiting_for_cartoon_song_phrase)(collect_video_song_phrase)

    @router.message_callback(F.callback.payload.in_({"create_poster", "mode_bday", "mode_8march", *(payload for _, payload in MODE_BUTTONS)}))
    async def begin_poster(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        if await context.get_state() == PosterStates.generating:
            await event.ack(notification="Плакат уже создаётся. Пожалуйста, подождите.")
            return
        await event.ack(notification="Загружаю…")
        mode = "mode_vision" if event.callback.payload == "create_poster" else event.callback.payload
        if mode in MOTHER_MODES:await increment_counter('click_'+mother_suffix(mode)+'_card',user_id=event.get_ids()[1])
        if mode == "mode_bday":
            mode = "mode_bday_young"
        await start_mode_photo(event, context, mode)

    if postcard_privacy_pilot is not None:
        @router.message_callback(F.callback.payload.startswith('pc:'))
        async def postcard_privacy_action(event: MessageCallback, context: MemoryContext):
            await postcard_privacy_pilot.callback(
                event, context, waiting_state=PosterStates.waiting_for_photo,
                text_state=PosterStates.waiting_for_card_text,
            )

    async def start_mode_photo(event, context, mode, *, video=False, music_order_id=None, seed=None):
        if postcard_privacy_requested(mode, video=video):
            if postcard_privacy_pilot is None:
                await postcard_privacy_hold(event)
            else:
                await postcard_privacy_pilot.open(
                    event, context, waiting_state=PosterStates.waiting_for_photo,
                    text_state=PosterStates.waiting_for_card_text,
                )
            return
        await context.clear()
        if seed:await context.update_data(**seed)
        await context.update_data(mode=mode)
        if video:
            await context.update_data(video_flow=True, video_amount_kopecks=29900, video_product='direct')
            if music_order_id:
                await context.update_data(music_prepaid_id=music_order_id)
                await persist_music_draft(event,context,'photo')
        if mode in ROLE_CARD_FIELDS:
            await context.update_data(card_role_session=uuid4().hex)
            if not video:
                await context.set_state(PosterStates.waiting_for_card_role_info)
                await _reply(event, ROLE_CARD_QUESTIONS[mode])
                return
        await context.set_state(PosterStates.waiting_for_photo)
        if mode == "mode_ny_family":
            text = "Отправьте одно общее фото семьи, где видны лица всех участников. Затем напишите поздравление для открытки. /cancel — отмена."
        elif mode == "mode_vision":
            text = "Отправьте одно фото для плаката. /cancel — отмена."
        else:
            text = "Отправьте одно фото для открытки. Затем напишите поздравление для открытки. /cancel — отмена."
        await _reply(event, photo_request(text))

    @router.message_callback(F.callback.payload.in_({"examples", "help"}))
    async def menu_callback(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Открываю…")

        if event.callback.payload == "examples":
            from commercial_recovery import real_demo_allowed
            if not real_demo_allowed('vision_before_after'):
                await send_menu_examples(event, CATEGORY_MENUS['cat_vision'][0])
                return
            photos = (
                (EXAMPLES_DIR / "before.jpg", "Фото до:"),
                (EXAMPLES_DIR / "after.jpg", "Результат:"),
            )
            if not all(path.is_file() for path, _ in photos):
                logger.warning("Не найдены локальные фотографии примера.")
                await _reply(event, "Пример временно недоступен. Попробуйте позже.")
                return
            try:
                if event.bot is None:
                    raise RuntimeError("Бот не привязан к событию.")
                await _reply(event, EXAMPLE_TEXT)
                for path, caption in photos:
                    image = await event.bot.upload_media(
                        InputMedia(path=str(path), type=UploadType.IMAGE)
                    )
                    token = image.payload.token
                    if not isinstance(token, str) or not token.strip():
                        raise RuntimeError("MAX вернул пустой media token.")
                    sent = await _reply(event, caption, attachments=[image])
                    if sent is None:
                        raise RuntimeError("MAX не подтвердил отправку примера.")
            except Exception as exc:
                logger.error("Не удалось отправить пример (%s).", type(exc).__name__)
                await _reply(event, "Не удалось отправить пример. Попробуйте позже.")
        else:
            await _reply(event, HELP_TEXT, attachments=[help_keyboard()])

    @router.message_callback(F.callback.payload.in_(set(HELP_ANSWERS)))
    async def help_callback(event: MessageCallback) -> None:
        if event.message is None:
            await event.ack(notification="Меню недоступно. Отправьте /start.")
            return
        await event.ack(notification="Открываю…")
        if event.callback.payload == "help_payment":
            text = (
                "Выберите пакет ниже и нажмите «Оплатить» в следующем сообщении.\n\n"
                + friday.menu_text(PAYMENT_PACKAGES_TEXT)
                if payments else HELP_ANSWERS["help_payment"]
            )
            await _reply(event, text, attachments=[await purchase_keyboard(event.get_ids()[1])])
        elif event.callback.payload in {"help_support", "help_generation"}:
            await _reply(event, HELP_ANSWERS[event.callback.payload], parse_mode=ParseMode.HTML)
        else:
            await _reply(event, HELP_ANSWERS[event.callback.payload])

    @router.message_created(PosterStates.waiting_for_photosession_photo)
    async def collect_photosession_photo(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        data = await context.get_data()
        if not family_photosession_selected(data):
            await context.clear()
            await context.set_state(PosterStates.waiting_for_mode)
            await _reply(event, "Выберите фотосессию заново.", attachments=[main_keyboard()])
            return
        body = event.message.body
        photos = [a for a in (getattr(body, "attachments", None) or []) if a.type == "image"
                  and isinstance(a.payload, PhotoAttachmentPayload) and a.payload.url] if body else []
        if len(photos) != 1:
            await _reply(event, photo_request(
                "Нужно одно общее фото семьи из трёх человек, отправленное как изображение."
                if data["template"] == "fam3" else
                "Нужно одно общее фото семьи с малышом или малышами, отправленное как изображение."
                if data["template"] == "toddlers" else
                "Нужно одно общее фото мамы и дочки (2 человека), отправленное как изображение."
                if data["template"] in ("mom_daughter",'mom_daughter_5') else
                "Нужно одно фото женщины, отправленное как изображение."
                if data['template']=='woman_red' else
                'Нужно одно фото девочки, отправленное как изображение.'
                if data['template']==STUDIO_BIRTHDAY_TEMPLATE else
                "Нужно одно общее фото мамы и сына (2 человека), отправленное как изображение. Кролик на фото не нужен."
                if data["template"] == "rabbit" else
                "Нужно одно общее фото семьи из 3 и более человек, отправленное как изображение."
            ))
            return
        await context.update_data(photo=await retain_photo_payload(photos[0].payload))
        await run_family_photosession(event, context)

    @router.message_created(PosterStates.waiting_for_photo)
    async def collect_photo(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        data = await context.get_data()
        if postcard_privacy_requested(data.get('mode'), video=data.get('video_flow', False)):
            if postcard_privacy_pilot is None:
                await postcard_privacy_hold(event)
            else:
                await postcard_privacy_pilot.accept_photo(event, context, text_state=PosterStates.waiting_for_card_text)
            return
        if data.get('video_flow') and not await ensure_music_access(event,context):
            return
        if not data.get('video_flow') and data.get('mode') in ROLE_CARD_FIELDS and not data.get(ROLE_CARD_FIELDS[data['mode']]):
            await context.set_state(PosterStates.waiting_for_card_role_info)
            await _reply(event, ROLE_CARD_QUESTIONS[data['mode']])
            return
        body = event.message.body
        attachments = (body.attachments or []) if body else []
        photos = [
            attachment
            for attachment in attachments
            if attachment.type == "image"
            and isinstance(attachment.payload, PhotoAttachmentPayload)
        ]
        if len(photos) != 1 or not photos[0].payload.url:
            await _reply(event, photo_request("Нужно одно фото, отправленное как изображение. /cancel — отмена."))
            return
        data = await context.get_data()
        await context.update_data(photo=await retain_photo_payload(photos[0].payload), variants=[], sent_count=0,
                                  batch_id=None, new_batch_requested=False)
        if data.get("mode") in POSTCARD_PROMPTS:
            await context.update_data(sphere=data["mode"], card_text=None)
            await context.set_state(PosterStates.waiting_for_card_text)
            await persist_music_draft(event,context,'text')
            await _reply(event, CARD_TEXT_PROMPT)
            return
        await context.set_state(PosterStates.waiting_for_prompt)
        await _reply(event,
            "✅ Фото получено!\n\n"
            "Теперь опиши свою мечту или желание (до 200 символов). "
            "Например: «Машина тесла с бордовым салоном, я за рулем» "
            "или «Я на пляже на Мальдивах».\n\n"
            "/cancel — отмена"
        )

    song_review_locks={}

    async def finish_fun_details(event,context):
        await context.set_state(PosterStates.waiting_for_audio_fun_payment)
        await _reply(event,friday.menu_text(AUDIO_FUN_PAYMENT_TEXT),attachments=[await audio_payment_keyboard(event,context,'fun',(
            ('Оплатить 159 ₽ и получить 2 варианта','audio_fun_payment_soon'),('⬅️ Назад','audio_tariff_fun')))])

    async def start_card_song_review(event,context,kind,target):
        # Reopening an already reviewed checkout never loses its words or creates a second bill.
        data=await context.get_data();user=event.get_ids()[1]
        current=data.get('cartoon_theme' if kind=='cartoon' else 'mode')
        key=data.get('cartoon_order_id' if kind=='cartoon' else 'music_prepaid_id')
        order=await (get_cartoon_order(key) if kind=='cartoon' else get_musical_order(key)) if key else None
        if order and order['user_id']==user and current==target and order['status']=='paid':
            if kind=='cartoon':
                await activate_cartoon_order(context,order)
                await _reply(event,CARTOON_PHOTO_PROMPT if await context.get_state()==PosterStates.waiting_for_avatar_photo
                    else 'Оплата подтверждена. Продолжайте по последнему сообщению.')
            else:await resume_music_inputs(event,context,order)
            return
        if order and order['user_id']==user and current==target and order['status']=='pending' and data.get('_song_seed'):
            await context.update_data(song_product_seed=reviewed_song_seed(data),song_product_kind=kind)
            try:await checkout_song_product(event,context,kind,target)
            except Exception:
                logger.exception('Не удалось повторно открыть счёт по утверждённой песне')
                await _reply(event,'Не удалось открыть счёт. Слова и голос сохранены. Попробуйте ещё раз.')
            return
        # Preserve free admin generations even when starting over or changing words.
        from cartoon_avatar_archive import remember
        try:await remember(user,data)
        except Exception:
            logger.exception('Не удалось архивировать готовую картинку перед сменой сценария')
            await _reply(event,'Не удалось сохранить ссылку на готовую картинку. Данные не сброшены; попробуйте ещё раз.');return
        # New purchases approve words before checkout; no photo generation here.
        await context.clear()
        flow='cartoon' if kind=='cartoon' else 'video'
        mother=target in MOTHER_THEMES | MOTHER_MODES
        label=CARTOON_THEMES[target] if kind=='cartoon' else next((name for name,key in MODE_BUTTONS if key==target),'Поздравление')
        await context.update_data(card_song_precheckout=True,card_song_kind=kind,card_song_target=target,
            card_song_label=mother_title(target) if mother else label,
            song_setup_flow=flow,song_setup_prompt=MOTHER_DETAILS_PROMPT if mother else VIDEO_SONG_CUSTOM_TEXT_PROMPT,
            song_setup_state=str(PosterStates.waiting_for_card_song_details),song_setup_step='voice',
            song_setup_token=uuid4().hex,song_setup_voice=None)
        await context.set_state(PosterStates.waiting_for_song_setup)
        if kind=='cartoon' and mother:
            from mother_broadcast import example_attachment
            try:
                example=await example_attachment(event.bot)
                await _reply(event,('🎬 Пример стиля и сюжета ко Дню матери. В вашем видео будет песня ко дню рождения и торт со свечами.' if target=='theme_mother_bday' else '🎬 Пример мульт-открытки ко Дню матери:'),attachments=[example])
            except Exception:
                logger.warning('Не удалось показать пример мульт-открытки ко Дню матери.')
                await _reply(event,'Пример временно недоступен.')
            await _reply(event,friday.menu_text(mother_description(target)))
        await song_review.setup_voice(event,context)

    @router.message_created(PosterStates.waiting_for_card_song_details)
    async def card_song_details(event:MessageCreated,context:MemoryContext):
        if is_bot_message(event) or event.get_ids()[1] is None:return
        user=event.get_ids()[1];lock=song_review_locks.setdefault(user,asyncio.Lock())
        if lock.locked():return
        async with lock:
            data=await context.get_data()
            if not data.get('card_song_precheckout'):return
            text=(getattr(event.message.body,'text',None) or '').strip()
            if not text or len(text)>(500 if data.get('card_song_label') in MOTHER_LABELS else 1000):
                await _reply(event,data['song_setup_prompt']);return
            await context.update_data(chosen_song_phrase=text,video_song_phrase=text,song_custom_text=text)
            try:
                await song_review.prepare(event,context,flow=data['song_setup_flow'],details=text,
                    label=data['card_song_label'],audio_format='fun',style=data.get('song_style'),writer=lyric_writer,admin=admin_user_id)
            except Exception:
                logger.exception('Не удалось подготовить текст открытки перед оплатой')
                await _reply(event,'Не удалось подготовить слова. Музыка и картинка ещё не создавались. Попробуйте выбрать голос ещё раз.')

    async def continue_reviewed_song(event,context,flow):
        data=await context.get_data()
        if data.get('song_review_rewrite_pending'):
            old_audio={k:v for k,v in data.items() if k in video_cache(data) or k.startswith(('song_1_','song_2_'))}
            archive=list(data.get('song_rewrite_archive',[]))
            if old_audio:archive.append(old_audio)
            clear={k:None for k in video_cache(data) if k.startswith('video_song_') or k in ('audio_url','video_merged_url','video_merged_source')}
            clear.update({k:None for k in data if k.startswith(('song_1_','song_2_'))})
            await context.update_data(**clear,song_rewrite_archive=archive,chosen_song_url=None,song_attempt=1,
                selected_song_variant=None,cartoon_preview_token=None,song_review_rewrite_pending=False)
            data=await context.get_data()
        await context.update_data(audio_lyrics=data['song_review_lyrics'])
        if flow=='product:audio':
            audio_format=data.get('song_review_format','gift')
            scenarios=AUDIO_GIFT_SCENARIOS if audio_format=='gift' else AUDIO_FUN_SCENARIOS
            chosen=next((key for key,(label,_) in scenarios.items() if label==data['song_review_label']),
                        'gift_scen_custom' if audio_format=='gift' else 'audio_fun_universal')
            scenario=gift_scenario_name(chosen) if audio_format=='gift' else chosen.removeprefix('audio_fun_')
            await context.update_data(card_song_precheckout=False,
                **({'gift_scenario':scenario,'gift_details':data['song_review_details']} if audio_format=='gift'
                   else {'song_scenario':scenario,'song_details':data['song_review_details']}))
            flow=audio_format
            data=await context.get_data()
        elif flow.startswith('product:'):
            await context.update_data(card_song_precheckout=False)
            await launch_song_product(event,context,flow.split(':')[1]);return
        if data.get('card_song_precheckout'):
            seed=reviewed_song_seed(data)
            await context.update_data(song_product_seed=seed,song_product_kind=data['card_song_kind'])
            await checkout_song_product(event,context,data['card_song_kind'],data['card_song_target'])
            return
        if flow=='fun' and data.get('song_review_label') in MOTHER_LABELS and data.get('song_review_format')=='gift':
            await context.update_data(gift_scenario=data.get('song_scenario'),gift_details=data['song_review_details'],
                gift_chorus_phrase=data['song_review_details'])
            flow='gift'
        if flow=='fun':
            if event.get_ids()[1]==admin_user_id and data.get('song_review_no_preview'):
                await deliver_admin_reviewed_song(event,context,'fun')
            else:await finish_fun_details(event,context)
        elif flow=='gift':
            await context.set_state(PosterStates.waiting_for_gift_preview)
            if event.get_ids()[1]==admin_user_id:
                if data.get('song_review_no_preview'):await deliver_admin_reviewed_song(event,context,'gift')
                else:await generate_gift_preview(event,context)
            elif payments is None:await _reply(event,'Оплата временно недоступна. Текст сохранён.')
            else:
                order_id,link=await prepare_audio_checkout(context,event.get_ids()[1],'gift',await context.get_data())
                b=InlineKeyboardBuilder().row(LinkButton(text=f"💳 Оплатить песню — {(await get_audio_order(order_id))['amount_kopecks']//100} ₽",url=link)).row(home_button())
                await _reply(event,'🎵 Слова и голос выбраны. После оплаты создадим песню и пришлём её в этот чат.',attachments=[b.as_markup()])
        elif flow=='cartoon':
            if not await ensure_cartoon_access(event,context,acknowledged=True):return
            await context.set_state(PosterStates.waiting_for_cartoon_song_phrase)
            await prepare_cartoon_music_preview(event,context)
        else:
            if not await ensure_music_access(event,context):return
            await context.set_state(PosterStates.waiting_for_video_song_phrase)
            if flow=='teacher':
                await context.update_data(video_teacher_lyrics_source=data['song_review_details'],
                    video_song_lyrics=data['song_review_lyrics'],video_song_tags=data['song_review_tags'],video_song_title=data['song_review_title'])
            await finish_video_selection(event,context)

    async def deliver_admin_reviewed_song(event,context,audio_format):
        data=await context.get_data();user=event.get_ids()[1]
        if user!=admin_user_id or not song_review.approved(data,data.get('song_review_details')):return
        key=data.get('audio_checkout_id')
        order=await get_audio_order(key) if key else None
        if not order or order['lyrics']!=data['song_review_lyrics']:
            key=f'audio-{user}-{uuid4().hex}'
            scenario=data.get('gift_scenario') if audio_format=='gift' else data.get('song_scenario')
            await create_audio_order(key,user,audio_format,scenario,data['song_review_details'],
                data['song_review_tags'],data['song_review_notes'],data['song_review_tags'],data['song_review_title'])
            await update_audio_order(key,lyrics=data['song_review_lyrics'])
            await context.update_data(audio_checkout_id=key)
        await grant_audio_admin_access(key,user)
        await PaidAudioWorker(event.bot,generator=song_generator,waiter=song_waiter,
            lyric_writer=lyric_writer,admin_user_id=admin_user_id).process(key)

    def reviewed_song_seed(data):
        seed={k:v for k,v in data.items() if k.startswith('song_review_') or k.startswith('song_setup_') or k=='song_style'}
        seed.update(_song_seed=True,song_custom_text=data['song_review_details'],video_song_phrase=data['song_review_details'],
                    chosen_song_phrase=data['song_review_details'],chosen_song='audio_fun_'+mother_suffix(data['song_review_label']) if data['song_review_label'] in MOTHER_LABELS else 'audio_fun_universal')
        return seed

    async def launch_song_product(event,context,kind):
        data=await context.get_data()
        if not song_review.approved(data,data.get('song_review_details')):return
        seed=reviewed_song_seed(data)
        await context.update_data(song_product_seed=seed,song_product_kind=kind)
        if data['song_review_label'] in MOTHER_LABELS:
            await checkout_song_product(event,context,kind,('theme_' if kind=='cartoon' else 'mode_')+mother_suffix(data['song_review_label']))
            return
        choices=(tuple((v,'song_product_theme:'+k) for k,v in CARTOON_THEMES.items()) if kind=='cartoon'
                 else tuple((label,'song_product_mode:'+mode) for label,mode in MODE_BUTTONS if mode in POSTCARD_PROMPTS and mode not in ('mode_vision','mode_mother')))
        await context.set_state(PosterStates.waiting_for_mode)
        await _reply(event,'🎨 Выберите оформление. Текст и выбранный голос сохранятся; затем выставим счёт.',attachments=[navigation_keyboard((*choices,('🏠 Главный экран','back_to_main')), columns=2)])

    async def checkout_song_product(event,context,kind,target):
        data=await context.get_data();seed=data.get('song_product_seed');user=event.get_ids()[1]
        if not seed or data.get('song_product_kind')!=kind or not song_review.approved(seed,seed.get('song_review_details')):return
        if user!=admin_user_id and payments is None:
            await _reply(event,'Оплата временно недоступна. Слова и голос сохранены.');return
        if seed.get('song_review_format')=='fun' and (kind=='music' or (kind=='cartoon' and target in MOTHER_THEMES)):
            await context.update_data(card_song_precheckout=True,card_song_kind=kind,card_song_target=target,
                song_setup_flow='video' if kind=='music' else 'cartoon',song_setup_voice=seed['song_review_voice'])
            if kind=='cartoon':
                await _reply(event,'Перед оплатой покажу первый куплет и припев.')
            else:
                await _reply(event,'Для этого формата нужна полная песня. Покажу полный текст с вашими деталями для проверки — перед оплатой.')
            await song_review.prepare(event,context,flow='video' if kind=='music' else 'cartoon',details=seed['song_review_details'],
                label=seed['song_review_label'] if kind=='music' else mother_title(target),audio_format='gift',style=seed.get('song_style'),writer=lyric_writer,admin=admin_user_id)
            return
        if kind=='cartoon':
            if target not in CARTOON_THEMES:return
            if target in MOTHER_THEMES:await increment_counter(target+'_click',user_id=user)
            product=CARTOON_PRODUCTS['cat_cartoon_'+mother_suffix(target) if target in MOTHER_THEMES else 'cat_cartoon']
            key=None;order=None
            if user!=admin_user_id:
                old=await get_cartoon_order(data.get('cartoon_order_id',''))
                if old and old['user_id']==user and old['status']=='pending' and old['theme']==target and old['tariff']==product[0]:
                    key=old['order_id'];order=old
                else:
                    key=await create_cartoon_order(f'cartoon_{user}_{target}_{uuid4().hex}',user,target,product[0])
                    order=await get_cartoon_order(key)
            seed.update(cartoon_flow=product[0],cartoon_amount_kopecks=order['amount_kopecks'] if order else product[1],
                cartoon_theme=target,cartoon_mode=target,cartoon_session_id=uuid4().hex,avatar_attempt=1,avatar_urls={},avatar_preview_urls={})
            if key:
                seed['cartoon_order_id']=key
                await update_cartoon_order(key,fsm_data=json.dumps(seed,ensure_ascii=False),fsm_state=str(PosterStates.waiting_for_avatar_photo))
            await context.clear();await context.update_data(**seed)
            if user==admin_user_id:
                await context.set_state(PosterStates.waiting_for_avatar_photo)
                await _reply(event,'👑 Режим администратора: оплата пропущена. Слова и голос сохранены.\n\n'+CARTOON_PHOTO_PROMPT,
                    attachments=[navigation_keyboard((('♻️ Вернуть готовую картинку','restore_cartoon_menu'),))]);return
            await context.set_state(PosterStates.waiting_for_cartoon_payment)
            link=await payments.create_payment_link(user,order_id=key,amount=order['amount_kopecks']//100,description=order['product_name'])
            b=InlineKeyboardBuilder().row(LinkButton(text=f"💳 Оплатить {order['amount_kopecks']//100} ₽",url=link))
            b.row(CallbackButton(text='✅ Продолжить после оплаты',payload='cartoon_resume:'+key)).row(home_button())
            await _reply(event,('🎬 Мульт-открытка для мамы — 60 секунд. Песня начинается сразу со слов.\n' if target in MOTHER_THEMES else '🎬 Мульт-открытка с вашей песней.\n')+'Слова и голос сохранены. После оплаты загрузите фото героя.',attachments=[b.as_markup()])
        else:
            if target not in POSTCARD_PROMPTS:return
            if target in MOTHER_MODES:await increment_counter('click_'+mother_suffix(target)+'_music',user_id=user)
            key=None;order=None
            if user!=admin_user_id:
                old=await get_musical_order(data.get('music_prepaid_id',''))
                if old and old['user_id']==user and old['status']=='pending' and old['prepaid'] and old['mode']==target:
                    key=old['order_id'];order=old
                else:
                    key=await create_prepaid_musical_order(f'music_{user}_{uuid4().hex}',user,target)
                    order=await get_musical_order(key)
            seed.update(video_flow=True,video_product='direct',mode=target,video_amount_kopecks=order['amount_kopecks'] if order else 29900,
                video_song_scenario='audio_fun_'+mother_suffix(target) if target in MOTHER_MODES else 'audio_fun_universal')
            if key:
                seed['music_prepaid_id']=key
                await save_musical_draft(key,user,seed,'photo')
            await context.clear();await context.update_data(**seed)
            if user==admin_user_id:
                await start_mode_photo(event,context,target,video=True,seed=seed);return
            await context.set_state(PosterStates.waiting_for_video_payment)
            link=await payments.create_musical_payment_link(order_id=key,amount=order['amount_kopecks']//100,description=order['product_name'])
            b=InlineKeyboardBuilder().row(LinkButton(text=f"💳 Оплатить {order['amount_kopecks']//100} ₽",url=link))
            b.row(CallbackButton(text='✅ Продолжить после оплаты',payload='music_resume:'+key)).row(home_button())
            await _reply(event,'🎵 Музыкальная открытка: ваше фото и выбранная песня. Текст и голос сохранены. После оплаты загрузите фото и поздравление.',attachments=[b.as_markup()])

    @router.message_callback(F.callback.payload.startswith('song_product_theme:') | F.callback.payload.startswith('song_product_mode:'))
    async def song_product_choice(event:MessageCallback,context:MemoryContext):
        await event.ack(notification='Оформление заказа')
        if event.get_ids()[1] is None or event.message is None:return
        kind='cartoon' if event.callback.payload.startswith('song_product_theme:') else 'music'
        try:await checkout_song_product(event,context,kind,event.callback.payload.split(':',1)[1])
        except Exception:
            logger.exception('Не удалось оформить продукт по утверждённой песне')
            await _reply(event,'Не удалось оформить счёт. Готовый текст сохранён; обратитесь в поддержку.')

    @router.message_callback(F.callback.payload.startswith('song_setup:'))
    async def song_setup_action(event:MessageCallback,context:MemoryContext):
        await event.ack(notification='Настройки песни')
        if event.get_ids()[1] is None or event.message is None:return
        await song_review.setup_action(event,context)

    @router.message_created(PosterStates.waiting_for_song_setup)
    async def song_setup_input(event:MessageCreated,context:MemoryContext):
        if not is_bot_message(event):await song_review.custom_style(event,context)

    async def reopen_admin_song_text(event,context):
        user=event.get_ids()[1]
        if admin_user_id is None or user!=admin_user_id:return
        data=await context.get_data()
        if await context.get_state() in (PosterStates.cartoon_generating,PosterStates.generating,PosterStates.generating_video_teacher):
            await _reply(event,'Дождитесь завершения текущего запроса. Все готовые материалы сохраняются.');return
        if data.get('cartoon_order_id'):
            order=await get_cartoon_order(data['cartoon_order_id'])
            if not order or order['user_id']!=user:
                await _reply(event,'Это заказ другого пользователя. Его текст и файлы не изменены.');return
        if data.get('music_prepaid_id'):
            order=await get_musical_order(data['music_prepaid_id'])
            if not order or order['user_id']!=user:
                await _reply(event,'Это заказ другого пользователя. Его текст и файлы не изменены.');return
        flow='cartoon' if data.get('cartoon_flow') else 'video' if data.get('video_flow') else data.get('song_review_flow')
        details=data.get('song_review_details') or data.get('chosen_song_phrase') or data.get('video_song_phrase') or data.get('song_details') or data.get('gift_details')
        if flow not in ('cartoon','video','fun','gift') or not details:
            await _reply(event,'Откройте текущую песню или мульт-открытку: не найден сохранённый текст для переписывания.');return
        label=data.get('song_review_label') or CARTOON_THEMES.get(data.get('cartoon_theme'))
        scenario=data.get('video_song_scenario') or data.get('chosen_song')
        if not label:label=VIDEO_SONG_SCENARIOS.get(scenario,('Песня',))[0]
        voice=data.get('song_review_voice') or data.get('song_setup_voice')
        await context.update_data(song_review_approved=False,song_review_lyrics=None,song_review_rewrite_pending=True,
            song_setup_flow=flow,song_setup_voice=voice,video_song_phrase=details,song_custom_text=details,
            chosen_song_phrase=details if flow=='cartoon' else data.get('chosen_song_phrase'),cartoon_preview_token=None)
        await _reply(event,'✍️ Перепишу слова, сохранив картинку, аватар и готовые сцены. Новую музыку запущу только после подтверждения текста.')
        await song_review.prepare(event,context,flow=flow,details=details,label=label,
            audio_format=data.get('song_review_format') or ('gift' if flow=='gift' else 'fun'),
            style=data.get('song_style'),writer=lyric_writer,admin=admin_user_id)
        if data.get('cartoon_order_id'):await persist_cartoon_state(context)

    @router.message_callback(F.callback.payload.startswith('admin_song_rewrite:'))
    async def admin_song_rewrite(event:MessageCallback,context:MemoryContext):
        await event.ack(notification='Текст песни')
        if event.message is None or event.get_ids()[1]!=admin_user_id or admin_user_id is None:return
        data=await context.get_data()
        if event.callback.payload.split(':',1)[1]!=data.get('cartoon_preview_token'):return
        lock=song_review_locks.setdefault(event.get_ids()[1],asyncio.Lock())
        if lock.locked():return
        async with lock:await reopen_admin_song_text(event,context)

    async def show_restore_avatar(event,context,asset):
        image=await upload_image_for_max(event.bot,asset['image_url'])
        await context.update_data(cartoon_restore_preview_id=asset['id'])
        b=InlineKeyboardBuilder().row(CallbackButton(text='✅ Использовать эту картинку',payload='restore_cartoon_use:'+str(asset['id'])))
        b.row(home_button())
        await _reply(event,'Готовая картинка из хранилища. Убедитесь, что на ней нет надписи PREVIEW. '
            'При выборе картинка не генерируется заново; текущие слова песни сохранятся.',attachments=[image,b.as_markup()])

    @router.message_created(Command('restore_cartoon_image'))
    async def restore_cartoon_image(event:MessageCreated,context:MemoryContext):
        user=event.get_ids()[1]
        if (not hasattr(event,'callback') and is_bot_message(event)) or admin_user_id is None or user!=admin_user_id:return
        if await context.get_state() in (PosterStates.cartoon_generating,PosterStates.generating):
            await _reply(event,'Дождитесь завершения текущей генерации.');return
        from cartoon_avatar_archive import remember,recent,import_saved_orders,legacy_objects,save,storage_key,display_date
        data=await context.get_data()
        await remember(user,data)
        parts=(event.message.body.text or '').split(maxsplit=1) if not hasattr(event,'callback') else []
        arg=parts[1].strip() if len(parts)>1 else ''
        try:
            if arg=='storage':
                config=Config.from_env()
                await _reply(event,'Ищу до 60 последних картинок за 7 дней. Новая генерация не запускается.')
                items,complete=await legacy_objects(config)
                if not items:
                    await _reply(event,'В проверенной части хранилища подходящих картинок не найдено.');return
                await context.update_data(cartoon_restore_storage_items=items,cartoon_restore_storage_page=0)
                await show_storage_avatars(event,context,complete=complete)
                return
            if arg:
                storage_key(Config.from_env(),arg)
                asset_id=await save(user,arg,data.get('cartoon_theme') or 'theme_mother')
                from cartoon_avatar_archive import get
                await show_restore_avatar(event,context,await get(user,asset_id));return
            await import_saved_orders(user)
            assets=await recent(user)
            if not assets:
                await _reply(event,'Ссылки не сохранились в заказах. Для старой картинки используйте '
                    '/restore_cartoon_image storage — покажу файлы из хранилища, включая оригиналы.');return
            b=InlineKeyboardBuilder()
            for asset in assets:
                label=CARTOON_THEMES.get(asset['theme'],asset['theme'])
                b.row(CallbackButton(text=f"{display_date(asset['created_at'])} · {label}",payload='restore_cartoon_show:'+str(asset['id'])))
            b.row(home_button())
            await _reply(event,'Выберите сохранённую картинку. Если нужной нет: /restore_cartoon_image storage',attachments=[b.as_markup()])
        except Exception:
            logger.exception('Не удалось открыть архив мульт-аватаров')
            await _reply(event,'Не удалось открыть сохранённую картинку. Проверьте ссылку или доступ к хранилищу. Генерация не запускалась.')

    async def show_storage_avatars(event,context,*,complete=True):
        data=await context.get_data();items=data.get('cartoon_restore_storage_items',[])
        page=data.get('cartoon_restore_storage_page',0)
        from cartoon_avatar_archive import save,display_date
        for item in items[page:page+3]:
            asset_id=await save(event.get_ids()[1],item['url'],data.get('cartoon_theme') or 'theme_mother')
            image=await upload_image_for_max(event.bot,item['url'])
            b=InlineKeyboardBuilder().row(CallbackButton(text='Выбрать эту картинку',payload='restore_cartoon_show:'+str(asset_id)))
            await _reply(event,'Сохранённый файл · '+display_date(item['date'])+'\nВыбирайте оригинал без PREVIEW.',attachments=[image,b.as_markup()])
        await context.update_data(cartoon_restore_storage_page=page+3)
        if page+3<len(items):
            await _reply(event,'Показать следующие сохранённые файлы?',attachments=[navigation_keyboard((('Ещё картинки','restore_cartoon_more'),))])
        if not complete:await _reply(event,'Проверена часть хранилища (до 20 000 файлов). При необходимости можно указать точную ссылку после команды.')

    @router.message_callback(F.callback.payload.startswith('restore_cartoon_show:') | F.callback.payload.startswith('restore_cartoon_use:') | F.callback.payload.in_({'restore_cartoon_more','restore_cartoon_menu'}))
    async def restore_cartoon_pick(event:MessageCallback,context:MemoryContext):
        await event.ack(notification='Сохранённая картинка')
        user=event.get_ids()[1]
        if admin_user_id is None or user!=admin_user_id or event.message is None:return
        lock=cartoon_locks.setdefault(user,asyncio.Lock())
        if lock.locked():return
        async with lock:
            if await context.get_state() in (PosterStates.cartoon_generating,PosterStates.generating):return
            payload=event.callback.payload
            if payload=='restore_cartoon_menu':
                await restore_cartoon_image(event,context);return
            if payload=='restore_cartoon_more':
                await show_storage_avatars(event,context);return
            from cartoon_avatar_archive import get
            try:asset_id=int(payload.split(':',1)[1])
            except ValueError:return
            asset=await get(user,asset_id)
            if not asset:return
            if payload.startswith('restore_cartoon_show:'):
                await show_restore_avatar(event,context,asset);return
            data=await context.get_data()
            if data.get('cartoon_restore_preview_id')!=asset_id:return
            if data.get('cartoon_order_id'):
                order=await get_cartoon_order(data['cartoon_order_id'])
                if not order or order['user_id']!=user:
                    await _reply(event,'Это заказ другого пользователя. Его материалы не изменены.');return
                if order['status']=='completed':
                    await context.update_data(cartoon_order_id=None)
            if data.get('cartoon_theme') and data['cartoon_theme']!=asset['theme']:
                await _reply(event,'Картинка относится к другой теме. Откройте нужную мульт-открытку.');return
            theme=asset['theme']
            if theme not in CARTOON_THEMES:return
            details=data.get('song_review_details') or data.get('chosen_song_phrase')
            approved=song_review.approved(data,details)
            await context.update_data(cartoon_theme=theme,cartoon_mode=theme,
                cartoon_flow=mother_suffix(theme) if theme in MOTHER_THEMES else 'short',
                cartoon_amount_kopecks=CARTOON_TARIFFS[mother_suffix(theme) if theme in MOTHER_THEMES else 'short'][0],
                cartoon_session_id=data.get('cartoon_session_id') or uuid4().hex,
                chosen_avatar=asset['image_url'],original_image_url=asset['image_url'],avatar_attempt=1,
                avatar_urls={'1':asset['image_url']},avatar_1_url=asset['image_url'],avatar_preview_urls={},
                cartoon_restore_preview_id=None,chosen_song='audio_fun_'+mother_suffix(theme) if theme in MOTHER_THEMES else 'audio_fun_universal',
                chosen_song_phrase=details,video_song_phrase=details,_song_seed=approved,
                card_song_precheckout=False)
            await context.set_state(PosterStates.waiting_for_avatar_review)
            await persist_cartoon_state(context)
            await _reply(event,'✅ Готовая картинка восстановлена. Слова песни сохранены. Продолжить с этой картинкой?',
                attachments=[navigation_keyboard((('✅ Продолжить','avatar_ok_1'),('🏠 Главный экран','back_to_main')))])

    @router.message_created(Command('mother_song_start'))
    async def mother_song_start(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        parts = (event.message.body.text or '').split()
        try:
            if len(parts) not in (2,3):
                raise ValueError
            start = float(parts[1].replace(',', '.'))
            variant = int(parts[2]) if len(parts)==3 else None
        except ValueError:
            await _reply(event, 'После прослушивания укажите секунду и вариант: /mother_song_start 13 2 — 13 секунд для варианта 2.'); return
        lock = cartoon_locks.setdefault(admin_user_id, asyncio.Lock())
        if lock.locked() or await context.get_state() == PosterStates.cartoon_generating:
            await _reply(event, 'Дождитесь завершения текущего запроса.'); return
        async with lock:
            import copy
            from mother_admin_sessions import latest, save
            from mother_recovery import manual_start, recover_order
            data = copy.deepcopy(await context.get_data())
            if data.get('cartoon_theme') not in MOTHER_THEMES:
                snapshot = await latest(admin_user_id)
                data = snapshot[0] if snapshot else {}
            try:
                if data.get('cartoon_order_id'):
                    order = await get_cartoon_order(data['cartoon_order_id'])
                    if not order or order['user_id'] != admin_user_id or order['status'] not in ('paid', 'manual'):
                        raise ValueError('Доступно только для собственного оплаченного незавершённого заказа.')
                    if order['status'] == 'manual':
                        if not await recover_order(order, PosterStates.waiting_for_cartoon_music_review, start=start, variant=variant):
                            raise ValueError('Не удалось восстановить этап проверки песни.')
                        order = await get_cartoon_order(order['order_id'])
                        data = json.loads(order['fsm_data'])
                    else:
                        manual_start(data, start, variant=variant)
                else:
                    manual_start(data, start, variant=variant)
            except ValueError as exc:
                await _reply(event, str(exc)); return
            await context.set_data(data)
            await context.set_state(PosterStates.waiting_for_cartoon_music_review)
            await persist_cartoon_state(context)
            await save(admin_user_id, data, PosterStates.waiting_for_cartoon_music_review)
            await _reply(event, f'✅ Вариант {data.get("selected_song_variant") or 1}. Начало слов сохранено: {start:g} с. Песня и картинка сохранены. '
                         'Для продолжения отправьте /mother_resume и подтвердите песню. Новые генерации сейчас не запускаются.')

    @router.message_created(Command('mother_assets'))
    async def mother_assets(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1] != admin_user_id:
            return
        from mother_recovery import assets, urls
        parts = (event.message.body.text or '').split()
        if len(parts) > 2:
            await _reply(event, 'Используйте /mother_assets или /mother_assets ID_заказа.'); return
        try:
            label, saved = await assets(admin_user_id, parts[1] if len(parts) == 2 else None,
                                         await context.get_data())
            image, audio = urls(saved)
        except ValueError as exc:
            await _reply(event, str(exc)); return
        buttons = InlineKeyboardBuilder()
        text = 'Сохранённые материалы: '+str(label)
        from private_media import is_private, upload_for_max, Access
        if image:
            text += '\n🖼 Оригинал картинки: '+image
            if not is_private(image):buttons.row(download_button(text='⬇️ Картинка', url=image))
        else:
            text += '\nКартинка пока не сохранена.'
        if audio:
            text += '\n🎵 Полная песня: '+audio
            if not is_private(audio):buttons.row(download_button(text='⬇️ Песня', url=audio))
        else:
            text += '\nПесня пока не сохранена.'
        await _reply(event, text, attachments=[buttons.as_markup()] if image or audio else [])
        # Links remain available if MAX cannot upload one of the original files.
        for url, uploader, caption in ((image, upload_image_for_max, '🖼 Сохранённая картинка'),
                                       (audio, upload_audio_for_max, '🎵 Сохранённая песня')):
            if url:
                try:
                    if is_private(url):
                        access=Access(None,'admin',admin_id=admin_user_id,reason='export')
                        attachment=await upload_for_max(event.bot,url,access,kind='image' if url==image else 'audio',destination_user=admin_user_id)
                        await event.bot.send_message(user_id=admin_user_id,text=caption,attachments=[attachment])
                        continue
                    else: attachment = await uploader(event.bot, url)
                    await _reply(event, caption, attachments=[attachment])
                except Exception:
                    logger.warning('Не удалось приложить сохранённый файл мульт-открытки; ссылка отправлена.')

    @router.message_created(Command('mother_resume'))
    async def mother_resume(event:MessageCreated,context:MemoryContext):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        lock=cartoon_locks.setdefault(admin_user_id,asyncio.Lock())
        if lock.locked() or await context.get_state()==PosterStates.cartoon_generating:
            await _reply(event,'Текущий запрос ещё выполняется.');return
        from mother_admin_sessions import latest
        snapshot=await latest(admin_user_id)
        if not snapshot:
            await _reply(event,'Сохранённых этапов тестового мультфильма нет. Картинку можно вернуть через /restore_cartoon_image.');return
        async with lock:
            data,saved_state=snapshot
            from mother_recovery import can_recover_start, recover_order, saved_start, restore_start_selection, urls
            restore_start_selection(data)
            if can_recover_start(data):
                if data.get('cartoon_order_id'):
                    order = await get_cartoon_order(data['cartoon_order_id'])
                    if order and order['user_id'] == admin_user_id:
                        await recover_order(order, PosterStates.waiting_for_cartoon_song_phrase)
                        order = await get_cartoon_order(order['order_id'])
                        if order['status'] != 'paid':
                            await _reply(event, 'Заказ сохранён для проверки поддержки. Новые запросы не запускались.'); return
                data['cartoon_video_failed'] = False
            await context.set_data(data)
            if not data.get('chosen_avatar') or not song_review.approved(data,data.get('chosen_song_phrase') or data.get('song_review_details')):
                await context.set_state(saved_state)
                await _reply(event,'Данные теста восстановлены. Сначала выберите картинку и утвердите слова песни. Для правок — /rewrite_song, для готовой картинки — /restore_cartoon_image.');return
            await context.set_state(PosterStates.waiting_for_cartoon_music_review)
            start = saved_start(data)
            if start is not None and not data.get('cartoon_video_failed'):
                token = uuid4().hex
                selected = data.get('selected_song_variant') or 1
                image, audio = urls(data)
                await context.update_data(selected_song_variant=selected, video_song_url=audio,
                    chosen_song_url=audio, cartoon_resume_token=token, cartoon_preview_token=None)
                await persist_cartoon_state(context)
                # Always retain the admin checkpoint, including older tests without song_review_user.
                from mother_admin_sessions import save
                await save(admin_user_id, await context.get_data(), PosterStates.waiting_for_cartoon_music_review)
                await _reply(event, f'🎵 Сохранён вариант {selected}. При сборке первые {start:g} секунд песни будут убраны. '
                    'Картинка, песня и задания сцен сохранены. Продолжить создание видео?',
                    attachments=[navigation_keyboard((('🎬 Продолжить создание видео','mother_continue_saved:'+token),))])
                return
            if data.get('cartoon_video_failed'):
                await _reply(event, 'Материалы сохранены, но блокировка ещё активна. '
                    'Нельзя повторять неизвестные запросы сцен. Для проверки нужны последние записи журнала; '
                    'песню и картинку можно получить через /mother_assets.')
                return
            await _reply(event,'Восстановлен последний тестовый мультфильм: '+data['cartoon_session_id']+
                '. Картинка, песня и ID сцен сохранены. Продолжение — после подтверждения под песней.')
            await prepare_cartoon_music_preview(event,context)

    @router.message_callback(F.callback.payload.startswith('mother_continue_saved:'))
    async def mother_continue_saved(event: MessageCallback, context: MemoryContext):
        if admin_user_id is None or event.get_ids()[1] != admin_user_id or event.message is None:
            await event.ack(notification='Недоступно.'); return
        lock = cartoon_locks.setdefault(admin_user_id, asyncio.Lock())
        if lock.locked():
            await event.ack(notification='Создание уже выполняется.'); return
        async with lock:
            data = dict(await context.get_data())
            from mother_recovery import saved_start, urls
            if (event.callback.payload.split(':')[-1] != data.get('cartoon_resume_token')
                    or await context.get_state() != PosterStates.waiting_for_cartoon_music_review
                    or saved_start(data) is None):
                await event.ack(notification='Используйте актуальную кнопку после /mother_resume.'); return
            if not await ensure_cartoon_access(event, context):
                return
            await event.ack(notification='Продолжаю с сохранённой песней…')
            image, audio = urls(data)
            data.update(video_song_url=audio, chosen_song_url=audio)
            await context.update_data(cartoon_resume_token=None, video_song_url=audio, chosen_song_url=audio)
            await persist_cartoon_state(context)
            await generate_confirmed_cartoon_video(event, context, data)

    @router.message_created(Command('mother_minute'))
    async def mother_minute(event:MessageCreated,context:MemoryContext):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        data=await context.get_data()
        if data.get('cartoon_theme') not in MOTHER_THEMES or not data.get('chosen_avatar'):
            await _reply(event,'Сначала откройте мульт-открытку ко Дню матери и выберите готовую картинку.');return
        if await context.get_state()==PosterStates.cartoon_generating:
            await _reply(event,'Дождитесь завершения текущего запроса.');return
        if not (data.get('song_1_url') or data.get('video_song_url')):
            await _reply(event,'Сначала подготовьте полную песню. Картинка сохранена.');return
        old=data.get('cartoon_kling_story')
        if old and any((shot.get('image_submitting') and not shot.get('image_url')) or
                (shot.get('video_submitting') and not shot.get('video_url')) for shot in old.get('shots',[])):
            await _reply(event,'Есть незавершённая старая сцена. Сначала проверьте её задачу, чтобы не оплатить повторную генерацию.');return
        archive=list(data.get('cartoon_kling_story_archive',[]))
        archive.append({k:v for k,v in data.items() if k in ('cartoon_kling_story','cartoon_kling_task_id',
            'cartoon_kling_video_url','cartoon_kling_source','video_merged_url','video_merged_source') and v is not None})
        await context.update_data(cartoon_kling_story_archive=archive,cartoon_kling_story=None,
            cartoon_kling_task_id=None,cartoon_kling_video_url=None,cartoon_kling_source=None,
            video_merged_url=None,video_merged_source=None,cartoon_video_failed=False)
        await persist_cartoon_state(context)
        await _reply(event,'Картинка и песня сохранены. Подготовлю новую минутную версию: старые файлы останутся в архиве. '
            'Новые сцены начнут создаваться после вашего подтверждения под песней.')
        await prepare_cartoon_music_preview(event,context)

    @router.message_created(Command('rewrite_song'))
    async def admin_song_rewrite_command(event:MessageCreated,context:MemoryContext):
        if is_bot_message(event) or admin_user_id is None or event.get_ids()[1]!=admin_user_id:return
        lock=song_review_locks.setdefault(event.get_ids()[1],asyncio.Lock())
        if lock.locked():return
        async with lock:await reopen_admin_song_text(event,context)

    @router.message_callback(F.callback.payload.startswith('song_review:'))
    async def song_review_action(event:MessageCallback,context:MemoryContext):
        await event.ack(notification='Песня')
        user=event.get_ids()[1]
        if user is None or event.message is None:return
        if event.callback.payload.split(':')[1] in ('rewrite','manual') and user!=admin_user_id:
            await _reply(event,'Эта кнопка доступна только администратору.');return
        lock=song_review_locks.setdefault(user,asyncio.Lock())
        if lock.locked():return
        async with lock:
            try:
                flow=await song_review.action(event,context,lyric_writer)
                if flow:await continue_reviewed_song(event,context,flow)
                if (await context.get_data()).get('cartoon_order_id'):await persist_cartoon_state(context)
                if (await context.get_data()).get('music_prepaid_id'):await persist_music_draft(event,context,'phrase')
            except Exception:
                logger.exception('Не удалось подготовить или подтвердить слова песни')
                await _reply(event,'Не удалось продолжить. Данные и готовые материалы сохранены. Попробуйте снова или обратитесь в поддержку.')

    @router.message_created(PosterStates.waiting_for_song_review)
    async def song_review_input(event:MessageCreated,context:MemoryContext):
        if is_bot_message(event):return
        user=event.get_ids()[1]
        if user is None:return
        if ((await context.get_data()).get('song_review_step')=='manual' and user!=admin_user_id
                and not (await context.get_data()).get('song_review_no_preview')):return
        lock=song_review_locks.setdefault(user,asyncio.Lock())
        if lock.locked():return
        async with lock:
            try:await song_review.edit(event,context,lyric_writer)
            except ValueError as exc:await _reply(event,str(exc))
            except Exception:
                logger.exception('Не удалось обновить слова песни')
                await _reply(event,'Не удалось обновить текст. Музыка не запускалась. Попробуйте выбрать голос ещё раз.')

    @router.message_created(PosterStates.waiting_for_gift_mother_bday)
    @router.message_created(PosterStates.waiting_for_gift_mother)
    @router.message_created(PosterStates.waiting_for_gift_bday)
    @router.message_created(PosterStates.waiting_for_gift_anniv)
    @router.message_created(PosterStates.waiting_for_gift_parents)
    @router.message_created(PosterStates.waiting_for_gift_child)
    @router.message_created(PosterStates.waiting_for_gift_friend)
    @router.message_created(PosterStates.waiting_for_gift_custom)
    @router.message_created(PosterStates.waiting_for_gift_ny)
    @router.message_created(PosterStates.waiting_for_gift_teacher)
    async def collect_gift_details(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        data = await context.get_data()
        payload = audio_scenario_key(data.get("gift_scenario", ""), "gift")
        if payload not in GIFT_SCENARIO_STATES or await context.get_state() != GIFT_SCENARIO_STATES[payload]:
            await context.clear()
            await context.set_state(PosterStates.waiting_for_mode)
            await _reply(event, "Выберите сценарий подарочной песни заново.",
                         attachments=[navigation_keyboard((("Выбрать сценарий", "gift_choose_scenario"),))])
            return
        body = event.message.body
        details = (body.text or "").strip() if body else ""
        if not details or len(details)>(500 if AUDIO_GIFT_SCENARIOS[payload][0] in MOTHER_LABELS else 1000):
            await _reply(event, AUDIO_GIFT_SCENARIOS[payload][1])
            return
        await context.update_data(gift_details=details, gift_chorus_phrase=details)
        if await song_review.prepare(event,context,flow='gift',details=details,label=AUDIO_GIFT_SCENARIOS[payload][0],audio_format='gift',style=data.get('song_style'),writer=lyric_writer,admin=admin_user_id):return
        await context.set_state(PosterStates.waiting_for_gift_preview)
        await generate_gift_preview(event, context)

    @router.message_created(PosterStates.waiting_for_gift_preview)
    async def gift_preview_message(event: MessageCreated, context: MemoryContext) -> None:
        if not is_bot_message(event):
            data = await context.get_data()
            order = await get_audio_order(data.get('audio_checkout_id',''))
            if data.get('song_review_no_preview'):
                await _reply(event,'Готовая песня уже отправлена в чат.' if order and order.get('delivered') else 'Текст согласован. После оплаты создадим и пришлём готовую песню без предварительного прослушивания.')
                return
            if order and order['preview_url']:
                await PaidAudioWorker(event.bot, payments=payments, admin_user_id=admin_user_id).deliver_preview(order)
                return
            await _reply(event, "Песня и фрагмент создаются. Пришлю ссылку, когда превью будет готово. Чтобы изменить детали, выберите сценарий заново.",
                         attachments=[navigation_keyboard((("⬅️ Назад", "gift_choose_scenario"),))])

    @router.message_created(PosterStates.waiting_for_song_details)
    async def collect_song_details(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        data = await context.get_data()
        if "audio_fun_" + str(data.get("song_scenario", "")) not in AUDIO_FUN_SCENARIOS:
            await context.clear()
            await context.set_state(PosterStates.waiting_for_mode)
            await _reply(event, "Выбери сценарий песни заново.",
                         attachments=[navigation_keyboard((("🔥 Песня по фану", "audio_tariff_fun"),))])
            return
        body = event.message.body
        details = (body.text or "").strip() if body else ""
        if not details or len(details)>(500 if AUDIO_FUN_SCENARIOS['audio_fun_'+data['song_scenario']][0] in MOTHER_LABELS else 1000):
            await _reply(event, AUDIO_FUN_SCENARIOS['audio_fun_' + data['song_scenario']][1])
            return
        await context.update_data(song_details=details, song_chorus_phrase=details)
        if await song_review.prepare(event,context,flow='fun',details=details,label=AUDIO_FUN_SCENARIOS['audio_fun_'+data['song_scenario']][0],audio_format='fun',style=data.get('song_style'),writer=lyric_writer,admin=admin_user_id):return
        await finish_fun_details(event,context)

    @router.message_created(PosterStates.waiting_for_card_text)
    async def collect_card_text(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        data = await context.get_data()
        if postcard_privacy_requested(data.get('mode'), video=data.get('video_flow', False)):
            if postcard_privacy_pilot is None:
                await postcard_privacy_hold(event)
            else:
                await postcard_privacy_pilot.generate(event, context)
            return
        if data.get('video_flow') and not await ensure_music_access(event,context):
            return
        if data.get("mode") not in POSTCARD_PROMPTS:
            await context.set_state(PosterStates.waiting_for_mode)
            await _reply(event, "Выберите открытку в меню.", attachments=[main_keyboard()])
            return
        if not data.get('video_flow') and data['mode'] in ROLE_CARD_FIELDS and not data.get(ROLE_CARD_FIELDS[data['mode']]):
            await context.set_state(PosterStates.waiting_for_card_role_info)
            await _reply(event, ROLE_CARD_QUESTIONS[data['mode']])
            return
        photo = data.get("photo")
        if not isinstance(photo, dict) or not isinstance(photo.get("url"), str) or not photo["url"]:
            await context.set_state(PosterStates.waiting_for_photo)
            await _reply(event, photo_request("Фото не сохранилось. Пожалуйста, загрузите фото заново."))
            return
        body = event.message.body
        text = (body.text or "").strip() if body else ""
        if not text or len(text) > MAX_CARD_TEXT_LENGTH:
            await _reply(event, f"Напишите поздравление текстом — от 1 до {MAX_CARD_TEXT_LENGTH} символов.")
            return
        if data.get("card_text") != text:
            await context.update_data(
                variants=[], sent_count=0, batch_id=None, new_batch_requested=False,
                fixed_card_text=None, fixed_card_text_source=None,
            )
        await context.update_data(card_text=text, sphere=data["mode"])
        if data.get('video_flow'):
            await persist_music_draft(event,context,'text')
            if data['mode'] in ROLE_CARD_FIELDS:
                # Тематика берётся из уже введённого поздравления, без отдельного вопроса.
                await context.update_data(**{ROLE_CARD_FIELDS[data['mode']]: text})
                await generate_role_video_preview(event, context)
            else:
                await show_video_songs(event, context)
            return
        logger.info("Начинаю генерацию открытки с текстом: %s", text)
        await generate_and_send(event, context)

    @router.message_created(PosterStates.waiting_for_sphere)
    @router.message_created(PosterStates.waiting_for_prompt)
    async def collect_sphere(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        data = await context.get_data()
        if postcard_privacy_requested(data.get('mode'), video=data.get('video_flow', False)):
            await start_mode_photo(event, context, 'mode_ny')
            return
        if data.get("mode") in POSTCARD_PROMPTS:
            await context.set_state(PosterStates.waiting_for_card_text)
            await _reply(event, CARD_TEXT_PROMPT)
            return
        body = event.message.body
        sphere = (body.text or "").strip() if body else ""
        if len(sphere) > 200:
            await _reply(event, "Слишком длинное описание. Пожалуйста, уложись в 200 символов")
            return
        if not sphere:
            await _reply(event, "Напиши свою мечту или желание текстом. /cancel — отмена")
            return
        data = await context.get_data()
        if data.get("sphere") != sphere:
            await context.update_data(
                variants=[], sent_count=0, batch_id=None, new_batch_requested=False
            )
        await context.update_data(sphere=sphere)
        await generate_and_send(event, context)

    @router.message_callback(
        (F.callback.payload == "more") | F.callback.payload.startswith("more:")
    )
    async def result_callback(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None:
            await event.ack(notification="Сообщение удалено. Отправьте /start.")
            return
        parts = (event.callback.payload or "").split(":")
        if len(parts) not in {1, 2}:
            await event.ack(notification="Кнопка недоступна.")
            return
        if await context.get_state() == PosterStates.generating:
            await event.ack(notification="Плакат уже создаётся. Подождите.")
            return
        mode = (await context.get_data()).get("mode", "mode_vision")
        if mode not in GENERATION_EVENTS:
            mode = "mode_vision"
        await event.ack(notification="Жду новое фото.")
        if mode in ROLE_CARD_FIELDS or postcard_privacy_requested(mode):
            await start_mode_photo(event, context, mode)
            return
        await context.clear()
        await context.update_data(mode=mode)
        await context.set_state(PosterStates.waiting_for_photo)
        await _reply(event, photo_request("Отправьте новое общее фото семьи. /cancel — отмена." if mode == "mode_ny_family"
                     else "Отправьте новое фото. /cancel — отмена."))

    @router.message_callback(F.callback.payload == "postcard_retry")
    async def retry_postcard(event: MessageCallback, context: MemoryContext) -> None:
        if event.message is None or (await context.get_data()).get("mode") not in POSTCARD_PROMPTS:
            await event.ack(notification="Выберите открытку в /start.")
            return
        if await context.get_state() not in (PosterStates.waiting_for_mode, PosterStates.waiting_for_card_text):
            await event.ack(notification="Повтор недоступен. Используйте последнее меню.")
            return
        await event.ack(notification="Повторяю…")
        await generate_and_send(event, context)

    @router.message_created(PosterStates.waiting_for_mode)
    async def choose_mode(event: MessageCreated, context: MemoryContext) -> None:
        if not is_bot_message(event):
            if await resume_cartoon_photo(event, context):
                return
            await _reply(event, "Выберите карту желаний или открытку кнопкой.", attachments=[main_keyboard()])

    @router.message_created(PosterStates.generating)
    async def generating(event: MessageCreated) -> None:
        if not is_bot_message(event):
            await _reply(event, "Плакат уже создаётся. Пожалуйста, подождите.")

    router.message_created(PosterStates.waiting_for_paid_music_reupload)(collect_paid_music_reupload)

    @router.message_created(PosterStates.waiting_for_animation_photo)
    async def collect_animation_photo(event: MessageCreated, context: MemoryContext):
        if is_bot_message(event):
            return
        data = await context.get_data()
        order = await get_animation_order(data.get('animation_order_id', ''))
        if not order or order['user_id'] != event.get_ids()[1] or order['status'] != 'paid':
            await _reply(event, 'Выберите оплаченный пакет в разделе «Оживление фотографий».')
            return
        body = event.message.body
        photos = [a for a in (getattr(body, 'attachments', None) or []) if a.type == 'image'
                  and isinstance(a.payload, PhotoAttachmentPayload) and a.payload.url]
        if len(photos) != 1:
            await _reply(event, 'Отправьте одну фотографию как изображение. На фото должно быть не более 5 человек. Для пакета отправляйте фото по одному.')
            return
        try:
            await queue_animation_photo(order['user_id'], order['order_id'], await retain_image_url(photos[0].payload.url),
                getattr(body, 'mid', None) or uuid4().hex)
        except ValueError as exc:
            await _reply(event, str(exc), attachments=[navigation_keyboard((('✨ Оживление фотографий', 'cat_animation'),))])
            return
        rows = await animation_orders_for_user(order['user_id'])
        remaining = next(row['remaining'] for row in rows if row['order_id'] == order['order_id'])
        await _reply(event, '🎬 Фотография принята! Создаю 5-секундное видео. Это может занять 5–15 минут. '
            'Я пришлю результат в этот чат.\n\n' + (f'Можно отправить следующее фото. Осталось: {remaining}.' if remaining
            else 'Все фото пакета приняты.'))

    @router.message_created(PosterStates.waiting_for_custom_occasion)
    @router.message_created(PosterStates.waiting_for_custom_contact)
    @router.message_created(PosterStates.waiting_for_custom_names)
    @router.message_created(PosterStates.waiting_for_custom_idea)
    @router.message_created(PosterStates.waiting_for_custom_materials)
    @router.message_created(PosterStates.waiting_for_custom_deadline)
    async def collect_custom_form(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        state = await context.get_state()
        if state == PosterStates.waiting_for_custom_deadline:
            await _reply(event, '6/6. Насколько срочно нужен заказ?',
                         attachments=[navigation_keyboard(tuple((label, key) for key, label in CUSTOM_DEADLINES.items()))])
            return
        step_index = next((i for i, step in enumerate(CUSTOM_FORM_STEPS) if step[0] == state), None)
        if step_index is None:
            return
        _, field, limit, question = CUSTOM_FORM_STEPS[step_index]
        body = event.message.body
        if field == 'materials':
            photos = [await retain_photo_payload(item.payload) for item in (getattr(body, 'attachments', None) or [])
                      if item.type == 'image' and isinstance(item.payload, PhotoAttachmentPayload)
                      and item.payload.token and item.payload.url]
            if not photos:
                await _reply(event, 'Отправьте фото как изображение.\n\n' + question)
                return
            await context.update_data(custom_materials=photos)
            await context.set_state(PosterStates.waiting_for_custom_deadline)
            await _reply(event, '6/6. Насколько срочно нужен заказ?',
                         attachments=[navigation_keyboard(tuple((label, key) for key, label in CUSTOM_DEADLINES.items()))])
        else:
            text = (getattr(body, 'text', None) or '').strip()
            if not text or text.startswith('/') or len(text) > limit:
                await _reply(event, f'Напишите ответ текстом (до {limit} символов).\n\n' + question)
                return
            await context.update_data(**{'custom_' + field: text})
            next_step = CUSTOM_FORM_STEPS[step_index + 1]
            await context.set_state(next_step[0])
            await _reply(event, next_step[3])

    @router.message_created()
    async def echo(event: MessageCreated, context: MemoryContext) -> None:
        if is_bot_message(event):
            return
        state = await context.get_state()
        if state == PosterStates.waiting_for_animation_photo:
            await collect_animation_photo(event, context)
            return
        if state in tuple(step[0] for step in CUSTOM_FORM_STEPS) + (PosterStates.waiting_for_custom_deadline,):
            await collect_custom_form(event, context)
            return
        if state == PosterStates.cartoon_manual_review and (await context.get_data()).get('cartoon_video_failed'):
            await cartoon_video_support(event)
            return
        if state is None or state == PosterStates.waiting_for_cartoon_payment:
            if await resume_cartoon_photo(event, context):
                return
        if state == PosterStates.waiting_for_card_role_info:
            await collect_card_role_info(event, context)
            return
        if state == PosterStates.waiting_for_card_song_details:
            await card_song_details(event, context)
            return
        if state in (PosterStates.waiting_for_video_song_phrase, PosterStates.waiting_for_cartoon_song_phrase):
            await collect_video_song_phrase(event, context)
            return
        if state == PosterStates.waiting_for_video_teacher_details:
            await collect_video_teacher_details(event, context)
            return
        if state == PosterStates.generating_video_teacher:
            await _reply(event, 'Текст песни создаётся. Пожалуйста, подождите.')
            return
        if state == PosterStates.waiting_for_avatar_photo:
            await collect_cartoon_photo(event, context)
            return
        if state == PosterStates.cartoon_generating:
            await _reply(event, 'Персонаж, песня или видео создаётся. Пожалуйста, подождите.')
            return
        if state in (PosterStates.waiting_for_cartoon_style, PosterStates.waiting_for_avatar_review,
                     PosterStates.waiting_for_cartoon_song, PosterStates.waiting_for_cartoon_payment, PosterStates.waiting_for_cartoon_music_review):
            await _reply(event, 'Пожалуйста, выберите действие кнопкой под последним сообщением. /cancel — отмена.')
            return
        if state in GIFT_SCENARIO_STATES.values():
            await collect_gift_details(event, context)
            return
        if state == PosterStates.waiting_for_gift_preview:
            await gift_preview_message(event, context)
            return
        if state == PosterStates.waiting_for_song_details:
            await collect_song_details(event, context)
            return
        if state == PosterStates.waiting_for_card_text:
            # MAX останавливает поиск на первом подходящем обработчике:
            # простой return не передаст событие следующему хендлеру.
            logger.info("FSM: передаю текст из общего обработчика в waiting_for_card_text.")
            await collect_card_text(event, context)
            return
        if state is not None:
            logger.info("Общий обработчик пропустил сообщение в состоянии %s.", state)
            return
        body = event.message.body
        if body is not None and body.text is not None and body.text != "":
            await _reply(event, text=body.text)

    @router.message_created(Command('postcards_saved', 'postcards_revoke'))
    async def retained_postcard_settings(event: MessageCreated, context: MemoryContext):
        from commercial_recovery import active
        from postcard_recovery_db import revoke
        from service_recovery import _saved
        if not active() or event.message.recipient.chat_type != 'dialog' or is_bot_message(event):
            return
        user_id = event.get_ids()[1]
        if user_id is None:
            return
        if event.message.body.text.split()[0].split('@')[0] == '/postcards_revoke':
            await revoke(user_id)
            await context.clear()
            await _reply(event, 'Согласие пилота отозвано. Вопрос об удалении сохранённых материалов можно направить в поддержку.')
        else:
            await _saved(event, user_id)

    @router.message_callback(F.callback.payload.startswith('legacy_download:'))
    async def legacy_download(event: MessageCallback):
        from legacy_media import active, deliver
        from private_media import MediaError

        if not active() or event.message is None or event.message.recipient.chat_type != 'dialog':
            return
        await event.ack(notification='Проверяю доступ к файлу')
        try:
            await deliver(event.bot, event.get_ids()[1], event.callback.payload)
        except MediaError:
            await _reply(event, 'Файл недоступен. Обратитесь в поддержку.')

    @router.message_callback(F.callback.payload.startswith('private_media_download:'))
    async def private_media_download(event: MessageCallback, context: MemoryContext):
        from private_media import PREFIX, PrivateMedia, MediaError, upload_for_max, user_access
        user_id = event.get_ids()[1]
        await event.ack(notification='Проверяю доступ к файлу')
        if user_id is None: return
        reference = PREFIX + event.callback.payload.removeprefix('private_media_download:')
        access = await user_access(user_id)
        service = None
        try:
            if Config.from_env().private_media_read_only:
                from private_media_emergency import deliver_saved
                await deliver_saved(event.bot,reference)
                return
            service = PrivateMedia(Config.from_env())
            metadata = await asyncio.to_thread(service.stat, reference, access)
            family = metadata['content_type'].split('/')[0]
            kind = family if family in ('image','audio','video') else 'file'
            attachment = await upload_for_max(event.bot, reference, access, kind=kind,destination_user=user_id)
            await event.bot.send_message(user_id=user_id, text='Ваш файл', attachments=[attachment])
        except MediaError:
            await _reply(event, 'Файл недоступен. Обратитесь в поддержку.')
        finally:
            if service is not None: await asyncio.to_thread(service.close)

    return router
