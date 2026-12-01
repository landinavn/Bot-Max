"""MAX conversation for the three New Year postcard templates."""

import asyncio
from collections.abc import Awaitable, Callable
from hashlib import sha256
from uuid import uuid4

from maxapi import F
from maxapi.context import MemoryContext
from maxapi.context.state_machine import State, StatesGroup
from maxapi.types import CallbackButton, MessageCallback, MessageCreated, PhotoAttachmentPayload
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

import database
from legacy_image_storage import owned_delivery, uses_attachment
from image_service import (
    GenerationLimitError,
    GenerationNotConfigured,
    GenerationTimeoutError,
    ImageModerationError,
    MAX_CARD_TEXT_LENGTH,
    UnsupportedPhotoFormatError,
)
from newyear_cards import (
    CardGroup,
    FAILED_EVENT,
    MAX_PEOPLE,
    MAX_REFERENCES,
    OPEN_EVENT,
    REGENERATE_EVENT,
    START_EVENT,
    TEMPLATES,
    event_key,
)
from private_media import MediaError, download_button, is_private, retain_image_url
from promo1111 import image_balance
from result_navigation import result_keyboard
from safe_logging import get_logger


logger = get_logger(__name__)
OPEN_PAYLOAD = OPEN_EVENT
TEMPLATE_PAYLOAD = "newyear_template:"
ACTION_PAYLOAD = "newyear_action:"
AGE_PAYLOAD = "newyear_age:"
AGE_CHOICES = (
    ("Только дети", "children"),
    ("Есть подростки, без взрослых", "teen"),
    ("Есть взрослые", "adult_or_mixed"),
)
GENERATION_ERRORS = {
    ImageModerationError: ("moderation", "Сервис отклонил фото. Отправьте другое фото."),
    GenerationTimeoutError: ("timeout", "Сервис не ответил вовремя. Можно повторить с теми же фото."),
    UnsupportedPhotoFormatError: ("invalid_image", "Одно из изображений повреждено или не поддерживается. Проверьте фото."),
    GenerationNotConfigured: ("not_configured", "Создание открытки временно недоступно."),
    GenerationLimitError: ("limit", "Сервис перегружен. Попробуйте позже."),
    MediaError: ("media_unavailable", "Не удалось получить или сохранить изображение. Попробуйте позже."),
}


class NewYearCardStates(StatesGroup):
    menu = State()
    photos = State()
    count = State()
    age = State()
    ready = State()
    generating = State()
    delivery = State()
    delivered = State()


def _token():
    return uuid4().hex[:12]


def _dialog(event):
    return event.message is not None and getattr(event.message.recipient, "chat_type", None) == "dialog"


def _from_bot(event):
    return bool(getattr(getattr(event.message, "sender", None), "is_bot", False))


def _action(action, token):
    return f"{ACTION_PAYLOAD}{action}:{token}"


def register_newyear_cards(
    router, *, reply, navigation, purchase, generation_locks, admin_user_id, generator, upload_image,
    on_generation: Callable[[int], Awaitable[None]],
):
    async def metric(user_id, event, data=None, group=None, *, error=None):
        key = event if data is None else event_key(event, data["newyear_template"], group, error=error)
        try:
            await database.increment_counter(key, user_id=user_id)
        except Exception as exc:
            logger.event("request_failed", product="postcards", error=exc)

    def back():
        return ("⬅️ К шаблонам", OPEN_PAYLOAD)

    async def show_templates(event):
        buttons = tuple((scene.title, TEMPLATE_PAYLOAD + key) for key, scene in TEMPLATES.items())
        await reply(event, "🎄 Новогодние открытки\n\nВыберите сюжет для себя или близких.",
                    attachments=[navigation((*buttons, ("⬅️ Назад", "back_to_cards")))])

    @router.message_callback(F.callback.payload == OPEN_PAYLOAD)
    async def open_newyear_cards(event: MessageCallback, context: MemoryContext):
        await event.ack(notification="Новогодние открытки")
        user_id = event.get_ids()[1]
        if not _dialog(event) or user_id is None:
            if event.message is not None:
                await reply(event, "Откройте личный чат с ботом для создания открытки.")
            return
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await reply(event, "Открытка уже создаётся. Пожалуйста, подождите.")
            return
        async with lock:
            await context.clear()
            await context.set_state(NewYearCardStates.menu)
            await show_templates(event)
            await metric(user_id, OPEN_EVENT)

    @router.message_callback(F.callback.payload.in_({TEMPLATE_PAYLOAD + key for key in TEMPLATES}))
    async def choose_newyear_template(event: MessageCallback, context: MemoryContext):
        await event.ack(notification="Выбираю сюжет")
        user_id = event.get_ids()[1]
        if not _dialog(event) or user_id is None:
            return
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await reply(event, "Открытка уже создаётся. Пожалуйста, подождите.")
            return
        async with lock:
            template = event.callback.payload.removeprefix(TEMPLATE_PAYLOAD)
            if template not in TEMPLATES:
                return
            session = _token()
            await context.clear()
            await context.update_data(
                mode="newyear_card", newyear_template=template, newyear_session=session,
                newyear_action=session, newyear_photos=[],
            )
            await context.set_state(NewYearCardStates.photos)
            try:
                await database.record_newyear_card_activity(user_id, template)
            except Exception as exc:
                logger.event("request_failed", product="postcards", error=exc)
            await reply(
                event, f"🎄 {TEMPLATES[template].title}\n\n"
                f"Отправьте от 1 до {MAX_REFERENCES} фото изображениями. Можно прислать одно общее фото "
                "или несколько отдельных. Лица участников должны быть хорошо видны. "
                "Используйте фотографии, которыми вправе пользоваться.\n\n"
                "Когда загрузите все фото, нажмите «Фото загружены». /cancel — отмена.",
                attachments=[navigation((("Фото загружены", _action("photos", session)), back()))],
            )

    @router.message_created(NewYearCardStates.photos)
    async def collect_newyear_photos(event: MessageCreated, context: MemoryContext):
        user_id = event.get_ids()[1]
        if not _dialog(event) or user_id is None or _from_bot(event):
            return
        async with generation_locks.setdefault(user_id, asyncio.Lock()):
            if await context.get_state() != NewYearCardStates.photos:
                return
            data = await context.get_data()
            attachments = getattr(event.message.body, "attachments", None) or []
            incoming = list(dict.fromkeys(
                item.payload.url for item in attachments
                if item.type == "image" and isinstance(item.payload, PhotoAttachmentPayload)
                and item.payload.url
            ))
            if not incoming:
                await reply(event, "Отправьте фотографии как изображения.")
                return
            photos = data["newyear_photos"]
            # MAX may redeliver the same message or attachment.
            seen = set(data.get("newyear_seen", ()))
            fingerprinted = {sha256(url.encode()).hexdigest(): url for url in incoming}
            pending = {key: url for key, url in fingerprinted.items() if key not in seen}
            if len(photos) + len(pending) > MAX_REFERENCES:
                await reply(event, f"Можно использовать до {MAX_REFERENCES} фото. Отправьте меньше или завершите загрузку.")
                return
            retained = [await retain_image_url(url) for url in pending.values()]
            if (await context.get_data()).get("newyear_session") != data["newyear_session"]:
                return
            combined = [*photos, *retained]
            await context.update_data(newyear_photos=combined, newyear_seen=sorted(seen.union(pending)))
            await reply(event, f"Фото получено: {len(combined)} из {MAX_REFERENCES}.",
                        attachments=[navigation((("Фото загружены", _action("photos", data["newyear_action"])), back()))])

    @router.message_created(NewYearCardStates.count)
    async def collect_newyear_group(event: MessageCreated, context: MemoryContext):
        user_id = event.get_ids()[1]
        if not _dialog(event) or user_id is None or _from_bot(event):
            return
        async with generation_locks.setdefault(user_id, asyncio.Lock()):
            if await context.get_state() != NewYearCardStates.count:
                return
            text = (getattr(event.message.body, "text", "") or "").strip()
            if not (text.isascii() and text.isdecimal() and len(text) <= 2 and 1 <= int(text) <= MAX_PEOPLE):
                await reply(event, f"Напишите число участников от 1 до {MAX_PEOPLE}.")
                return
            data = await context.update_data(newyear_count=int(text))
            await context.set_state(NewYearCardStates.age)
            choices = tuple((label, AGE_PAYLOAD + kind + ":" + data["newyear_action"]) for label, kind in AGE_CHOICES)
            await reply(event, "Кто будет на открытке? Выберите возрастную группу.",
                        attachments=[navigation((*choices, back()))])

    @router.message_callback(F.callback.payload.startswith(AGE_PAYLOAD))
    async def choose_newyear_age(event: MessageCallback, context: MemoryContext):
        await event.ack(notification="Настраиваю открытку")
        user_id = event.get_ids()[1]
        if not _dialog(event) or user_id is None:
            return
        async with generation_locks.setdefault(user_id, asyncio.Lock()):
            data = await context.get_data()
            kind, _, token = event.callback.payload.removeprefix(AGE_PAYLOAD).partition(":")
            if await context.get_state() != NewYearCardStates.age or token != data.get("newyear_action"):
                return
            try:
                CardGroup(data["newyear_count"], kind)
            except ValueError:
                return
            await context.update_data(newyear_age=kind)
            await context.set_state(NewYearCardStates.ready)
            await reply(event,
                        "Можно создать открытку без надписи или прислать поздравление "
                        f"до {MAX_CARD_TEXT_LENGTH} символов. Бот разместит его в свободной зоне сверху.",
                        attachments=[navigation((("Создать без надписи", _action("generate", token)), back()))])

    async def deliver(event, context, data):
        url = data["newyear_result"]
        token = data["newyear_action"]
        repeat = CallbackButton(text="Создать ещё вариант", payload=_action("repeat", token))
        buttons = InlineKeyboardBuilder()
        if uses_attachment(url):
            buttons.row(repeat)
        else:
            buttons.row(download_button(text="Скачать", url=url), repeat)
        keyboard = result_keyboard(buttons)
        try:
            with owned_delivery(url, event.get_ids()[1]):
                image = await upload_image(event.bot, url)
            current = await context.get_data()
            if current.get("newyear_session") != data["newyear_session"]:
                return
            sent = await reply(event, "🎄 Ваша новогодняя открытка готова!", attachments=[image, keyboard])
            if sent is None:
                raise RuntimeError("MAX did not confirm delivery")
        except Exception as exc:
            logger.event("request_failed", product="postcards", error=exc)
            current = await context.get_data()
            if current.get("newyear_session") == data["newyear_session"]:
                await reply(event, "Открытка готова. Повторите отправку без новой генерации и списания.",
                            attachments=[navigation((("Повторить отправку", _action("deliver", token)), back()))])
            return
        current = await context.get_data()
        if current.get("newyear_session") == data["newyear_session"]:
            await context.set_state(NewYearCardStates.delivered)

    async def generate(event, context, user_id, data, text, *, repeat=False):
        group = CardGroup(data["newyear_count"], data["newyear_age"])
        is_admin = admin_user_id is not None and user_id == admin_user_id
        if not is_admin and not image_balance(await database.get_user(user_id)):
            action = "repeat" if repeat and await context.get_state() == NewYearCardStates.delivered else "retry"
            await context.update_data(newyear_caption=text)
            await reply(event, "Для этой открытки нужна одна генерация. Выберите пакет и затем продолжите.",
                        attachments=[await purchase(user_id), navigation(
                            (("Продолжить открытку", _action(action, data["newyear_action"])), back()))])
            return
        session = data["newyear_session"]
        token = _token()
        data = await context.update_data(newyear_action=token, newyear_result=None, newyear_caption=text)
        await context.set_state(NewYearCardStates.generating)
        if repeat:
            await metric(user_id, REGENERATE_EVENT, data, group)
        await metric(user_id, START_EVENT, data, group)
        try:
            await reply(event, "⏳ Создаю новогоднюю открытку…")
            urls = await generator(tuple(data["newyear_photos"]), data["newyear_template"], group, card_text=text)
            if len(urls) != 1 or not (urls[0].startswith("https://") or is_private(urls[0])):
                raise RuntimeError("Image service returned an invalid result")
            if (await context.get_data()).get("newyear_session") != session:
                await metric(user_id, FAILED_EVENT, data, group, error="cancelled")
                return
            if is_admin:
                await database.increment_generations(user_id, event_name="gen_newyear_card")
            elif not await database.deduct_credit(user_id, count_generation=True, generation_event="gen_newyear_card",
                                                  allow_promo_images=True):
                raise RuntimeError("Image credit unavailable after generation")
        except Exception as exc:
            error, notice = GENERATION_ERRORS.get(type(exc), ("generation_error", "Не удалось создать открытку."))
            logger.event("request_failed", product="postcards", error=exc)
            await metric(user_id, FAILED_EVENT, data, group, error=error)
            if (await context.get_data()).get("newyear_session") != session:
                return
            if error in {"moderation", "invalid_image"}:
                await context.update_data(newyear_photos=[], newyear_seen=[])
                await context.set_state(NewYearCardStates.photos)
                buttons = (("Фото загружены", _action("photos", token)), back())
            else:
                await context.set_state(NewYearCardStates.ready)
                buttons = (("Повторить", _action("retry", token)), back())
            await reply(event, notice + " Кредит не списан.", attachments=[navigation(buttons)])
            return
        current = await context.get_data()
        if current.get("newyear_session") == session:
            data = await context.update_data(newyear_result=urls[0], newyear_had_result=True)
            await context.set_state(NewYearCardStates.delivery)
        try:
            await database.record_newyear_card_activity(user_id, data["newyear_template"], group=group)
        except Exception as exc:
            logger.event("request_failed", product="postcards", error=exc)
        if (await context.get_data()).get("newyear_session") != session:
            return
        try:
            await on_generation(user_id)
        except Exception as exc:
            logger.event("request_failed", product="postcards", error=exc)
        await deliver(event, context, data)

    @router.message_created(NewYearCardStates.ready)
    async def collect_newyear_caption(event: MessageCreated, context: MemoryContext):
        user_id = event.get_ids()[1]
        if not _dialog(event) or user_id is None or _from_bot(event):
            return
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            if await context.get_state() != NewYearCardStates.ready:
                return
            text = (getattr(event.message.body, "text", "") or "").strip()
            if not 1 <= len(text) <= MAX_CARD_TEXT_LENGTH:
                await reply(event, f"Напишите поздравление до {MAX_CARD_TEXT_LENGTH} символов или выберите открытку без надписи.")
                return
            data = await context.get_data()
            await generate(event, context, user_id, data, text, repeat=bool(data.get("newyear_had_result")))

    @router.message_callback(F.callback.payload.startswith(ACTION_PAYLOAD))
    async def newyear_action(event: MessageCallback, context: MemoryContext):
        await event.ack(notification="Новогодняя открытка")
        user_id = event.get_ids()[1]
        if not _dialog(event) or user_id is None:
            return
        lock = generation_locks.setdefault(user_id, asyncio.Lock())
        if lock.locked():
            await reply(event, "Действие уже выполняется. Пожалуйста, подождите.")
            return
        async with lock:
            action, _, token = event.callback.payload.removeprefix(ACTION_PAYLOAD).partition(":")
            data = await context.get_data()
            if not token or token != data.get("newyear_action"):
                return
            state = await context.get_state()
            if action == "photos" and state == NewYearCardStates.photos:
                if not data["newyear_photos"]:
                    await reply(event, "Сначала отправьте хотя бы одно фото.")
                    return
                await context.set_state(NewYearCardStates.count)
                await reply(event, f"Сколько разных людей должно быть на открытке? Напишите число от 1 до {MAX_PEOPLE}.")
            elif action == "deliver" and state == NewYearCardStates.delivery:
                await deliver(event, context, data)
            elif ((action in {"generate", "retry"} and state == NewYearCardStates.ready)
                  or (action == "repeat" and state == NewYearCardStates.delivered)):
                text = None if action == "generate" else data.get("newyear_caption")
                await generate(event, context, user_id, data, text, repeat=bool(data.get("newyear_had_result")))
