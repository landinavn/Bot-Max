"""Загрузка в MAX и создание плакатов через OpenAI Images API."""
from media_policy import private_enabled,generation_scope
from safe_logging import get_logger
from private_media import is_private

import asyncio
import base64
import binascii
import logging
import re
import textwrap
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from media_scratch import temporary_media
from urllib.parse import quote, urlsplit
from uuid import uuid4

import aiohttp
import boto3
import httpx
from openai import AsyncOpenAI, APIConnectionError, APIStatusError, APITimeoutError
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    ReadTimeoutError,
)
from botocore.session import Session as BotocoreSession
from maxapi import Bot
from maxapi.enums.upload_type import UploadType
from maxapi.types import AttachmentUpload, InputMedia, InputMediaBuffer, Message
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat

from config import Config
import legacy_media
from legacy_image_storage import enabled as legacy_auth_images, image_key as legacy_image_key
from max_client import create_max_bot, log_max_error
from mother_storyboard import AVATAR_PROMPT as MOTHER_AVATAR_PROMPT, BIRTHDAY_DECOR
from newyear_cards import CardGroup, MAX_REFERENCES, TEXT_ZONE_PERCENT, build_prompt, load_style_reference

MAX_PHOTO_BYTES = 50 * 1024 * 1024
MAX_UPLOAD_BYTES = 1_000_000
OPENAI_BASE_URL = "https://api.openai.com/v1"
logger = get_logger(__name__)

FONT_PATH = Path(__file__).resolve().parent / "font.ttf"
NEWYEAR_FONT_PATH = FONT_PATH.parent / "fonts" / "newyear" / "CormorantGaramond-Light.ttf"
EMOJI_FONT_PATH = Path(__file__).resolve().parent / "NotoColorEmoji.ttf"
MAX_THEME_INFO_LENGTH = 500
from config import FACE_ORIENTATION_REQUIREMENT, POSTCARD_PROMPTS, POSTCARD_TEMPLATES, POSTCARD_REFERENCE_RULES

MAX_CARD_TEXT_LENGTH = 200


def _postcard_font(size: int, *, newyear: bool = False):
    path = NEWYEAR_FONT_PATH if newyear else FONT_PATH
    try:
        return ImageFont.truetype(str(path), size=size)
    except OSError as exc:
        raise GenerationNotConfigured(f"Не удалось загрузить шрифт {path.name} для открытки.") from exc


def add_preview_watermark(image_bytes: bytes) -> bytes:
    """Полупрозрачный PREVIEW по центру; исходные байты не меняются."""
    with Image.open(BytesIO(image_bytes)) as source:
        image = source.convert('RGBA')
    overlay = Image.new('RGBA', image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    size = max(1, int(min(image.width * 0.15, image.height * 0.25)))
    try:
        font = _postcard_font(size)
    except GenerationNotConfigured:
        font = ImageFont.load_default(size=size)
    bbox = draw.textbbox((0, 0), 'PREVIEW', font=font)
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    if width > image.width * 0.9:
        size = max(1, int(size * image.width * 0.9 / width))
        try:
            font = _postcard_font(size)
        except GenerationNotConfigured:
            font = ImageFont.load_default(size=size)
        bbox = draw.textbbox((0, 0), 'PREVIEW', font=font)
        width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    position = ((image.width - width) / 2 - bbox[0], (image.height - height) / 2 - bbox[1])
    draw.text(position, 'PREVIEW', font=font, fill=(255, 255, 255, 110),
              stroke_width=max(1, size // 30), stroke_fill=(0, 0, 0, 65))
    output = BytesIO()
    Image.alpha_composite(image, overlay).save(output, format='PNG')
    return output.getvalue()


def validate_card_text(text: str) -> None:
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_CARD_TEXT_LENGTH:
        raise ValueError(f"Текст открытки должен содержать от 1 до {MAX_CARD_TEXT_LENGTH} символов.")


def _wrap_card_text(text: str, draw, font, max_width: float, *, spaces=None, break_long_words=False) -> str:
    def measure(value):
        return draw.textlength(value.translate(spaces) if spaces else value, font=font)

    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split(" "):
            if break_long_words and measure(word) > max_width:
                if line:
                    lines.append(line)
                line = ""
                for char in word:
                    if line and measure(line + char) > max_width:
                        lines.append(line)
                        line = ""
                    line += char
                continue
            candidate = line + " " + word if line else word
            if line and measure(candidate) > max_width:
                lines.append(line)
                line = word
            else:
                line = candidate
        lines.append(line)
    return "\n".join(lines)


_EMOJI_BASE = (
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF"
    r"\u00A9\u00AE\u203C\u2049\u2122\u2139\u2194-\u2199\u21A9\u21AA"
    r"\u231A\u231B\u2328\u23CF\u23E9-\u23F3\u23F8-\u23FA\u24C2"
    r"\u25AA\u25AB\u25B6\u25C0\u25FB-\u25FE\u2934\u2935\u2B05-\u2B07"
    r"\u2B1B\u2B1C\u2B50\u2B55\u3030\u303D\u3297\u3299]"
)
_EMOJI_COMPONENT = _EMOJI_BASE + r"[\uFE0E\uFE0F]?[\U0001F3FB-\U0001F3FF]?"
_COLOR_EMOJI_RE = re.compile(
    r"[0-9#*]\ufe0f?\u20e3|[\U0001F1E6-\U0001F1FF]{2}|"
    + _EMOJI_COMPONENT + r"(?:\u200D" + _EMOJI_COMPONENT + r")*"
    + r"(?:[\U000E0020-\U000E007E]+\U000E007F)?"
)
_EMOJI_RE = re.compile(
    r"[0-9#*]\ufe0f?\u20e3|" + _EMOJI_BASE + r"|[\u200D\uFE0E\uFE0F\u20E3\U000E0020-\U000E007F]"
)


def _color_emoji_slots(text):
    if not _COLOR_EMOJI_RE.search(text):
        return text, {}
    try:
        # Noto Color Emoji ships a single bitmap strike. Scale the RGBA glyphs for layout.
        font = ImageFont.truetype(str(EMOJI_FONT_PATH), 109)
    except OSError:
        return text, {}
    slots = {}
    glyphs = {}
    slot = 0xF0000
    max_advance = font.getlength("🙂") * 1.5

    def replace(match):
        nonlocal slot
        emoji = match[0]
        if "\ufe0e" in emoji:
            return emoji
        if emoji not in glyphs:
            left, top, right, bottom = font.getbbox(emoji)
            glyph = None
            if right > left and bottom > top and font.getlength(emoji) <= max_advance:
                raster = Image.new("RGBA", (right - left, bottom - top))
                ImageDraw.Draw(raster).text((-left, -top), emoji, font=font, embedded_color=True)
                if box := raster.getbbox():
                    glyph = raster.crop(box)
            glyphs[emoji] = glyph
        if glyphs[emoji] is None:
            return ""
        while chr(slot) in text:
            slot += 1
        key = chr(slot)
        slot += 1
        slots[key] = glyphs[emoji]
        return key

    return _COLOR_EMOJI_RE.sub(replace, text), slots


def _color_emoji_layout(wrapped, draw, font, slots, spaces, spacing, stroke, align):
    lines = wrapped.split("\n")
    display = [line.translate(spaces) for line in lines]
    widths = [draw.textlength(line, font=font) for line in display]
    line_step = sum(font.getmetrics()) + spacing
    icon_size = max(1, round(font.size * 0.94))
    offset_y = (font.getbbox("A", anchor="ls")[1] - icon_size) / 2
    widest = max(widths)
    boxes, text_runs, icons = [], [], []
    for row, (line, visible, width) in enumerate(zip(lines, display, widths)):
        x = (widest - width) / 2 if align == "center" else 0
        baseline = row * line_step
        boxes.append(draw.textbbox((x, baseline), visible, font=font, anchor="ls", stroke_width=stroke))
        text_runs.append((x, baseline, visible))
        for index, char in enumerate(line):
            if char in slots:
                icon_x = x + draw.textlength(visible[:index], font=font) + (font.size - icon_size) / 2
                icon_y = baseline + offset_y
                icons.append((icon_x, icon_y, slots[char], icon_size))
                boxes.append((icon_x, icon_y, icon_x + icon_size, icon_y + icon_size))
    return (min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes)), text_runs, icons


def add_text_to_image(image_bytes: bytes, text: str, mode: str | None = None) -> bytes:
    """Наложить текст; при ошибке эмодзи повторить отрисовку без них."""
    validate_card_text(text)
    try:
        return _render_card_text(image_bytes, text, mode)
    except (UnicodeError, OSError, ValueError):
        clean_text = _EMOJI_RE.sub("", text)
        if clean_text == text:
            raise
        logger.warning("Шрифт не смог отрисовать эмодзи; повторяю наложение без эмодзи.")
        # Новая отрисовка начинается с исходника, без следов неудачной попытки.
        return _render_card_text(image_bytes, clean_text, mode)


def _render_card_text(image_bytes: bytes, text: str, mode: str | None) -> bytes:
    with Image.open(BytesIO(image_bytes)) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
    builder = mode == "postcard_builder"
    long_text = builder and len(text) > 40
    if long_text:
        image = image.convert("RGBA")
        gradient = Image.new("RGBA", image.size)
        gd = ImageDraw.Draw(gradient)
        start = image.height * 2 // 3
        for y in range(start, image.height):
            alpha = round(190 * (y - start) / max(1, image.height - start - 1))
            gd.line((0, y, image.width, y), fill=(0, 0, 0, alpha))
        image = Image.alpha_composite(image, gradient).convert("RGB")
    text, emoji_slots = _color_emoji_slots(text)
    if not text.strip():
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()
    width, height = image.size
    modern = mode == "mode_modern_card"
    newyear = mode == "newyear_card"
    draw = ImageDraw.Draw(image, "RGBA" if newyear else None)
    if modern:
        # Короткие строки как в скрапбукинге, включая очень длинные слова.
        text = "\n".join(
            "\n".join(textwrap.wrap(paragraph, width=28, break_long_words=True,
                                   break_on_hyphens=False, replace_whitespace=False))
            if paragraph else "" for paragraph in text.split("\n")
        )
    max_width = width * (0.37 if modern else 0.9)
    max_height = height * (0.7 if modern else 0.2)
    if builder:
        max_height = height * (0.28 if long_text else 0.2)
    if newyear:
        zone_top = height - height * TEXT_ZONE_PERCENT // 100
        text_bottom = height - max(1, round(height * 0.025))
        max_height = text_bottom - zone_top
    align = "left" if modern else "center"
    low, high = 1, max(1, height // (24 if modern else 15))
    if long_text:
        high = max(1, round(high * 0.87))
    probe = _postcard_font(high, newyear=newyear)
    missing = probe.getmask("\U0010FFFF")
    for char in text:
        if _EMOJI_RE.fullmatch(char) and char not in "\u200d\ufe0e\ufe0f":
            glyph = probe.getmask(char)
            if glyph.size == missing.size and bytes(glyph) == bytes(missing):
                # FreeType часто рисует пустой квадрат вместо исключения.
                raise UnicodeError("Шрифт не поддерживает эмодзи.")
    fitted = None
    spaces = {ord(key): "\u2003" for key in emoji_slots}
    while low <= high:
        size = (low + high) // 2
        font = _postcard_font(size, newyear=newyear)
        stroke = (max(1, round(width * 3 / 1024)) if builder else
                  0 if newyear else max(1, size // 25))
        shadow = min(2, max(1, size // 36)) if newyear else 0
        spacing = max(1, size // (3 if modern else 5))
        wrapped = _wrap_card_text(text, draw, font, max_width - 2 * stroke - shadow,
                                  spaces=spaces, break_long_words=newyear or builder)
        if emoji_slots:
            box, text_runs, icons = _color_emoji_layout(wrapped, draw, font, emoji_slots, spaces, spacing, stroke, align)
        else:
            box = draw.multiline_textbbox((0, 0), wrapped, font=font, spacing=spacing,
                                          stroke_width=stroke, align=align)
            text_runs, icons = (), ()
        if box[2] + shadow - box[0] <= max_width and box[3] + shadow - box[1] <= max_height:
            fitted = (font, stroke, shadow, spacing, wrapped, box, text_runs, icons)
            low = size + 1
        else:
            high = size - 1
    if fitted is None:
        raise ImageGenerationError("Размер открытки слишком мал для поздравления.")
    font, stroke, shadow, spacing, wrapped, (left, top, right, bottom), text_runs, icons = fitted
    x = width * 0.05 - left if modern else (width - (right + shadow - left)) / 2 - left
    if newyear:
        y = text_bottom - bottom - shadow
        layers = ((shadow, dict(fill=(36, 24, 14, 180))), (0, dict(fill="#E8C77A")))
    else:
        text_center = 0.5 if modern else (0.83 if long_text else 0.89)
        y = height * text_center - (bottom - top) / 2 - top
        region = ((int(width * 0.05), int(height * 0.15), max(1, int(width * 0.42)), max(1, int(height * 0.85)))
                  if modern else (0, int(height * 0.78), width, height))
        brightness = ImageStat.Stat(image.crop(region).convert("L")).mean[0]
        light_background = brightness >= 150
        layers = ((0, dict(fill="#FFFFFF" if builder else "#2C3E50" if light_background else "#FFFFFF",
                           stroke_width=stroke, stroke_fill="black" if builder else "white" if light_background else "black")),)
    for offset, style in layers:
        if emoji_slots:
            for line_x, baseline, line in text_runs:
                draw.text((round(x + line_x + offset), round(y + baseline + offset)),
                          line, font=font, anchor="ls", **style)
        else:
            draw.multiline_text((round(x + offset), round(y + offset)), wrapped,
                                font=font, align=align, spacing=spacing, **style)
    if emoji_slots:
        for icon_x, icon_y, glyph, size in icons:
            icon = ImageOps.contain(glyph, (size, size), Image.Resampling.LANCZOS)
            position = (round(x + icon_x + (size - icon.width) / 2),
                        round(y + icon_y + (size - icon.height) / 2))
            image.paste(icon, position, icon)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


async def upload_photo(file_bytes: bytes) -> str:
    """Загрузить фото в MAX и вернуть token для payload вложения image.

    Токен бота загружается из MAX_BOT_TOKEN через Config.from_env().
    maxapi получает URL загрузки, отправляет байты и извлекает media token.
    Ошибки MAX API передаются вызывающему коду; HTTP-сессия закрывается всегда.
    """
    if not isinstance(file_bytes, bytes):
        raise TypeError("file_bytes должен быть bytes.")
    if not file_bytes:
        raise ValueError("Фото не должно быть пустым.")

    config = Config.from_env()
    async with create_max_bot(config.token, auto_requests=False) as bot:
        try:
            logger.info("Запрос MAX API: загрузка фото (%d байт).", len(file_bytes))
            attachment = await bot.upload_media(
                InputMediaBuffer(
                    buffer=file_bytes,
                    filename="photo",
                    type=UploadType.IMAGE,
                )
            )
            token = attachment.payload.token
            if not token.strip():
                raise RuntimeError("MAX вернул пустой media token.")
            return token
        except Exception as exc:
            await log_max_error(exc, logger)
            raise


class GenerationNotConfigured(RuntimeError):
    """Не заданы ключ или модель генерации изображений."""


class ImageGenerationError(RuntimeError):
    """Ошибка загрузки исходного фото или API генерации."""

    def __init__(self, message, *, category=None):
        super().__init__(message)
        self.generation_category = category


class ImageModerationError(ImageGenerationError):
    """Сервис отклонил сцену; повторять тот же запрос автоматически не следует."""


class GenerationTimeoutError(ImageGenerationError):
    """API или хранилище не ответило за отведённое время."""


class UnsupportedPhotoFormatError(ImageGenerationError):
    """Фото имеет неподдерживаемый формат или не может быть прочитано."""


class GenerationLimitError(ImageGenerationError):
    """Достигнута квота или ограничена частота запросов API."""

    def __init__(self, *, quota_exhausted: bool = False, retry_after: int | None = None):
        self.quota_exhausted = quota_exhausted
        self.retry_after = retry_after
        super().__init__(
            "Лимит генераций исчерпан." if quota_exhausted
            else "Превышен лимит запросов генерации."
        )


def _raise_api_error(response: httpx.Response) -> None:
    """Classify the response in memory; log only an allowed HTTP status."""
    body = response.text
    logger.event('api_error', level=logging.ERROR, product='image', http_status=response.status_code)
    code = ""
    try:
        payload = response.json()
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            raw_code = payload["error"].get("code")
            code = raw_code if isinstance(raw_code, str) else ""
    except ValueError:
        pass
    if code == 'moderation_blocked' or (response.status_code == 400 and 'safety_violations' in body.lower()):
        raise ImageModerationError('Сервис генерации отклонил содержание кадра.')
    billing_codes = {"billing_hard_limit_reached", "billing_limit_reached", "insufficient_funds",
                     "insufficient_balance", "credits_exhausted"}
    quota_codes = {"insufficient_quota", "quota_exceeded", "usage_limit_reached"}
    if response.status_code == 429:
        if code in billing_codes:
            category = "provider_billing"
        elif code in quota_codes:
            category = "provider_quota"
        elif code in {"rate_limit_exceeded", "rate_limit_reached", "too_many_requests"}:
            category = "provider_rate_confirmed"
        else:
            category = "provider_limit"
        retry_after = response.headers.get("Retry-After", "")
        seconds = int(retry_after) if retry_after.isdigit() and len(retry_after) <= 6 else None
        failure = GenerationLimitError(quota_exhausted=code in billing_codes | quota_codes, retry_after=seconds)
        failure.generation_category = category
        raise failure
    if response.status_code in {400, 415, 422} and code in {
        "invalid_image", "invalid_image_format", "unsupported_image_format", "image_parse_error",
    }:
        raise UnsupportedPhotoFormatError("Фото не удалось прочитать. Используйте PNG, JPEG или WebP.")
    if response.status_code == 415:
        raise UnsupportedPhotoFormatError("Формат фото не поддерживается API.")
    raise ImageGenerationError(f"API генерации вернул ошибку HTTP {response.status_code}.", category='provider_http')


def postcard_correction_payload(text):
    validate_card_text(text)
    instruction = (
        "Ты профессиональный корректор. Исправь орфографические и грамматические "
        "ошибки в следующем тексте для открытки, но сохрани смысл и имена. "
        "Сохрани все эмодзи и переносы строк. "
        "Верни ТОЛЬКО исправленный текст без кавычек и комментариев:"
    )
    return {"model": "gpt-4o-mini", "temperature": 0, "messages": [
        {"role": "system", "content": instruction},
        {"role": "user", "content": text},
    ]}


def image_edit_payload(model, quality, prompt, size):
    return {"model": model, "quality": quality, "prompt": prompt, "size": size}


async def fix_text_with_ai(text: str, *, config: Config | None = None, authorize=None) -> str:
    """Исправить поздравление через тот же OpenAI endpoint и прокси, что и фото."""
    payload = postcard_correction_payload(text)
    config = config or Config.from_env()
    if not config.image_api_key:
        raise GenerationNotConfigured("Не задан IMAGE_API_KEY для коррекции текста.")
    try:
        async with httpx.AsyncClient(
            proxy=config.openai_proxy_url, timeout=60, trust_env=False, follow_redirects=False,
        ) as http_client:
            async with AsyncOpenAI(
                api_key=config.image_api_key, base_url=OPENAI_BASE_URL,
                http_client=http_client, max_retries=0,
            ) as client:
                if authorize is not None and not await authorize():
                    raise ImageGenerationError('Разрешение на коррекцию больше не действует.')
                result = await client.chat.completions.create(
                    **payload,
                )
    except APIStatusError as exc:
        logger.event('api_error', level=logging.ERROR, product='image', http_status=exc.status_code, error=exc)
        _raise_api_error(exc.response)
    except APITimeoutError as exc:
        raise GenerationTimeoutError("OpenAI не успел исправить текст.") from exc
    except APIConnectionError as exc:
        logger.event('request_failed', level=logging.ERROR, product='image', error=exc)
        raise ImageGenerationError("Не удалось подключиться к OpenAI для коррекции текста.") from exc
    if not result.choices or result.choices[0].finish_reason != "stop":
        raise ImageGenerationError("OpenAI не вернул полное исправленное поздравление.")
    fixed_text = result.choices[0].message.content
    try:
        validate_card_text(fixed_text)
    except ValueError as exc:
        raise ImageGenerationError("OpenAI вернул некорректный текст поздравления.") from exc
    return fixed_text.strip()


async def _download_photo(session: aiohttp.ClientSession, photo_url: str, *, allow_redirects=True) -> bytes:
    if is_private(photo_url):
        from private_media import read_bytes
        return (await read_bytes(photo_url, limit=MAX_PHOTO_BYTES))[0]
    if legacy_media.is_bucket_url(photo_url):
        return await legacy_media.read_image(photo_url, MAX_PHOTO_BYTES)
    logger.info("HTTP GET: загрузка изображения.")
    options = {} if allow_redirects else {'allow_redirects': False}
    async with session.get(photo_url, timeout=aiohttp.ClientTimeout(total=60), **options) as response:
        if response.status != 200:
            raise ImageGenerationError(f"Не удалось скачать фото: HTTP {response.status}.")
        data = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            data.extend(chunk)
            if len(data) >= MAX_PHOTO_BYTES:
                raise ImageGenerationError("Фото должно быть меньше 50 МБ.")
    if not data:
        raise ImageGenerationError("Получено пустое фото.")
    return bytes(data)


def _photo_format(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "photo.png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "photo.jpg", "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "photo.webp", "image/webp"
    raise UnsupportedPhotoFormatError("Фото должно быть в формате PNG, JPEG или WebP.")


def _validate_inputs(photo_url: str, sphere: str) -> None:
    if not isinstance(photo_url, str):
        raise TypeError("photo_url должен быть строкой.")
    parsed = urlsplit(photo_url)
    if not is_private(photo_url) and (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password):
        raise ValueError("photo_url должен быть HTTPS URL без учётных данных.")
    if not isinstance(sphere, str) or not 1 <= len(sphere.strip()) <= 200:
        raise ValueError("Описание мечты должно содержать от 1 до 200 символов.")


async def count_people_in_photo(image_url: str) -> int:
    """Посчитать людей через vision gpt-4o-mini; неопределённый результат — 0."""
    try:
        _validate_inputs(image_url, 'Подсчёт людей')
        config = Config.from_env()
        from private_media import generation_policy
        generation_policy(config,image_url)
        if not config.image_api_key:
            logger.warning('Подсчёт людей недоступен: не задан IMAGE_API_KEY. Возвращаю 0.')
            return 0
        async with httpx.AsyncClient(
            proxy=config.openai_proxy_url, timeout=60, trust_env=False, follow_redirects=False,
        ) as http_client:
            async with AsyncOpenAI(api_key=config.image_api_key, base_url=OPENAI_BASE_URL,
                                   http_client=http_client, max_retries=0) as client:
                vision_input = image_url
                if is_private(image_url):
                    from private_media import read_bytes
                    raw, mime = await read_bytes(image_url, limit=MAX_PHOTO_BYTES)
                    vision_input = 'data:'+mime+';base64,'+base64.b64encode(raw).decode('ascii')
                elif legacy_media.is_bucket_url(image_url):
                    raw = await legacy_media.read_image(image_url, MAX_PHOTO_BYTES)
                    _, mime = _photo_format(raw)
                    vision_input = 'data:'+mime+';base64,'+base64.b64encode(raw).decode('ascii')
                result = await client.chat.completions.create(model='gpt-4o-mini', temperature=0, max_tokens=10,
                    messages=[{'role': 'user', 'content': [
                        {'type': 'text', 'text': "Count the number of people in this image. Return ONLY the number, nothing else. If you can't count, return 0."},
                        {'type': 'image_url', 'image_url': {'url': vision_input, 'detail': 'auto'}},
                    ]}])
        if result.choices and result.choices[0].finish_reason == 'stop':
            text = result.choices[0].message.content
            if isinstance(text, str) and re.fullmatch(r'[0-9]+', text.strip()):
                return int(text.strip())
        logger.warning('OpenAI не вернул корректное число людей. Возвращаю 0.')
    except Exception as exc:
        logger.warning('Не удалось подсчитать людей (%s). Возвращаю 0.', type(exc).__name__)
    return 0


@asynccontextmanager
async def _image_api_client(config: Config):
    """Одинаковые прокси и таймаут для карт, открыток и каждого кадра фотосессии."""
    logger.info(
        "OpenAI Images: прокси %s, таймаут 300.0 с",
        "настроен" if config.openai_proxy_url else "не задан",
    )
    async with httpx.AsyncClient(
        proxy=config.openai_proxy_url, timeout=300.0, trust_env=False, follow_redirects=False,
    ) as http_client:
        async with AsyncOpenAI(
            api_key=config.image_api_key, base_url=OPENAI_BASE_URL,
            http_client=http_client, max_retries=0,
        ) as client:
            yield client


def _photosession_style_references(style_reference_url=None, style_reference_urls=None):
    if style_reference_url is not None and style_reference_urls is not None:
        raise ValueError('Укажите один способ передачи образцов стиля.')
    if style_reference_urls is not None:
        if not isinstance(style_reference_urls, (list, tuple)) or not 1 <= len(style_reference_urls) <= 2:
            raise ValueError('Нужны один или два предыдущих кадра.')
        references = tuple(style_reference_urls)
    else:
        references = (style_reference_url,) if style_reference_url is not None else ()
    for url in references:
        _validate_inputs(url, 'Фотосессия')
    return references


def _prepare_newyear_reference(data: bytes) -> bytes:
    _photo_format(data)
    try:
        with Image.open(BytesIO(data)) as source:
            if source.width * source.height > 25_000_000:
                raise UnsupportedPhotoFormatError("Фото слишком большое. Уменьшите его и отправьте заново.")
            image = ImageOps.exif_transpose(source)
            image.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
            with BytesIO() as output:
                image.convert("RGB").save(output, format="JPEG", quality=94)
                return output.getvalue()
    except (OSError, Image.DecompressionBombError) as exc:
        raise UnsupportedPhotoFormatError("Фото повреждено или слишком большое.") from exc


def _validate_newyear_style_reference(data: bytes) -> None:
    _photo_format(data)
    try:
        with Image.open(BytesIO(data)) as source:
            if source.width * source.height > 25_000_000:
                raise UnsupportedPhotoFormatError("Референс слишком большой.")
            source.verify()
    except (OSError, Image.DecompressionBombError) as exc:
        raise UnsupportedPhotoFormatError("Референс повреждён или слишком большой.") from exc


def _crop_newyear_card(data: bytes) -> bytes:
    with Image.open(BytesIO(data)) as source:
        width, height = source.size
        units = min(width // 3, height // 4)
        if units == 0:
            raise ImageGenerationError("Изображение слишком маленькое для открытки.")
        image = ImageOps.fit(source.convert("RGB"), (3 * units, 4 * units), method=Image.Resampling.LANCZOS)
        with BytesIO() as output:
            image.save(output, format="PNG")
            return output.getvalue()


def vision_board_prompt(sphere: str) -> str:
    return (
        "Create a realistic photographic vision board collage showing the person "
        "from the reference photo living their described dream.\n\n"

        "IDENTITY — HIGHEST PRIORITY:\n"
        "Use the uploaded person's photo as the identity reference. "
        "Preserve their individual facial proportions, face shape, nose, eyes, "
        "lips, jawline, skin tone, age, hair color, and hairstyle. "
        "Keep the original head angle and natural expression whenever possible. "
        "Do not replace their face with a similar-looking person or an idealized model. "
        "Do not beautify, reshape, smooth, or stylize their facial features. "
        "Adapt the scene and camera angle to the reference face, rather than "
        "changing the face to fit the scene. "
        "If a separate collage example is provided, use it only for layout and visual style, "
        "never as a source of facial identity.\n\n"

        "COLLAGE LAYOUT:\n"
        "Create one cohesive vertical collage with a large central photograph "
        "occupying approximately 60% of the composition. "
        "In this main photograph, show the person naturally participating in their dream, "
        "with their face clearly visible and large enough to recognize. "
        "Surround the main photograph with 5–7 smaller photographic panels "
        "showing relevant locations, objects, close-up details, and atmospheric moments "
        "from the same dream. "
        "Separate the panels with thin white borders and slightly angled edges, "
        "like an elegant editorial photo collage. "
        "Keep borders away from the person's face. "
        "Supporting panels should mainly show scenery and details, "
        "rather than repeating the person's portrait.\n\n"

        "PHOTOGRAPHIC REALISM:\n"
        "Every panel must look like a genuine camera photograph. "
        "Use believable lighting, natural skin texture, realistic materials, "
        "accurate reflections, and photographic depth of field. "
        "Make the composition vivid, inspiring, and visually rich, "
        "with harmonious colors and flattering natural light. "
        "Avoid illustration, painting, cartoon style, CGI, plastic skin, "
        "excessive retouching, and artificial HDR effects. "
        "Maintain correct anatomy, natural hands, and realistic body proportions.\n\n"

        "FOLLOW THE DREAM:\n"
        "Accurately represent the user's specific setting, activities, objects, "
        "colors, and other requested details. "
        "Choose supporting panels that reinforce this particular dream. "
        "Do not automatically add cars, yachts, or luxury accessories "
        "unless they are relevant to the description.\n\n"

        "NO TEXT:\n"
        "Do not add titles, captions, motivational quotes, letters, typography, "
        "watermarks, or decorative text. "
        "The result must be a photographic collage, not an advertising poster.\n\n"

        f"User's dream description: {sphere.strip()}"
    )


async def _generate_image_bytes(
    photo_url: str | None, sphere: str, config: Config, count: int = 1, *, prompt_override: str | None = None,
    style_reference_url: str | None = None, style_reference_urls: tuple[str, ...] | None = None,
    image_size: str = '1024x1536', identity_reference_urls: tuple[str, ...] | None = None,
    local_style_reference: bytes | None = None,
    identity_images: tuple[bytes, ...] | None = None,
    authorize=None,
) -> list[bytes]:
    from private_media import generation_policy
    generation_policy(config, photo_url, style_reference_url, *(style_reference_urls or ()),
                      *(identity_reference_urls or ()))
    if image_size not in ('1024x1536', '1536x1024'):
        raise ValueError('Неподдерживаемый формат кадра.')
    if not config.image_api_key or not config.image_model:
        raise GenerationNotConfigured("Задайте IMAGE_API_KEY и IMAGE_MODEL.")
    prompt = vision_board_prompt(sphere)
    if prompt_override is not None:
        prompt = prompt_override
    references = _photosession_style_references(style_reference_url, style_reference_urls)
    if identity_images is not None and (
        photo_url is not None or identity_reference_urls is not None or references
        or not 1 <= len(identity_images) <= MAX_REFERENCES
    ):
        raise ValueError('Укажите от 1 до 6 фотографий из одного источника.')
    try:
        image_input = None
        if identity_images is not None:
            image_input = []
            for index, data in enumerate(identity_images, start=1):
                prepared = await asyncio.to_thread(_prepare_newyear_reference, data)
                image_input.append((f'identity-{index}.jpg', prepared, 'image/jpeg'))
            if local_style_reference is not None:
                filename, mime = _photo_format(local_style_reference)
                image_input.append(('christmas-style-' + filename, local_style_reference, mime))
        elif photo_url is not None:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
                if identity_reference_urls is not None:
                    image_input = []
                    for index, url in enumerate((photo_url, *identity_reference_urls), start=1):
                        data = await _download_photo(session, url)
                        prepared = await asyncio.to_thread(_prepare_newyear_reference, data)
                        image_input.append((f"identity-{index}.jpg", prepared, "image/jpeg"))
                    if local_style_reference is not None:
                        filename, mime = _photo_format(local_style_reference)
                        extension = filename.rsplit(".", 1)[1]
                        image_input.append((f"christmas-style.{extension}", local_style_reference, mime))
                else:
                    photo_bytes = await _download_photo(session, photo_url)
                    filename, mime_type = _photo_format(photo_bytes)
                    image_input = (filename, photo_bytes, mime_type)
                    if references:
                        style_files = []
                        for index, url in enumerate(references):
                            style_bytes = await _download_photo(session, url)
                            style_name, style_mime = _photo_format(style_bytes)
                            style_files.append((f'style-{index}-' + style_name, style_bytes, style_mime))
                        image_input = [image_input, *style_files]
        logger.info("HTTP POST OpenAI Images API: генерация %d изображений.", count)
        logger.info(
            "Отправляю запрос с моделью: %s, качество: %s",
            config.image_model, config.image_quality,
        )
        logger.info("Эндпоинт API: %s/images/edits, quality: %s", OPENAI_BASE_URL, config.image_quality)
        async with _image_api_client(config) as client:
            if authorize is not None and not await authorize():
                raise ImageGenerationError('Разрешение на генерацию больше не действует.')
            if image_input is None:
                raw = await client.images.with_raw_response.generate(
                    model=config.image_model, quality=config.image_quality,
                    prompt=prompt, size=image_size,
                )
            else:
                raw = await client.images.with_raw_response.edit(
                    **image_edit_payload(config.image_model, config.image_quality, prompt, image_size),
                    image=image_input,
                )
            response = raw.http_response
            if response.status_code != 200:
                _raise_api_error(response)
            try:
                payload = response.json()
            except ValueError as exc:
                logger.event('invalid_response', level=logging.ERROR, product='image', http_status=response.status_code)
                raise ImageGenerationError("OpenAI вернул некорректный JSON.", category='response_invalid') from exc
    except APIStatusError as exc:
        _raise_api_error(exc.response)
    except (asyncio.TimeoutError, APITimeoutError) as exc:
        logger.event('request_failed', level=logging.ERROR, product='image', error=exc)
        raise GenerationTimeoutError("Превышено время ожидания ответа API.") from exc
    except (aiohttp.ClientError, APIConnectionError) as exc:
        logger.event('request_failed', level=logging.ERROR, product='image', error=exc)
        raise ImageGenerationError("Не удалось подтвердить ответ API.", category='transport_failure') from exc
    except ImageGenerationError:
        # HTTP-ответ уже записан в _raise_api_error; сохранить тип ошибки.
        raise
    except Exception as exc:
        logger.event('request_failed', level=logging.ERROR, product='image', error=exc)
        raise ImageGenerationError("Не удалось подтвердить результат API.") from exc

    try:
        items = payload["data"]
        if not isinstance(items, list) or len(items) != count:
            raise ValueError("Unexpected number of images")
        images = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Invalid image response")
            if "b64_json" in item:
                encoded = item["b64_json"]
                if not isinstance(encoded, str):
                    raise ValueError("Invalid base64 type")
                image_bytes = base64.b64decode(encoded, validate=True)
            else:
                from service_recovery import generation_approved
                if authorize is not None or generation_approved():
                    raise ValueError("Reviewed postcard route requires inline image bytes")
                image_url = item["url"]
                if not isinstance(image_url, str):
                    raise ValueError("Invalid image URL")
                parsed = urlsplit(image_url)
                if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError("Invalid image URL")
                try:
                    # Отдельная сессия без ключа API: ссылка может вести на CDN.
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
                        image_bytes = await _download_photo(session, image_url)
                except asyncio.TimeoutError as exc:
                    raise GenerationTimeoutError("Превышено время скачивания результата API.") from exc
                except aiohttp.ClientError as exc:
                    raise ImageGenerationError("Не удалось скачать результат API.") from exc
            if not image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("Invalid PNG response")
            images.append(image_bytes)
    except (KeyError, IndexError, TypeError, ValueError, binascii.Error) as exc:
        raise ImageGenerationError("В ответе OpenAI нет корректного PNG-изображения.", category='response_invalid') from exc
    return images


def _storage_client(config: Config, *, private_only: bool = False):
    """Подготовка хранилища до платного запроса генерации."""
    from private_media import generation_policy
    generation_policy(config)
    if private_enabled(config):
        from private_media import current_access, PrivateMedia
        current_access()
        private=PrivateMedia(config)
        try: private.preflight()
        finally: private.close()
        if private_only:
            return None
    if not config.storage_bucket:
        raise GenerationNotConfigured("Задайте STORAGE_BUCKET.")
    if not config.storage_access_key_id or not config.storage_secret_access_key:
        raise GenerationNotConfigured("Задайте STORAGE_ACCESS_KEY_ID и STORAGE_SECRET_ACCESS_KEY.")
    for url in (config.storage_endpoint_url, config.storage_public_base_url):
        if url:
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https" or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
            ):
                raise GenerationNotConfigured("Адрес хранилища/CDN должен быть HTTPS URL без секретов.")
    if legacy_media.active():
        return legacy_media.signed_legacy_sdk(config)
    # Явные ключи Yandex не зависят от AWS_PROFILE облачного окружения.
    botocore_session = BotocoreSession()
    botocore_session.get_component("config_store").set_config_variable("profile", None)
    session = boto3.Session(
        aws_access_key_id=config.storage_access_key_id,
        aws_secret_access_key=config.storage_secret_access_key,
        region_name=config.storage_region,
        botocore_session=botocore_session,
    )
    return session.client("s3", endpoint_url=config.storage_endpoint_url)


def _store_image(client, config: Config, image_path: Path) -> str:
    from private_media import generation_policy
    generation_policy(config)
    if private_enabled(config):
        from private_media import store_path
        from postcard_recovery import storage_access, storage_operation

        operation = storage_operation()
        if operation is not None:
            from private_media import PrivateMedia, media_limit

            if not 0 < image_path.stat().st_size <= media_limit('image/png'):
                raise ImageGenerationError('Размер открытки превышает лимит.', category='result_storage')
            service = PrivateMedia(config)
            try:
                return service.put(image_path.read_bytes(), 'image/png', storage_access(),
                                   operation_id=operation, mark_order=False)
            finally:
                service.close()
        return store_path(config,image_path,'image/png',purpose='image-output')
    from photo_slot_recovery import current_key
    key = current_key() or f"vision-boards/{uuid4().hex}.png"
    logger.info("Запрос Yandex Object Storage: сохранение изображения (%d байт).", image_path.stat().st_size)
    with image_path.open("rb") as image_file:
        if legacy_media.active():
            legacy_media.put_owned(client, config, key, body=image_file, mime='image/png',
                                   size=image_path.stat().st_size)
            return legacy_media.locator(config, key)
        client.put_object(
            Bucket=config.storage_bucket, Key=key, Body=image_file, ContentType="image/png"
        )
    public_base = (
        config.storage_public_base_url
        or f"https://storage.yandexcloud.net/{quote(config.storage_bucket, safe='')}"
    )
    return f"{public_base.rstrip('/')}/{key}"


async def _generate_and_store(
    photo_url: str, sphere: str, count: int = 1, *, prompt_override: str | None = None,
    postcard_text: str | None = None, postcard_mode: str | None = None, preview_watermark: bool = False,
    style_reference_url: str | None = None, style_reference_urls: tuple[str, ...] | None = None,
    image_size: str | None = None, identity_reference_urls: tuple[str, ...] | None = None,
    local_style_reference: bytes | None = None, crop_newyear: bool = False,
    seasonal_template: str | None = None,
) -> list[str]:
    if photo_url is None:
        if postcard_mode != "postcard_builder" or not prompt_override:
            raise ValueError("Random images are supported only by the postcard builder")
    else:
        _validate_inputs(photo_url, sphere if prompt_override is None else "Открытка")
    for url in identity_reference_urls or ():
        _validate_inputs(url, "Открытка")
    _photosession_style_references(style_reference_url, style_reference_urls)
    if image_size is not None and image_size not in ('1024x1536', '1536x1024'):
        raise ValueError('Неподдерживаемый формат кадра.')
    config = Config.from_env()
    if not config.image_api_key or not config.image_model:
        raise GenerationNotConfigured("Задайте IMAGE_API_KEY и IMAGE_MODEL.")
    if postcard_text is not None:
        validate_card_text(postcard_text)
        # Проверить наличие шрифта до платного запроса к модели.
        await asyncio.to_thread(_postcard_font, 16)
    client = None
    try:
        from service_recovery import generation_approved
        if private_enabled(config) and (postcard_mode == "newyear_card" or generation_approved()):
            await asyncio.to_thread(_storage_client, config, private_only=True)
        else:
            client = await asyncio.to_thread(_storage_client, config)
        kwargs = {"prompt_override": prompt_override} if prompt_override is not None else {}
        if style_reference_url is not None:
            kwargs['style_reference_url'] = style_reference_url
        if style_reference_urls is not None:
            kwargs['style_reference_urls'] = tuple(style_reference_urls)
        if image_size is not None:
            kwargs['image_size'] = image_size
        if identity_reference_urls is not None:
            kwargs['identity_reference_urls'] = identity_reference_urls
            kwargs['local_style_reference'] = local_style_reference
        images = await _generate_image_bytes(photo_url, sphere, config, count=count, **kwargs)
        result_urls = []
        for image_bytes in images:
            if postcard_mode == "newyear_card" or crop_newyear:
                image_bytes = await asyncio.to_thread(_crop_newyear_card, image_bytes)
            if seasonal_template is not None:
                image_bytes = await asyncio.to_thread(_render_seasonal_postcard, image_bytes, postcard_text,
                                                      seasonal_template)
            elif postcard_text is not None:
                image_bytes = await asyncio.to_thread(add_text_to_image, image_bytes, postcard_text, mode=postcard_mode)
            if preview_watermark:
                image_bytes = await asyncio.to_thread(add_preview_watermark, image_bytes)
            with temporary_media(prefix="botmax-images-") as directory:
                image_path = Path(directory) / "generated.png"
                await asyncio.to_thread(image_path.write_bytes, image_bytes)
                result_url = await asyncio.to_thread(_store_image, client, config, image_path)
            if not is_private(result_url) and urlsplit(result_url).scheme != "https":
                raise ImageGenerationError("Хранилище вернуло ссылку без HTTPS.")
            if not legacy_media.active() and legacy_auth_images() and not is_private(result_url):
                key = legacy_image_key(config, result_url)
                if key is not None:
                    metadata = await asyncio.to_thread(client.head_object, Bucket=config.storage_bucket, Key=key)
                    if (metadata.get('ContentLength') != len(image_bytes)
                            or metadata.get('ContentType') != 'image/png'):
                        raise ImageGenerationError('Не удалось подтвердить сохранение изображения.')
            result_urls.append(result_url)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                for result_url in result_urls:
                    if is_private(result_url):
                        from private_media import PrivateMedia, current_access
                        access = current_access()
                        service = PrivateMedia(config)
                        try: await asyncio.to_thread(service.stat, result_url, access)
                        finally: await asyncio.to_thread(service.close)
                        continue
                    if legacy_media.is_bucket_url(result_url) or (legacy_auth_images() and legacy_image_key(config, result_url) is not None):
                        continue  # Checked through the writer's authenticated S3 connection above.
                    logger.info("HTTP HEAD: проверка публичной ссылки изображения.")
                    async with session.head(result_url) as response:
                        if response.status != 200:
                            raise ImageGenerationError(
                                "Плакат сохранён, но публичная ссылка недоступна. "
                                "Проверьте публичное чтение объектов в бакете/CDN."
                            )
        except asyncio.TimeoutError as exc:
            raise GenerationTimeoutError("Хранилище не ответило вовремя.") from exc
        except aiohttp.ClientError as exc:
            raise ImageGenerationError("Не удалось проверить публичную ссылку плаката.") from exc
        return result_urls
    except (ConnectTimeoutError, ReadTimeoutError) as exc:
        raise GenerationTimeoutError("Хранилище не ответило вовремя.") from exc
    except (BotoCoreError, ClientError) as exc:
        raise ImageGenerationError("Не удалось подключиться к хранилищу или сохранить плакат.",
                                   category='result_storage') from exc
    finally:
        if client is not None:
            await asyncio.to_thread(client.close)


@generation_scope('vision_board')
async def generate_vision_board(photo_url: str, sphere: str) -> str:
    """Создать плакат через OpenAI и вернуть постоянный публичный HTTPS URL.

    Входное фото скачивается по HTTPS и передаётся в OpenAI Images API вместе
    с описанием мечты в промпте. Результат из b64_json или url сохраняется
    во временный файл и загружается в Yandex Object Storage; файл удаляется
    после загрузки или ошибки. Бакет должен разрешать публичное чтение объектов.
    Для собственного CDN можно задать STORAGE_PUBLIC_BASE_URL.
    Генерация не повторяется автоматически, чтобы не создавать дубликаты.
    """
    return (await _generate_and_store(photo_url, sphere))[0]


@generation_scope('vision_board')
async def generate_vision_boards(photo_url: str, sphere: str) -> list[str]:
    """Получить одно изображение (n=1), сохранив интерфейс списка URL."""
    return await _generate_and_store(photo_url, sphere, count=1)


def postcard_prompt(mode, theme_info=None):
    base_prompt = POSTCARD_PROMPTS[mode]
    if mode in {'mode_teacher', 'mode_coach'}:
        if not isinstance(theme_info, str) or not theme_info.strip() or len(theme_info) > MAX_THEME_INFO_LENGTH:
            raise ValueError(f'Напишите имя и предмет или спорт — от 1 до {MAX_THEME_INFO_LENGTH} символов.')
        base_prompt = base_prompt.format(teacher_info=theme_info.strip(), coach_info=theme_info.strip())
    modern = mode == "mode_modern_card"
    layout = (
        "Keep the left 42% of the image light, uncluttered and free of people or decoration, "
        "for text added later by software. Place the reference portrait on the right, outside this area. "
        "Keep the portrait photorealistic; decorative elements may be hand-drawn. "
        if modern else
        "Use photorealistic photography, vivid harmonious colors and natural anatomy. "
        "Keep the bottom 22% empty for a greeting added later by software; keep faces outside this area. "
    )
    return (
        base_prompt + "\n\nPreserve every reference person's identity, facial features, "
        "hairstyle, age and skin tone. Do not remove or add people. "
        + layout + "Do not add any text or watermarks."
    )


@generation_scope('postcards')
async def generate_postcards(photo_url: str, mode: str, card_text: str, *, theme_info: str | None = None, preview: bool = False) -> list[str]:
    """Создать открытку по режиму, наложить поздравление и сохранить в S3."""
    if mode not in POSTCARD_PROMPTS:
        raise ValueError(f"Неизвестный режим открытки: {mode}")
    validate_card_text(card_text)
    prompt = postcard_prompt(mode, theme_info)
    kwargs = {'preview_watermark': True} if preview else {}
    return await _generate_and_store(photo_url, "Открытка", prompt_override=prompt, postcard_text=card_text, postcard_mode=mode, **kwargs)

@generation_scope("postcards")
async def generate_newyear_card(
    photo_urls: tuple[str, ...], template: str, group: CardGroup, *, card_text: str | None = None,
) -> list[str]:
    """Use ordered customer images and one optional site-controlled style reference."""
    if not isinstance(photo_urls, tuple) or not 1 <= len(photo_urls) <= MAX_REFERENCES:
        raise ValueError(f"Отправьте от 1 до {MAX_REFERENCES} фотографий.")
    try:
        reference = await asyncio.to_thread(load_style_reference, template)
        if reference is not None:
            await asyncio.to_thread(_validate_newyear_style_reference, reference)
    except (OSError, ValueError, UnsupportedPhotoFormatError) as exc:
        raise GenerationNotConfigured("Референс новогоднего сюжета недоступен.") from exc
    prompt = build_prompt(template, group, len(photo_urls), has_style_reference=reference is not None)
    return await _generate_and_store(
        photo_urls[0], "Открытка", prompt_override=prompt, postcard_text=card_text,
        postcard_mode="newyear_card", identity_reference_urls=photo_urls[1:], local_style_reference=reference,
    )



PHOTOSESSION_BODY_ANATOMY_REQUIREMENT = (
    "CRITICAL BODY & ANATOMY REQUIREMENT:  - Preserve the EXACT body type, weight, and proportions of the "
    "people as seen in the reference photo. Do NOT slim or idealize their figures.  - If the reference "
    "photo is a selfie (only showing the face/upper body), generate the lower body naturally and "
    "proportionally to the visible upper body.  - Ensure each person has exactly 2 arms, 2 legs, and "
    "exactly 5 fingers on each hand. No extra or missing limbs. "
    "HEAD POSITION: You may naturally change the head turn, tilt and gaze from the reference photo to suit "
    "the scene, pose, camera angle and interaction. Follow any explicit gaze direction specified for this frame. "
    "Keep the person recognizable, preserving their facial features, age and proportions. Maintain a realistic "
    "head-to-neck connection, natural neck rotation and alignment with the shoulders. No extreme twists, "
    "unnatural head angles, stretched necks or distorted faces."
)

NY_FAMILY_THREE_PROMPTS = (
    (
        "Create a highly realistic, professional New Year family photoshoot. The image must feature EXACTLY "
        "the same 3 people from the reference photo. Preserve their exact faces, hairstyles, skin tones, and "
        "ages perfectly.  CLOTHING: Dress all 3 people in matching red and green tartan plaid pajamas.  "
        "BACKGROUND: Cozy interior, beautifully decorated Christmas tree with gold and white ornaments.  POSE "
        "& CAMERA ANGLE: Full-length wide shot. The 3 people are sitting together on the floor in front of the "
        "tree, smiling and looking at the camera. Their entire bodies, from head to toe, must be fully visible "
        "in the frame, not just a close-up of their faces.  Exactly 3 people. "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
    (
        "Create a highly realistic, professional New Year family photoshoot. The image must feature EXACTLY "
        "the same 3 people from the reference photo. Preserve their exact faces perfectly.  CLOTHING: Same "
        "matching red and green tartan plaid pajamas.  BACKGROUND: A large, beautifully decorated Christmas "
        "tree with glowing lights and ornaments must be clearly visible in the frame, surrounding them.  POSE "
        "& CAMERA ANGLE: Top-down bird's-eye view, as if the camera is mounted on the ceiling looking directly "
        "down at them. The 3 people are lying on the floor together on a cozy rug. Waist-up shot, upper bodies "
        "visible. They are looking up at the camera and smiling.  "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
    (
        "Create a highly realistic, professional New Year family photoshoot. The image must feature EXACTLY "
        "the same 3 people from the reference photo. Preserve their exact faces perfectly.  CLOTHING: Same "
        "matching red and green tartan plaid pajamas.  BACKGROUND: Same cozy interior with the decorated "
        "Christmas tree.  POSE & CAMERA ANGLE: Waist-up shot. Only the upper half of their bodies is visible "
        "in the frame. If the reference photo has 2 adults and 1 child, the adults are gently kissing the "
        "child on the cheeks. If the reference photo has 1 adult and 2 children, the adult is hugging and "
        "kissing the children.  Exactly 3 people. "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
)


NY_FAMILY_PLUS_PROMPTS = (
    (
        "Create a highly realistic, professional New Year photoshoot. Focus ONLY on the children from the "
        "reference photo. Do NOT include the adults.  CLOTHING: IGNORE the clothing in the reference photo. "
        "Dress boys in smart casual button-down shirts (no jackets) and trousers. Dress girls in simple, "
        "elegant dresses.  BACKGROUND: The children are lying on a cozy rug right next to a beautifully "
        "decorated Christmas tree, surrounded by glowing lights and wrapped gifts.  POSE: The children are "
        "lying on the floor, looking at the camera.  "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
    (
        "Create a highly realistic, professional New Year photoshoot. The image must feature EXACTLY the same "
        "people from the reference photo (3 or more people).  CLOTHING: IGNORE the clothing in the reference "
        "photo. Men and boys MUST wear smart casual button-down shirts (no jackets), trousers, and stylish "
        "sneakers. Girls and women MUST wear simple, elegant dresses.  BACKGROUND: Cozy interior with a "
        "beautifully decorated Christmas tree.  POSE: Full-length wide shot. The whole family is together. "
        "Some are standing elegantly, others are sitting. Everyone is looking at the camera.  "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
    (
        "Create a highly realistic, professional New Year photoshoot. Focus ONLY on the adult parents (man and "
        "woman) from the reference photo.  CLOTHING: IGNORE the clothing in the reference photo. The man MUST "
        "wear a smart casual button-down shirt (no jacket) and trousers. The woman MUST wear a simple, elegant "
        "dress.  BACKGROUND: Cozy interior with a beautifully decorated Christmas tree.  POSE: Full-length "
        "shot. The parents are sitting elegantly together on a sofa. CRITICAL: The woman's legs and feet must "
        "be positioned naturally and elegantly.  "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
)
NY_FAMILY_TODDLERS_PROMPTS = (
    (
        "Create a highly realistic, professional New Year family photoshoot in a vintage, rustic style. The "
        "image must feature EXACTLY the same people from the reference photo. Preserve their exact faces and "
        "body proportions perfectly.  CLOTHING: IGNORE the clothing in the reference photo. Dress the adults "
        "in elegant cream and beige knit sweaters. Dress the children in cozy, warm beige winter outfits.  "
        "BACKGROUND: A beautifully decorated Christmas tree with vintage ornaments, warm golden lighting, "
        "wooden floor, and antique wooden toys.  POSE: Full-length shot. The adults are standing elegantly "
        "near the tree, holding the toddlers safely in their arms.  "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
    (
        "Create a highly realistic, professional New Year family photoshoot in a vintage, rustic style. The "
        "image must feature EXACTLY the same people from the reference photo.  CLOTHING: IGNORE the clothing "
        "in the reference photo. The adults MUST be wearing elegant cream and beige knit sweaters. The "
        "children MUST be wearing cozy, warm beige winter outfits (the exact same outfits as described "
        "before).  BACKGROUND: In front of the decorated tree on a wooden floor.  POSE: Medium close-up. The "
        "whole family is sitting together on the floor. The adults are holding the toddlers close.  "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
    (
        "Create a highly realistic, professional New Year photoshoot in a vintage, rustic style. Focus ONLY on "
        "the children from the reference photo.  CLOTHING: IGNORE the clothing in the reference photo. The "
        "children MUST be wearing cozy, warm beige winter outfits.  BACKGROUND: On a cozy rug right next to "
        "the tree, surrounded by warm lights and vintage wooden toys.  POSE: The toddler/baby is LYING on "
        "their back or tummy. If there is an older child, they are SITTING next to the toddler.  "
        + PHOTOSESSION_BODY_ANATOMY_REQUIREMENT
        + " DO NOT ADD ANY TEXT."
    ),
)
MOM_DAUGHTER_IDENTITY = (
    "Create a highly realistic, professional editorial New Year photoshoot. Use the client's uploaded "
    "reference photo ONLY for the identities and real body proportions of the mother and her daughter. "
    "Preserve their exact facial features, skin tones, natural ages, hair colors and hairstyles, weight, "
    "body types and relative height. Do NOT slim, elongate, beautify, age or de-age either person. "
    "Do not transfer the appearance of any other model. IGNORE the client's original clothing, pose and background. "
)
MOM_DAUGHTER_SCENE = (
    "STYLE & PALETTE: Fashion editorial Christmas photography, vertical portrait, natural skin texture, "
    "crisp direct-flash highlights combined with cool window daylight and warm golden fairy-light bokeh. "
    "A very large dark-green Christmas tree with gold and ivory baubles, warm tiny lights, muted grey walls, "
    "tall windows, pale rug and terrazzo floor. Olive/chartreuse green, ivory, gold and neutral grey palette. "
)
MOM_DAUGHTER_MOTHER_CLOTHING = (
    "MOTHER'S CLOTHING: An olive/chartreuse green satin floor-length halter-neck evening dress, "
    "sleeveless with a high softly gathered neckline and natural fabric folds, silver earrings and stacked silver bracelets. "
    "When feet are visible, delicate silver strappy heels. Use this exact outfit and color in every frame. "
)
MOM_DAUGHTER_DAUGHTER_CLOTHING = (
    "DAUGHTER'S CLOTHING: An age-appropriate sleeveless ivory/white dress with soft feather-like fringe and "
    "subtle iridescent texture. Preserve her real age and proportions; never give a child an adult body. "
    "Use this exact outfit and color in each shared frame. "
)
MOM_DAUGHTER_ANATOMY = (
    PHOTOSESSION_BODY_ANATOMY_REQUIREMENT +
    " Check the anatomy of every visible person before finalizing: each arm must connect to its own shoulder, "
    "each leg to its own hip, and each hand to its own wrist. Exactly two hands per person, five fingers per hand. "
    "No merged hands, detached hands, duplicated fingers, extra arms or legs. Keep naturally occluded limbs "
    "occluded; do not invent additional visible hands to explain an embrace. "
)
NY_MOM_DAUGHTER_PROMPTS = (
    MOM_DAUGHTER_IDENTITY + MOM_DAUGHTER_SCENE + MOM_DAUGHTER_MOTHER_CLOTHING + MOM_DAUGHTER_DAUGHTER_CLOTHING +
    "PEOPLE: EXACTLY TWO people, only the client's mother and daughter. "
    "POSE & CAMERA: Intimate vertical medium portrait at eye level. The mother is seated in the foreground, "
    "her daughter stands closely behind and gently embraces her shoulders, leaning her head toward her mother's head. "
    "Both have peaceful soft smiles and naturally open eyes, looking toward the camera. Keep both people's eyes open. "
    "The daughter's two hands rest separately on the "
    "mother's shoulders; the mother's hands remain naturally distinct from the daughter's. "
    "Crop around the mother's waist, showing the daughter's upper body and white textured dress behind. "
    "The illuminated tree fills the background with softly blurred golden lights. "
    + MOM_DAUGHTER_ANATOMY + "DO NOT ADD ANY TEXT.",
    MOM_DAUGHTER_IDENTITY + MOM_DAUGHTER_SCENE + MOM_DAUGHTER_MOTHER_CLOTHING + MOM_DAUGHTER_DAUGHTER_CLOTHING +
    "PEOPLE: EXACTLY TWO people, only the client's mother and daughter. "
    "POSE & CAMERA: Vertical seated environmental portrait from a low eye-level camera. "
    "Both sit together on the pale rug in front of the tree, mother behind and to the left, daughter slightly "
    "in front, sitting close beside her. The mother leans back on one supporting arm, with her other arm relaxed "
    "along her own bent knee; the daughter supports herself naturally with her own hands. "
    "The mother looks upward to frame-left in three-quarter profile with a gentle smile. The daughter looks "
    "up at her mother, smiling. Include their seated bodies, the mother's flowing green skirt, the daughter's "
    "white fringed dress and naturally positioned legs extending toward frame-left. Do not make limbs overlap impossibly. "
    + MOM_DAUGHTER_ANATOMY + "DO NOT ADD ANY TEXT.",
    MOM_DAUGHTER_IDENTITY + MOM_DAUGHTER_SCENE + MOM_DAUGHTER_MOTHER_CLOTHING +
    "PEOPLE: EXACTLY ONE person: ONLY the mother from the client's reference. Do NOT include her daughter "
    "or any other person in this frame. "
    "POSE & CAMERA: Vertical full-length fashion portrait, entire body from head to shoes visible, "
    "camera slightly below chest level. The mother stands beside a warm terracotta-orange wall on frame-right; "
    "a tall Christmas tree and large cool-daylight windows are behind her on frame-left. "
    "One arm is raised with that hand resting lightly on the top of her head and a clearly connected elbow; "
    "the other arm hangs relaxed alongside her body. She looks upward to frame-left in three-quarter profile. "
    "Her legs and feet are naturally balanced, one foot slightly in front of the other, no twisted ankles. "
    "Show the full olive satin dress and silver heels on the terrazzo floor. Preserve her real build and leg length. "
    + MOM_DAUGHTER_ANATOMY + "DO NOT ADD ANY TEXT.",
)
RABBIT_IDENTITY = (
    "Create a highly realistic professional New Year family photograph, vertical portrait. "
    "Use the client's uploaded photo as the ONLY authority for the identities of the mother and her son. "
    "Preserve each included person's exact facial features, skin tone, natural age, hair color and hairstyle, "
    "real weight, body type and body proportions. Do not slim, elongate, beautify, age or de-age anyone. "
    "IGNORE the original clothing and background. Do not copy the appearance of any other model. "
)
RABBIT_SCENE = (
    "STYLE, LIGHTING & PALETTE: The same cozy Scandinavian Christmas interior throughout the photoshoot. "
    "Large bright windows with sheer white curtains, soft winter daylight, warm tiny golden tree lights, "
    "cream and ivory walls, wooden floor and a muted red-blue-beige patterned vintage rug with a pale knitted rug nearby. "
    "A natural green Christmas tree with ivory and muted red ornaments, small wrapped presents and a soft blue-grey armchair. "
    "Airy, gentle photographic light with detailed natural skin, soft shadows and shallow depth of field. "
    "Keep identical cream, warm beige, pale ice-blue, muted grey, natural green and warm gold color grading in all frames. "
)
RABBIT_MOTHER_CLOTHING = (
    "MOTHER'S OUTFIT: A cozy ivory-white fluffy long-sleeved knit sweater with a modest neckline, "
    "cream relaxed trousers and neutral cream socks. Use exactly this same outfit, color and texture in every frame where she appears. "
)
RABBIT_SON_CLOTHING = (
    "SON'S OUTFIT: A cream high-neck winter knit sweater with a clear pale ice-blue and muted grey Nordic "
    "snowflake/Fair Isle pattern, light beige trousers and cream knitted socks. Preserve his real age and "
    "body proportions, never give a child an adult body. Keep exactly the same outfit and pattern in frames 2 and 3. "
)
RABBIT_ANIMAL = (
    "RABBIT: EXACTLY ONE calm, medium-sized domestic cinnamon-brown rabbit with a cream muzzle and chest, "
    "long upright ears and dark eyes, a tiny loose dusty-pink ribbon at its neck. Keep this rabbit's exact "
    "fur color, markings, size and ribbon identical in all three frames. No additional animals. "
    "The rabbit must have natural rabbit anatomy: four paws, two ears, no human hands or fingers. "
    "Support its body gently and securely; do not squeeze it or hold it by its ears. "
)
RABBIT_ANATOMY = (
    PHOTOSESSION_BODY_ANATOMY_REQUIREMENT +
    " Count HUMAN limbs separately from the rabbit's paws. Each human arm must connect to its own shoulder, "
    "each hand to its own wrist, each leg to its own hip. No merged hands, detached limbs or duplicated fingers. "
    "Keep naturally hidden limbs hidden, rather than inventing additional visible hands during contact with the rabbit. "
)
NY_RABBIT_PROMPTS = (
    RABBIT_IDENTITY + RABBIT_SCENE + RABBIT_MOTHER_CLOTHING + RABBIT_ANIMAL +
    "PEOPLE: EXACTLY ONE human, ONLY the mother from the client photo. Do NOT include her son or anyone else. "
    "POSE & CAMERA: Low floor-level vertical medium portrait. The mother lies on her stomach on the rug "
    "beside the Christmas tree, resting on her forearms. The single rabbit sits securely on the rug directly "
    "in front of her. Her two hands gently support its body from either side without covering its face. "
    "Her head is turned slightly toward frame-left in three-quarter profile, eyes naturally open and a soft smile. "
    "The tree and wrapped presents occupy frame-left; a bright sheer-curtained window and blurred blue-grey armchair are behind. "
    + RABBIT_ANATOMY + "DO NOT ADD ANY TEXT.",
    RABBIT_IDENTITY + RABBIT_SCENE + RABBIT_SON_CLOTHING + RABBIT_ANIMAL +
    "PEOPLE: EXACTLY ONE human, ONLY the son from the client photo. Do NOT include his mother or anyone else. "
    "POSE & CAMERA: Vertical environmental portrait from the boy's seated chest level, side view. "
    "He sits on the patterned rug beside the large bright window, legs naturally extended toward frame-left. "
    "The rabbit rests securely across his lap and the rug. His two existing hands gently pet and support the rabbit, "
    "one on its back and the other at its side, with distinct correctly connected wrists. "
    "He looks down at the rabbit with naturally open eyes and a tender expression. Show his cream and pale-blue "
    "Nordic sweater, beige trousers and socked feet; keep a few Christmas details at the edges of the bright window scene. "
    + RABBIT_ANATOMY + "DO NOT ADD ANY TEXT.",
    RABBIT_IDENTITY + RABBIT_SCENE + RABBIT_MOTHER_CLOTHING + RABBIT_SON_CLOTHING + RABBIT_ANIMAL +
    "PEOPLE: EXACTLY TWO humans, ONLY the mother and son from the client photo. "
    "POSE & CAMERA: Vertical wide seated family portrait at low eye level in front of the decorated Christmas tree. "
    "Mother and son sit comfortably close together on the same patterned rug, their whole seated bodies and feet visible. "
    "The SAME single brown rabbit rests between them on a supported lap. Mother supports its body with one hand "
    "and rests her other hand on her own knee; the son gently pets its back with one hand and rests his other hand on his own knee. "
    "Both people look toward the camera with naturally open eyes and warm smiles. Keep their hands spatially distinct "
    "from each other and from the rabbit's paws. The tree, presents and softly lit window remain clearly visible behind them. "
    "Use the mother's outfit from the earlier mother frame and the son's outfit from the earlier son frame, with identical fabrics and colors. "
    + RABBIT_ANATOMY + "DO NOT ADD ANY TEXT.",
)
NY_FAMILY_PHOTOSESSION_PROMPTS = {
    "fam3": NY_FAMILY_THREE_PROMPTS,
    "fam4": NY_FAMILY_PLUS_PROMPTS,
    "toddlers": NY_FAMILY_TODDLERS_PROMPTS,
    "mom_daughter": NY_MOM_DAUGHTER_PROMPTS,
    "rabbit": NY_RABBIT_PROMPTS,
}

FIVE_MOM_IDENTITY = (
    "Create a highly realistic professional fashion photograph of the mother and daughter from the client's "
    "uploaded photo. Use ONLY their exact identities, natural ages, facial features, skin tones, hair colors, "
    "body types, weight and proportions. Do not slim, elongate, idealize, age or de-age them. "
    "IGNORE the client's original clothes and background. Keep children age-appropriate. "
    "NO HEADWEAR on anyone: no hats, kokoshniks, crowns, headbands, bows, horns or costume ears. "
    "Preserve their own hair color and length. All visible eyes are naturally open, never closed. "
)
FIVE_MOM_ROOM = (
    "SETTING & COLOR: A classic Christmas studio with warm ivory-grey wall panels, shallow curved steps, "
    "a large dark-green wreath high behind the people, two natural fir trees framing them, tiny warm lights, "
    "silver tinsel, red and gold baubles, wrapped white/red/gold gifts with red ribbons, red velvet curtains "
    "at the sides and a pale floor. Consistent rich festive red, ivory and deep green palette, soft frontal "
    "photographic light, natural skin texture and realistic contrast. Same location and lighting in frames 1 and 3. "
)
FIVE_MOM_ROOM_CLOTHES = (
    "MATCHING OUTFITS FOR FRAMES 1 AND 3: Mother wears an ivory textured long-sleeved knit top, "
    "high-waisted bright-red wide-leg floor-length trousers and pale gold low heels. Daughter wears a rich-red "
    "velvet short puff-sleeved blouse with large round silver buttons, flowing cream satin wide-leg trousers "
    "and dark burgundy Mary Jane flats. Keep every fabric, color and accessory identical across frames 1 and 3. "
)
FIVE_MOM_PINK_STUDIO = (
    "SETTING & COLOR: Smooth seamless coral/rose-red studio backdrop and floor, soft even frontal studio "
    "light with natural skin texture, photographic realism and no Christmas-tree scenery in these candy portraits. "
    "Keep the same backdrop color and candy appearance in frames 2, 4 and 5. "
)
FIVE_MOM_GIRL_CANDY_CLOTHES = (
    "DAUGHTER'S EXACT OUTFIT FOR FRAMES 2 AND 5: A modest opaque ivory-white blouse with a high standing "
    "lace collar, delicate lace bib/trim, long sleeves and small pale buttons, with long glossy red bead necklaces. "
    "Where the lower body is visible, age-appropriate black tailored shorts, opaque red tights and black lace-up ankle boots. "
    "No leather jacket over the blouse. Keep her blouse, collar, sleeves, beads and colors identical in frames 2 and 5. "
)
FIVE_MOM_ROOSTER = (
    "PROP: EXACTLY ONE large translucent ruby-red caramel lollipop sculpted in the recognizable shape of a "
    "traditional ROOSTER, including its comb and curved tail, on a straight wooden stick. Not a round or heart-shaped candy. "
    "Keep the same red rooster design, color and size in frames 2, 4 and 5. The candy may occlude an eye as "
    "specified, but never deform or replace the face or eyeball. "
)
FIVE_MOM_ANATOMY = (
    PHOTOSESSION_BODY_ANATOMY_REQUIREMENT +
    " Each person's hands and wrists must remain distinct, correctly attached to their own arms and shoulders. "
    "No merged hands, duplicated fingers, extra limbs, disconnected wrists or twisted feet. "
    "Do not invent visible limbs where they are naturally occluded. DO NOT ADD ANY TEXT."
)
NY_MOM_DAUGHTER_FIVE_PROMPTS = (
    FIVE_MOM_IDENTITY + FIVE_MOM_ROOM + FIVE_MOM_ROOM_CLOTHES +
    "PEOPLE: EXACTLY TWO people, only mother and daughter. POSE & CAMERA: Horizontal wide environmental "
    "portrait at seated eye level, their complete seated bodies and feet visible between both trees. "
    "They sit close together on the pale floor, legs folded naturally to the side, mother to frame-right and "
    "daughter to frame-left. Mother gently holds her daughter near the shoulder with one hand; other hands "
    "rest naturally on their own laps. BOTH turn their faces forward, look directly at the CAMERA and smile warmly. "
    "Do not turn them toward each other, do not kiss, and do not close their eyes. No lollipop in this frame. "
    + FIVE_MOM_ANATOMY,
    FIVE_MOM_IDENTITY + FIVE_MOM_PINK_STUDIO + FIVE_MOM_GIRL_CANDY_CLOTHES + FIVE_MOM_ROOSTER +
    "PEOPLE: EXACTLY ONE person, only the daughter. POSE & CAMERA: Tight vertical frontal portrait from chest "
    "to above the head, at eye level. She looks directly into the camera with a calm natural expression. "
    "Her hand holds the wooden stick below the candy; the large red rooster occupies frame-left and covers "
    "one eye, while the OTHER eye stays naturally open and clearly visible. Keep her facial features intact. "
    "Show the white high lace collar, red beads and natural uncovered hair. "
    + FIVE_MOM_ANATOMY,
    FIVE_MOM_IDENTITY + FIVE_MOM_ROOM + FIVE_MOM_ROOM_CLOTHES +
    "PEOPLE: EXACTLY TWO people, only mother and daughter. POSE & CAMERA: Vertical full-length portrait, "
    "both complete bodies from head to shoes visible. They stand close together in a gentle side embrace "
    "between the Christmas trees, mother to frame-right and daughter to frame-left, daughter leaning slightly "
    "toward her mother. Their arms wrap naturally around each other's back and waist with distinct hands. "
    "Both look toward the camera with relaxed warm expressions and naturally open eyes. The wreath, steps "
    "and red-ribbon gifts are clearly visible. Use exactly the outfits established in frame 1. No lollipop here. "
    + FIVE_MOM_ANATOMY,
    FIVE_MOM_IDENTITY + FIVE_MOM_PINK_STUDIO + FIVE_MOM_ROOSTER +
    "MOTHER'S OUTFIT: A plain opaque white long-sleeved blouse/top, natural uncovered hair, no headwear. "
    "PEOPLE: EXACTLY ONE person, only the mother. POSE & CAMERA: Tight vertical frontal portrait, head and "
    "upper torso visible. Mother looks directly at the camera with a soft natural expression, no exaggerated lips. "
    "She holds the wooden stick with one hand below the large rooster candy. The candy occupies frame-right, "
    "covering ONE eye; the other eye remains open and visible. Keep the same red rooster and coral backdrop as frame 2. "
    + FIVE_MOM_ANATOMY,
    FIVE_MOM_IDENTITY + FIVE_MOM_PINK_STUDIO + FIVE_MOM_GIRL_CANDY_CLOTHES + FIVE_MOM_ROOSTER +
    "MOTHER'S OUTFIT: An opaque black long-sleeved top, long red gloves, red bead necklace, a white/ivory lace "
    "midi skirt with an opaque lining and black ankle boots. No horns, headband or any other headwear. "
    "PEOPLE: EXACTLY TWO people, only mother and daughter. POSE & CAMERA: Vertical full-body side-view "
    "portrait. Mother crouches comfortably at frame-left so her face is near the daughter's height; daughter "
    "stands at frame-right. They face each other with playful happy expressions, gently sticking out their "
    "tongues toward opposite sides of the SAME single rooster lollipop between them. Daughter holds the "
    "wooden stick with one hand; mother's gloved hand steadies it lower down, with clearly separate hands "
    "and wrists. Their other hands rest naturally on their own knee or at their side. "
    "Daughter wears EXACTLY her white lace-collar blouse and red beads from frame 2, with red tights, "
    "black shorts and boots; do not replace this outfit with a black leather jacket. Show both complete bodies and feet. "
    + FIVE_MOM_ANATOMY,
)
RED_WOMAN_IDENTITY = (
    "Create a photorealistic professional Christmas fashion portrait of EXACTLY ONE woman from the FIRST, "
    "original client photo. Preserve her recognizable facial identity, facial structure, age, skin tone, "
    "eye color, hair color, height, build and real body proportions. Never copy the reference model's face "
    "or body. Apply light, tasteful festive makeup and a subtle fresh-looking skin retouch, retaining "
    "natural skin texture and age. Do NOT add red lipstick unless red lipstick is already present in the "
    "original client photo; otherwise keep natural lip color. If her hair is loose, give it modest festive "
    "volume or soft curls without changing its length or color. If her hair is arranged in an updo or "
    "another hairstyle, keep that hairstyle and make it neater and more polished. Keep the same finished "
    "hair and makeup across the entire set. For a fuller figure, gently smooth skin folds and use flattering "
    "fabric drape and natural lighting, while preserving her actual body size, weight distribution and "
    "proportions; do not make her thin or reshape her body. No invented tattoos, no extra people. "
    "HEAD MOVEMENT IS REQUIRED: Reconstruct her recognizable face at the NEW head angle specified for "
    "this frame. Preserve facial identity, not the original photo's head orientation or expression. "
    "Do not paste a fixed frontal face onto a rotated body. Follow the distinct "
    "head turn, chin angle and gaze specified for EACH frame, with a relaxed neck, realistic rotation "
    "and natural alignment with the shoulders; keep her recognizable in every angle. Do not force all "
    "five portraits into the same frontal head position. PHOTOGRAPHIC REALISM: Lifelike candid editorial "
    "photography, gentle natural asymmetry, relaxed fingers, believable weight and balance, real skin "
    "pores, individual hair strands, authentic fabric texture and drape, realistic shadows and optical "
    "depth. Preserve a spontaneous, lively expression. No waxy skin, plastic retouching, CGI appearance "
    "or stiff mannequin poses. "
    "LIGHTING FOR EVERY FRAME: A slightly darkened professional editorial exposure, restrained ambient "
    "light and a soft directional key on the woman, with gentle shadow depth and subtle edge falloff. "
    "Keep the same understated photographic mood across ALL FIVE images, including the ivory Christmas "
    "studio and the bar. Preserve clear facial features, natural skin tones, readable eyes and clothing "
    "texture. Rich colors and controlled highlights, no blown-out decorations, flat bright lighting, "
    "HDR glow, crushed blacks or heavy dark overlay. "
)
RED_WOMAN_CHRISTMAS_ROOM = (
    "SETTING: Warm ivory/beige classical wall panels, a very large dark evergreen circular wreath centered "
    "high on the wall with tiny warm fairy lights and red/gold ornaments, hanging fine silver garlands "
    "and snowflakes, cream semicircular steps with narrow gold edging, dark green Christmas trees at the "
    "sides, red, white and metallic-gold gift boxes with satin ribbons and large red baubles. "
    "Palette: rich Christmas red, ivory, dark evergreen and muted warm gold; soft warm editorial lighting. "
)
RED_WOMAN_TROUSERS = (
    "OUTFIT: High-waisted bright red tailored wide-leg palazzo trousers with front pleats, a tucked-in "
    "shimmering ivory/champagne asymmetric knit top with one long sleeve and one bare shoulder, light "
    "champagne pointed-toe heels, gold earrings and a gold wristwatch. If the woman has a very full figure, "
    "replace the one-sleeve top with a matching elegant ivory/champagne top with TWO long sleeves and "
    "covered shoulders. Keep whichever sleeve design is chosen IDENTICAL in frames 1 and 2. "
)
RED_WOMAN_VELVET_DRESS = (
    "OUTFIT: Rich red velvet dress with a wide off-shoulder neckline and two large sculptural puff "
    "sleeves, like the dress in reference 5, with gold cuff bracelets and red heels. Choose the length "
    "from the ORIGINAL client's real build: a tasteful mid-thigh mini dress for a slim woman; an elegant "
    "floor-length gown for a fuller figure or uncertain build. Keep her actual body proportions unchanged. "
    "Use exactly the SAME velvet fabric, red color, neckline, puff sleeves, chosen hem length and "
    "accessories in frames 3, 4 and 5. The dress is opaque, comfortably fitted and naturally draped. "
)
RED_WOMAN_CURTAIN = (
    "SETTING: A rich deep burgundy-red fabric studio backdrop, hung almost smooth with only a FEW broad, "
    "shallow vertical folds; no dense pleats, gathered curtains or heavily crumpled fabric. The backdrop "
    "continues naturally onto the floor. PROFESSIONAL LIGHTING: A controlled directional flash/key light "
    "gives the face and dress natural definition; subdued fill leaves soft believable shadows. Slightly "
    "underexposed low-key editorial mood, deep rich burgundy tones, gentle edge falloff and a subtle "
    "vignette. Keep eyes, face and dress details clear, natural skin color, no crushed blacks or heavy "
    "dark filter. Gently falling white artificial snow in the foreground without obscuring the face. "
    "No Christmas room, shelves, fireplace or trees. "
)
RED_WOMAN_ANATOMY = (
    PHOTOSESSION_BODY_ANATOMY_REQUIREMENT +
    " Exactly one head, two anatomically correct arms, two hands and two legs belonging to this woman; "
    "five fingers per hand, natural shoulders, wrists, knees and ankles. No duplicated, fused or detached "
    "limbs, no invented fingers or visible limbs behind occlusions. Keep all requested poses comfortable "
    "and physically possible for her real body. DO NOT ADD ANY TEXT. "
)
NY_RED_WOMAN_HEAD_POSES = (
    "FRAME 1 — STANDING, LOOKING LEFT: Turn the HEAD itself about 35–45 degrees toward the LEFT EDGE "
    "OF THE FINAL IMAGE. Nose points left of the lens; the far cheek is visibly foreshortened. Chin "
    "nearly level, eyes looking left, relaxed closed-lip half-smile. This is a three-quarter LEFT face "
    "view, not a frontal face with eyes shifted sideways. Keep a relaxed anatomically aligned neck.",
    "FRAME 2 — SEATED ON STEPS, LOOKING UP RIGHT: Turn the HEAD itself about 45–55 degrees toward "
    "the RIGHT EDGE OF THE FINAL IMAGE and lift the chin gently about 15–20 degrees. Nose points "
    "up-right, gaze follows above-right, warm spontaneous smile. Show a clear three-quarter right "
    "head silhouette, with a relaxed neck and no extreme backward bend. Do not look at the lens.",
    "FRAME 3 — SEATED ON WHITE CUBE, LOOKING AT LENS: Sitting upright on the white display cube, "
    "turn the face toward the camera while the torso angles slightly left. Keep a small natural "
    "head tilt toward the LEFT EDGE OF THE FINAL IMAGE and the chin nearly level. Eyes meet the lens "
    "with a relaxed smile. Maintain a natural head-to-neck connection; this is the direct-gaze "
    "portrait of the set.",
    "FRAME 4 — STANDING AT BAR, LOOKING RIGHT: Turn the HEAD itself about 55–65 degrees toward the "
    "RIGHT EDGE OF THE FINAL IMAGE, close to a natural side view. Nose points right, chin level and "
    "eyes looking horizontally off-camera to the right. The far side of the face is naturally less "
    "visible. Keep shoulders relaxed; rotate the neck comfortably, not just the eyes. Do not look up "
    "as in frame 2 and do not return the face to the lens.",
    "FRAME 5 — SNOW IN PALMS, LOOKING UP LEFT: Turn the HEAD itself about 40–50 degrees toward the "
    "LEFT EDGE OF THE FINAL IMAGE and raise the chin gently about 15–20 degrees. Nose points up-left, "
    "eyes follow falling snow above the open palms, lively natural smile. Keep the neck relaxed. "
    "Show an unmistakable upward three-quarter left face view, not a frontal face or eyes-only glance.",
)
NY_RED_WOMAN_PROMPTS = (
    RED_WOMAN_IDENTITY + RED_WOMAN_CHRISTMAS_ROOM + RED_WOMAN_TROUSERS +
    "POSE & CAMERA: Vertical three-quarter portrait from above the head to the lower legs, woman standing "
    "in front of the wreath and steps. Her sleeved arm curves gently above her head, hand relaxed near "
    "her hair; other hand rests on her hip. Body angled slightly. HEAD & GAZE: A natural three-quarter "
    "head turn toward frame-left, chin nearly level, eyes looking gently left of the lens, soft confident "
    "half-smile and open eyes. Keep her neck relaxed and connected naturally to her shoulders, not "
    "following the raised arm into a strained tilt. Preserve the reference composition and camera height. "
    + RED_WOMAN_ANATOMY,
    RED_WOMAN_IDENTITY + RED_WOMAN_CHRISTMAS_ROOM + RED_WOMAN_TROUSERS +
    "POSE & CAMERA: Vertical full-length environmental portrait. Woman sits sideways on the cream "
    "semicircular steps with her red trouser legs extended diagonally toward the lower-right; both shoes "
    "visible. One forearm rests on a white gift box with a red ribbon at frame-left; the other hand rests "
    "on her thigh. HEAD & GAZE: Turn her head toward frame-right and lift the chin slightly, looking "
    "up and right with open eyes and a spontaneous happy smile; no thrown-back head or overextended "
    "neck. Large wreath above, "
    "Christmas tree at frame-right, gifts around the steps. Match the exact outfit established in frame 1. "
    + RED_WOMAN_ANATOMY,
    "Create ONE vertical realistic Christmas fashion photograph of the adult woman in the original "
    "client photo. Preserve her recognizable face, age, skin tone, hair color and real body proportions. "
    "Use light natural makeup and gentle skin retouch, keeping skin texture. Do NOT add red lipstick unless "
    "it is already present in the client photo. Style loose hair with modest volume or soft curls; "
    "if the hair is arranged, keep that hairstyle and tidy it. "
    + RED_WOMAN_VELVET_DRESS + RED_WOMAN_CURTAIN +
    "POSE & CAMERA: Full-length vertical studio portrait matching the new seated reference. The woman "
    "sits upright on a tall, stable WHITE rectangular display cube, slightly right of center. Her torso "
    "angles gently left; legs are comfortably crossed at the knee or ankles with natural joint alignment. "
    "Show both shoes and the full cube. Her hands rest separately on the cube edges or one on her lap, "
    "fingers relaxed and correctly attached. Arrange several glossy red gift boxes with red satin bows "
    "on the floor around the cube, without obscuring her figure. "
    "LIGHTING FOR EVERY FRAME: Slightly darkened professional exposure, soft directional light and "
    "gentle shadows, clear face and dress texture. HEAD & GAZE: Face the lens with a slight tilt left, "
    "chin nearly level, open eyes and relaxed smile. "
    "Natural anatomy: exactly two arms and two legs, correctly attached hands, five fingers per hand, "
    "no duplicated or fused limbs. No text.",
    RED_WOMAN_IDENTITY + RED_WOMAN_VELVET_DRESS +
    "SETTING: An upscale contemporary cocktail BAR decorated for Christmas, not a home. At frame-left "
    "is a solid waist-high black marble BAR COUNTER with fine white/gray veining, a polished horizontal "
    "countertop and a continuous vertical stone front all the way down to the floor. It is a functional "
    "bar counter: NO fireplace opening, hearth, grate, chimney or flames. A tall dark-green Christmas "
    "tree stands immediately to the woman's side beside the counter, decorated with rich dark-red and "
    "muted-gold baubles, red ribbon and tiny warm lights; a few neatly wrapped gifts sit at its base. "
    "DIRECTLY BEHIND the woman, the back bar has charcoal built-in shelves: long horizontal shelves "
    "with continuous recessed warm LED strips beneath their edges, softly illuminating orderly rows "
    "of liquor bottles, cocktail glasses and discreet ornaments against dark panels. Black/charcoal "
    "ceiling, one round tiered crystal pendant above the bar, subdued dark upholstered lounge seating "
    "farther back at frame-right, dark warm wood floor. Intimate professional hospitality lighting: "
    "warm shelf glow and tree lights, soft key light on the woman, natural contrast and believable "
    "shadows; no bright domestic living room or invented architectural additions. "
    "POSE & CAMERA: Vertical full-length standing portrait, complete figure and shoes visible. One hand "
    "rests lightly on the horizontal black marble bar countertop at frame-left, other hand rests "
    "naturally at her hip; stance relaxed with a small natural shift of weight. HEAD & GAZE: A gentle "
    "three-quarter turn toward frame-right, chin neutral, eyes looking to the right at normal eye "
    "level with a relaxed half-smile, unlike the upward gaze of frame 2. Wear EXACTLY the red velvet "
    "dress, mini or floor-length according to the original client's build, and "
    "accessories established in frame 3; do not copy the gray jacket or white skirt of reference 4. "
    + RED_WOMAN_ANATOMY,
    RED_WOMAN_IDENTITY + RED_WOMAN_CURTAIN + RED_WOMAN_VELVET_DRESS +
    "POSE & CAMERA: Vertical seated three-quarter portrait on a low black round stool, body angled "
    "toward frame-left. Keep the burgundy backdrop and velvet outfit from frame 3, while the white "
    "cube and gift boxes belong only to frame 3. This frame has no cube or gift boxes. Both forearms "
    "are raised naturally forward, two separate open palms face upward at chest level as she playfully "
    "blows or tosses artificial snow. HEAD & GAZE: Turn her head gently toward frame-left with her chin "
    "slightly raised and eyes following the snow above her open palms; a light spontaneous smile, "
    "natural neck extension and relaxed shoulders. Keep this lively upward gaze different from the "
    "level sideways gaze of frame 1 and the direct gaze of frame 3. Preserve the pose and "
    "velvet dress from reference 5 but use EXACTLY the burgundy curtain setting from frame 3. "
    + RED_WOMAN_ANATOMY,
)
NY_PHOTOSESSION_PROMPTS_BY_TARIFF = {
    590: NY_FAMILY_PHOTOSESSION_PROMPTS,
    990: {"mom_daughter_5": NY_MOM_DAUGHTER_FIVE_PROMPTS, "woman_red": NY_RED_WOMAN_PROMPTS},
}


CARTOON_THEME_IMAGE_BASE = (
    'Transform the person from the reference photo into a 3D animated movie character in the style of Pixar/Disney. '
    'STYLE REQUIREMENTS (Absolute Priority): '
    '- 3D rendered cartoon style, smooth stylized skin, big expressive eyes, slightly exaggerated cute facial features. '
    '- The character must look like a high-quality 3D animation, NOT a real photograph. '
    'IDENTITY REQUIREMENTS: '
    '- Despite the cartoon style, the character must be 100% recognizable as the person in the reference photo. '
    '- Keep the exact same hair color, hairstyle, and overall facial structure. '
    + FACE_ORIENTATION_REQUIREMENT + ' SCENE & BACKGROUND: - '
)
CARTOON_IMAGE_BACKGROUNDS = {
    'theme_ny': 'Christmas tree with glowing fairy lights, gentle falling snow, magical winter atmosphere.',
    'theme_bday': 'Colorful balloons, festive confetti, warm glowing candles, birthday party.',
    'theme_bday_kid': "Soft pastel balloons, cute toys, gentle warm lighting, cheerful kids' party.",
    'theme_valentine': 'Floating red and pink hearts, rose petals, soft romantic pink lighting.',
    'theme_feb23': 'A gently waving St. George ribbon, a softly glowing red star, subtle falling snow, patriotic atmosphere.',
    'theme_mar8': 'Spring tulips and mimosa flowers, warm spring sunlight, gentle petals.',
    'theme_father': 'Warm workshop lighting, subtle tools in the background, strong and caring atmosphere.',
}

CARTOON_CLOTHING = {
    'theme_ny': 'CLOTHING: Cozy winter sweater.',
    'theme_bday': 'CLOTHING: Elegant party outfit.',
    'theme_bday_kid': 'CLOTHING: Cute colorful kids outfit.',
    'theme_valentine': 'CLOTHING: Romantic elegant outfit.',
    'theme_feb23': 'CLOTHING: Stylized military uniform or smart tactical shirt (no weapons, just clothing).',
    'theme_mar8': 'CLOTHING: Elegant spring dress.',
    'theme_father': 'CLOTHING: Casual smart clothes (polo or button-down shirt).',
}
CARTOON_CLOTHING_STYLE = (
    'IGNORE the clothing in the reference photo. All clothing must be stylized 3D Pixar/Disney animation, '
    'NOT photorealistic clothing. '
)
CARTOON_IMAGE_PROMPTS = {
    theme: CARTOON_THEME_IMAGE_BASE.removesuffix('SCENE & BACKGROUND: - ')
        + CARTOON_CLOTHING_STYLE + CARTOON_CLOTHING[theme] + ' SCENE & BACKGROUND: - ' + background
    for theme, background in CARTOON_IMAGE_BACKGROUNDS.items()
}

CARTOON_IMAGE_PROMPTS['theme_mother'] = MOTHER_AVATAR_PROMPT + 'No birthday or Christmas decorations.'
CARTOON_IMAGE_PROMPTS['theme_mother_bday'] = MOTHER_AVATAR_PROMPT + BIRTHDAY_DECOR + 'No Christmas decorations.'





CARTOON_AVATAR_PROMPT = (
    CARTOON_THEME_IMAGE_BASE
    + 'Use a soft blurred Christmas tree background. '
    'Keep the same people, without adding or removing anyone. Preserve their age and skin tone. '
    'No text, captions or watermarks.'
)
CARTOON_AVATAR_THEMES = {
    'mode_ny': 'Classic festive New Year styling.',
    'mode_ny_family': 'Cozy family New Year styling.',
    'mode_ny_cozy': 'Cozy knitwear and warm festive lights.',
    'mode_ny_fairytale': 'Magical winter fairy-tale styling.',
    'mode_ny_elegant': 'Elegant festive evening styling.',
    'mode_bday_young': 'Bright cheerful birthday styling.',
    'mode_bday_old': 'Warm mature birthday styling, preserve natural age.',
    'mode_bday_old_elegant': 'Understated elegant birthday styling, preserve natural age.',
    'mode_modern_card': 'Soft pastel scrapbook decorative accents.',
    'mode_halloween': 'Cute cozy autumn pumpkin accents, not scary.',
    'mode_goodmorning': 'Warm gentle morning lighting and soft colors.',
    'mode_8march': 'Soft spring floral accents.',
}


@generation_scope('cartoon')
async def generate_cartoon_avatar(photo_url: str, mode: str) -> str:
    if mode not in CARTOON_AVATAR_THEMES and mode not in CARTOON_IMAGE_PROMPTS:
        raise ValueError('Неизвестный стиль мульт-аватара.')
    urls = await _generate_and_store(photo_url, 'Мульт-аватар', count=1,
        prompt_override=(CARTOON_IMAGE_PROMPTS[mode] if mode in CARTOON_IMAGE_PROMPTS else
                         CARTOON_AVATAR_PROMPT + ' ' + CARTOON_AVATAR_THEMES[mode]))
    if len(urls) != 1:
        raise ImageGenerationError('Ожидался один мульт-аватар.')
    return urls[0]


def photosession_frame_prompt(prompt, reference_count, style_reference_scope='all', pose_instruction=None):
    if reference_count:
        style_roles = ('The SECOND image is the first generated frame: match '
                       'its exact outfits, fabric colors, jewelry, lighting, color grading and location. '
                       if reference_count == 1 else
                       'The SECOND and THIRD images are earlier generated frames: match each included person\'s '
                       'corresponding outfit, colors and accessories, and the same animal, lighting and location. ')
        if style_reference_scope == 'wardrobe':
            style_roles = ('The SECOND image is an earlier generated frame: match ONLY its exact outfit, '
                           'fabric, color, accessories, finished hairstyle and makeup. Do NOT copy its '
                           'background, lighting or pose; use the setting specified in this frame prompt. ')
        elif style_reference_scope == 'setting':
            style_roles = ('The SECOND image is an earlier generated frame: match ONLY its background, '
                           'lighting, color grading, finished hairstyle and makeup. Do NOT copy its '
                           'outfit or pose; use the new clothing specified in this frame prompt. ')
        prompt += (' INPUT ROLES: The FIRST image is the original client photo: use it as the authority for '
                   'identity, age and body proportions. ' + style_roles +
                   'If a person is absent from a style image, follow the outfit specified for that person '
                   'in this prompt; never put another person\'s clothes on them. '
                   'Do not copy previous poses or framing; follow the new frame instructions and the required '
                   'number of people for this frame. DO NOT ADD ANY TEXT.')
    if pose_instruction is not None:
        # Keep the actual shot direction after all shared/style instructions in the SDK request.
        prompt += ('\n\nMANDATORY FINAL SHOT DIRECTION — HIGHEST PRIORITY FOR HEAD ORIENTATION:\n'
                   'All input images supply identity, clothing or setting ONLY; do NOT inherit their '
                   'head angle, eye direction, facial expression or pose. Reconstruct the SAME person '
                   'at the requested angle, preserving her facial features, age and body proportions. '
                   'A change of gaze alone is insufficient: rotate the head and facial planes in 3D. '
                   'Left and right below always mean the viewer\'s left and right in the final image. '
                   'Keep the rotation physically comfortable and anatomically natural.\n' + pose_instruction)
        logger.info('Обязательный ракурс фотосессии: %s', pose_instruction)
    return prompt


@generation_scope('photosession')
async def generate_photosession_frame(photo_url: str, prompt: str, *, style_reference_url: str | None = None,
                                      style_reference_urls: tuple[str, ...] | None = None,
                                      style_reference_scope: str = 'all',
                                      pose_instruction: str | None = None,
                                      image_size: str | None = None) -> str:
    """Один /images/edits через общий клиент с OPENAI_PROXY_URL и таймаутом 300 с.

    Результат сохраняется отдельным файлом в S3, без надписи Pillow.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Не задан промпт фотосессии.")
    if style_reference_scope not in ('all', 'wardrobe', 'setting'):
        raise ValueError('Неизвестная роль образца фотосессии.')
    if pose_instruction is not None and (not isinstance(pose_instruction, str) or not pose_instruction.strip()):
        raise ValueError('Не задан обязательный ракурс кадра.')
    kwargs = {}
    if image_size is not None:
        if image_size not in ('1024x1536', '1536x1024'):
            raise ValueError('Неподдерживаемый формат кадра.')
        kwargs['image_size'] = image_size
    references = _photosession_style_references(style_reference_url, style_reference_urls)
    if style_reference_url is not None:
        kwargs['style_reference_url'] = style_reference_url
    if style_reference_urls is not None:
        kwargs['style_reference_urls'] = tuple(style_reference_urls)
    prompt = photosession_frame_prompt(prompt, len(references), style_reference_scope, pose_instruction)
    urls = await _generate_and_store(photo_url, "Фотосессия", count=1, prompt_override=prompt, **kwargs)
    if len(urls) != 1:
        raise ImageGenerationError("Ожидался один кадр фотосессии.")
    return urls[0]


def _prepare_max_image(data: bytes) -> tuple[bytes, str]:
    """Сохранить небольшое изображение или сжать большую копию для MAX."""
    filename, _ = _photo_format(data)
    if len(data) <= MAX_UPLOAD_BYTES:
        return data, filename
    with Image.open(BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGBA")
        background = Image.new("RGB", image.size, "white")
        background.paste(image, mask=image.getchannel("A"))
    while True:
        for quality in (90, 80, 70):
            buffer = BytesIO()
            background.save(buffer, format="JPEG", quality=quality, optimize=True)
            result = buffer.getvalue()
            if len(result) <= MAX_UPLOAD_BYTES:
                logger.info("Сжатие для MAX: %d → %d байт.", len(data), len(result))
                return result, "poster.jpg"
        background = background.resize(
            (max(1, background.width * 3 // 4), max(1, background.height * 3 // 4)),
            Image.Resampling.LANCZOS,
        )


async def upload_image_for_max(bot: Bot, image_url: str) -> AttachmentUpload:
    from private_media import is_private,upload_for_max,current_access
    if is_private(image_url):return await upload_for_max(bot,image_url,current_access(),kind='image')
    """Скачать результат из S3 и загрузить байты в MAX, получив media token."""
    _validate_inputs(image_url, "poster")
    from legacy_image_storage import read_delivery, uses_attachment
    try:
        if legacy_media.is_bucket_url(image_url):
            data = await legacy_media.read_image(image_url, MAX_PHOTO_BYTES)
        elif uses_attachment(image_url):
            data = await asyncio.to_thread(read_delivery, image_url, MAX_PHOTO_BYTES)
        else:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
                data = await _download_photo(session, image_url)
    except asyncio.TimeoutError as exc:
        raise GenerationTimeoutError("Не удалось вовремя скачать плакат для MAX.") from exc
    except aiohttp.ClientError as exc:
        raise ImageGenerationError("Не удалось скачать плакат для MAX.") from exc
    data, filename = await asyncio.to_thread(_prepare_max_image, data)
    logger.info("Запрос MAX API: загрузка плаката (%d байт).", len(data))
    attachment = await bot.upload_media(
        InputMediaBuffer(buffer=data, filename=filename, type=UploadType.IMAGE)
    )
    token = attachment.payload.token
    if not isinstance(token, str) or not token.strip():
        raise ImageGenerationError("MAX вернул пустой media token.")
    return attachment


async def generate_poster(photo_url: str, sphere: str) -> AttachmentUpload:
    """Создать плакат и вернуть вложение с media token MAX."""
    result_url = await generate_vision_board(photo_url, sphere)
    config = Config.from_env()
    async with create_max_bot(config.token, auto_requests=False) as bot:
        return await upload_image_for_max(bot, result_url)


class ImageService:
    def __init__(self, photo_path: Path) -> None:
        self.photo_path = photo_path

    async def send_photo(self, message: Message, caption: str) -> None:
        if not self.photo_path.is_file():
            raise FileNotFoundError("Изображение не найдено. Проверьте PHOTO_PATH.")

        await message.answer(
            text=caption,
            attachments=[InputMedia(str(self.photo_path), type=UploadType.IMAGE)],
        )


async def create_cartoon_avatar_preview(original_image_url: str) -> str:
    """Отдельная копия с PREVIEW: чистый оригинал остаётся для Kling."""
    _validate_inputs(original_image_url, 'Мульт-аватар')
    config = Config.from_env()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        data = await _download_photo(session, original_image_url)
    marked = await asyncio.to_thread(add_preview_watermark, data)
    client = await asyncio.to_thread(_storage_client, config)
    try:
        with temporary_media(prefix='cartoon-preview-') as directory:
            path = Path(directory)/'preview.png'
            await asyncio.to_thread(path.write_bytes, marked)
            url = await asyncio.to_thread(_store_image, client, config, path)
        if not is_private(url) and urlsplit(url).scheme != 'https':
            raise ImageGenerationError('Превью аватара не получило HTTPS-ссылку.')
        return url
    finally:
        await asyncio.to_thread(client.close)


def apply_text_to_image(image_path, text):
    """Apply the builder's outlined greeting to a local PNG, retaining color emoji."""
    path = Path(image_path)
    path.write_bytes(add_text_to_image(path.read_bytes(), text, mode="postcard_builder"))
    return path


def _render_seasonal_postcard(image_bytes, text, template):
    from postcard_caption import render_artwork

    output = BytesIO()
    with Image.open(BytesIO(image_bytes)) as source:
        render_artwork(source, text, template).save(output, format="PNG")
    return output.getvalue()


@generation_scope("postcards")
async def generate_builder_postcard(photo_url, prompt, card_text, *, newyear_template=None, people_count=1,
                                    age_group="adult_or_mixed", seasonal_template=None):
    validate_card_text(card_text)
    if not isinstance(prompt, str) or not 1 <= len(prompt) <= 12000:
        raise ValueError("Некорректное описание открытки")
    kwargs = {}
    if seasonal_template is not None:
        from postcard_seasonal import SEASONAL_SCENES, caption_prompt, seasonal_portrait

        if not photo_url or newyear_template is not None or seasonal_template not in SEASONAL_SCENES:
            raise ValueError("Для этого шаблона требуется фотография.")
        group = CardGroup(people_count, age_group)
        prompt = caption_prompt(seasonal_portrait(seasonal_template, group), card_text, seasonal_template)
        kwargs["seasonal_template"] = seasonal_template
    if newyear_template is not None:
        group = CardGroup(people_count, age_group)
        reference = await asyncio.to_thread(load_style_reference, newyear_template) if photo_url else None
        if reference is not None:
            await asyncio.to_thread(_validate_newyear_style_reference, reference)
        prompt = build_prompt(newyear_template, group, 1, has_style_reference=reference is not None)
        kwargs = dict(crop_newyear=True)
        if photo_url:
            kwargs.update(identity_reference_urls=(), local_style_reference=reference)
    prompt = finish_builder_prompt(prompt, has_photo=bool(photo_url))
    return await _generate_and_store(photo_url, "Открытка", prompt_override=prompt,
                                    postcard_text=card_text, postcard_mode="postcard_builder", **kwargs)


def finish_builder_prompt(prompt, *, has_photo):
    if not prompt.endswith(POSTCARD_REFERENCE_RULES):
        prompt += "\n\n" + POSTCARD_REFERENCE_RULES
    if not has_photo:
        prompt += " No personal reference image was supplied: invent a natural, fictional subject matching the occasion."
    return prompt
