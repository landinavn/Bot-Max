import base64
from contextlib import asynccontextmanager
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
import httpx
import pytest
from maxapi.context import MemoryContext
from maxapi.enums.update import UpdateType
from maxapi.types import AttachmentUpload, PhotoAttachmentPayload
from PIL import Image, ImageChops, ImageDraw

import database
import handlers
import image_service
from test_private_media import private_env
from test_commercial_recovery import live
from test_sales_stats import deliver_webhook, sales_payments
from newyear_card_flow import NewYearCardStates
from newyear_cards import (
    CardGroup,
    CHOOSE_EVENT,
    FAILED_EVENT,
    IDENTITY_PROMPT,
    OPEN_EVENT,
    PURCHASE_EVENT,
    REGENERATE_EVENT,
    START_EVENT,
    SUCCESS_EVENT,
    TEMPLATES,
    TEXT_ZONE_PERCENT,
    build_prompt,
    event_key,
    report,
)


USER = 456
FIRST = "https://photos.example/first.png"
SECOND = "https://photos.example/second.png"
RESULT = "https://storage.example/newyear.png"
TEMPLATE = "stage_stars"


def make_event(*, payload=None, text=None, photos=(), sender=USER, chat_type="dialog"):
    return SimpleNamespace(
        get_ids=lambda: (321, sender),
        callback=SimpleNamespace(payload=payload),
        ack=AsyncMock(),
        message=SimpleNamespace(
            recipient=SimpleNamespace(chat_id=321, chat_type=chat_type),
            sender=SimpleNamespace(is_bot=False),
            body=SimpleNamespace(
                text=text,
                attachments=[SimpleNamespace(type="image", payload=PhotoAttachmentPayload(
                    url=url, token=f"token-{index}", photo_id=index + 1,
                )) for index, url in enumerate(photos)],
            ),
        ),
        bot=SimpleNamespace(send_message=AsyncMock(return_value=object())),
    )


def function(router, name):
    return next(route.func_event for route in router.event_handlers if route.func_event.__name__ == name)


async def tap(router, context, payload, **kwargs):
    event = make_event(payload=payload, **kwargs)
    matched = [entry for entry in router.event_handlers if entry.update_type == UpdateType.MESSAGE_CALLBACK
               and all(f.resolve(event) for f in entry.filters)]
    assert len(matched) == 1, payload
    await matched[0].func_event(event, context)
    event.ack.assert_awaited_once()
    return event


async def message(router, context, handler, **kwargs):
    event = make_event(**kwargs)
    await function(router, handler)(event, context)
    return event


def buttons(event):
    return [
        button for call in event.bot.send_message.await_args_list
        for attachment in call.kwargs.get("attachments", [])
        if attachment.type == "inline_keyboard"
        for row in attachment.payload.buttons for button in row
    ]


def payloads(event):
    return [button.payload for button in buttons(event) if getattr(button, "payload", None)]


def assert_home(event):
    assert [(button.text, button.payload) for button in buttons(event)
            if getattr(button, "payload", None) in {"back_to_main", "sub_ny"}] == [
        ("🏠 Главная страница", "back_to_main"),
    ]


def photo_bytes(color, shape=(96, 144)):
    target = BytesIO()
    Image.new("RGB", shape, color).save(target, "PNG")
    return target.getvalue()


async def selected(router, context, template=TEMPLATE, *, count=3, age="adult_or_mixed"):
    menu = await tap(router, context, "sub_ny")
    assert payloads(menu) == ['mode_ny', 'mode_ny_family', 'mode_ny_cozy', 'mode_ny_fairytale', 'mode_ny_elegant',
                              *(f"newyear_template:{key}" for key in TEMPLATES), "back_to_cards"]
    await tap(router, context, f"newyear_template:{template}")
    first = await message(router, context, "collect_newyear_photos", photos=(FIRST,))
    assert_home(first)
    done = next(button.payload for button in buttons(first) if button.text == "Фото загружены")
    await message(router, context, "collect_newyear_photos", photos=(FIRST, SECOND))
    assert (await context.get_data())["newyear_photos"] == [FIRST, SECOND]
    assert set((await context.get_data())["newyear_seen"]) == {
        sha256(url.encode()).hexdigest() for url in (FIRST, SECOND)
    }
    await tap(router, context, done)
    invalid = await message(router, context, "collect_newyear_group", text="7")
    assert "от 1 до 6" in invalid.bot.send_message.await_args.kwargs["text"]
    group = await message(router, context, "collect_newyear_group", text=str(count))
    age_action = next(p for p in payloads(group) if p.startswith(f"newyear_age:{age}:"))
    ready = await tap(router, context, age_action)
    assert_home(group)
    assert_home(ready)
    assert "внизу открытки" in ready.bot.send_message.await_args.kwargs["text"]
    assert await context.get_state() == NewYearCardStates.ready
    return next(p for p in payloads(ready) if p.startswith("newyear_action:generate:"))


@pytest.mark.parametrize("template", TEMPLATES)
async def test_exact_photo_prompt_and_no_initial_keyboard(credit_db, template):
    router = handlers.create_router()
    context = MemoryContext(chat_id=321, user_id=USER)
    picked = await tap(router, context, f"newyear_template:{template}")
    picked.bot.send_message.assert_awaited_once()
    request = picked.bot.send_message.await_args.kwargs
    assert not request.get("attachments")
    assert request["text"] == (
        "На открытке могут быть от 1 до 6 человек. Подойдёт одно общее фото или несколько отдельных. "
        "Можно загрузить до 6 фотографий. Затем напишите поздравление для открытки. /cancel — отмена.\n\n"
        "📸 Отправьте четкое фото, где хорошо видно лицо (анфас, при дневном свете). "
        "Вы можете загрузить как одного человека, так и целую семью! "
        "Без темных очков и сильных теней — так нейросеть сохранит максимальное сходство!"
    )
    token = (await context.get_data())["newyear_action"]
    stale = await tap(router, context, f"newyear_action:photos:{token}")
    assert "Сначала отправьте хотя бы одно фото" in stale.bot.send_message.await_args.kwargs["text"]
    assert await context.get_state() == NewYearCardStates.photos


@pytest.mark.parametrize("count,age,expected", [
    (1, "children", "solo portrait"),
    (1, "teen", "teenagers"),
    (1, "adult_or_mixed", "adults"),
    (2, "children", "pair portrait"),
    (3, "adult_or_mixed", "small-group composition"),
    (4, "children", "small-group composition"),
    (6, "teen", "larger group"),
])
def test_each_scene_respects_identity_and_group(count, age, expected):
    group = CardGroup(count, age)
    prompts = {build_prompt(key, group, 2, has_style_reference=True) for key in TEMPLATES}
    assert len(prompts) == 3
    for prompt in prompts:
        assert prompt.startswith(IDENTITY_PROMPT)
        assert f"exactly {count} distinct people" in prompt
        assert expected in prompt
        assert "Image 3, the last image" in prompt
        assert "vertical 3:4" in prompt
        assert "white cloud, panel, banner" in prompt
        assert "natural, warm smiles" in prompt
        assert "joy, delight or wonder" in prompt
        assert "Do not copy the expression, head tilt or pose from the personal photographs." in prompt
        assert "Keep heads mostly upright without pronounced tilt" in prompt
        assert "Preserve their realistic age" in prompt
        assert "natural body proportions" in prompt
        assert f"bottom {TEXT_ZONE_PERCENT}% of the final crop" in prompt
        assert "Keep the entire band free of people" in prompt
        assert "central 86% of the image height" in prompt
        assert "upper" not in prompt.lower()


@pytest.mark.parametrize("count", [0, -1, 7, True, "2"])
def test_invalid_people_counts_do_not_reach_image_provider(count):
    with pytest.raises(ValueError):
        CardGroup(count, "children")


async def test_reference_roles_reach_existing_image_transport_in_order(tmp_path, monkeypatch):
    style = photo_bytes("gold")
    (tmp_path / "luxury_tree.png").write_bytes(style)
    monkeypatch.setenv("NEWYEAR_CARD_REFERENCES_DIR", str(tmp_path))
    monkeypatch.setattr(image_service, "_download_photo", AsyncMock(side_effect=[photo_bytes("blue"), photo_bytes("red")]))
    response = httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(photo_bytes("black")).decode()}]})
    edit = AsyncMock(return_value=SimpleNamespace(http_response=response))

    @asynccontextmanager
    async def client(config):
        yield SimpleNamespace(images=SimpleNamespace(with_raw_response=SimpleNamespace(edit=edit)))

    monkeypatch.setattr(image_service, "_image_api_client", client)
    # Run the real SDK call assembly with fake downloads, then intercept storage.
    async def store(first, sphere, *, postcard_text, postcard_mode, **kwargs):
        config = SimpleNamespace(image_api_key="test-key", image_model="gpt-image-1", image_quality="high",
                                 private_media_enabled=False)
        await image_service._generate_image_bytes(first, sphere, config, **kwargs)
        assert postcard_text == "С Новым годом!"
        assert postcard_mode == "newyear_card"
        return [RESULT]

    monkeypatch.setattr(image_service, "_generate_and_store", store)
    result = await image_service.generate_newyear_card(
        (FIRST, SECOND), "luxury_tree", CardGroup(2, "children"), card_text="С Новым годом!",
    )
    assert result == [RESULT]
    request = edit.await_args.kwargs
    assert [item[0] for item in request["image"]] == ["identity-1.jpg", "identity-2.jpg", "christmas-style.png"]
    assert request["image"][-1] == ("christmas-style.png", style, "image/png")
    assert request["size"] == "1024x1536"
    prompt = request["prompt"]
    assert "Faithfully reproduce the glass Christmas tree" in prompt
    assert "transparent faceted construction" in prompt
    assert "crystalline decorations and warm golden illumination" in prompt
    assert "Do not replace it with a fir" in prompt
    assert "Center the glass tree directly behind the person or group" in prompt
    assert "entire tree visible from tip to base in the final crop" in prompt
    assert "Remove all presents and gift boxes" in prompt
    assert "marble palace interior, composition, clothing and lighting" in prompt
    assert "off-center" not in prompt and "a few gift boxes" not in prompt
    assert "С Новым годом!" not in request["prompt"]


async def test_prompt_only_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(__import__("newyear_cards"), "REFERENCE_DIRECTORY", tmp_path)
    monkeypatch.delenv("NEWYEAR_CARD_REFERENCES_DIR", raising=False)
    store = AsyncMock(return_value=[RESULT])
    monkeypatch.setattr(image_service, "_generate_and_store", store)
    await image_service.generate_newyear_card((FIRST,), "stage_stars", CardGroup(1, "teen"))
    request = store.await_args.kwargs
    assert request["identity_reference_urls"] == ()
    assert request["local_style_reference"] is None
    assert request["postcard_text"] is None
    assert "No separate style image is supplied" in request["prompt_override"]


def test_solo_hands_are_relaxed_for_every_template():
    pose = (
        "Both arms hang naturally and freely along the sides of the body. Relaxed shoulders, "
        "natural hands and fingers. Do not clasp hands in front of the body, cross arms or hide "
        "hands behind the back."
    )
    for template in TEMPLATES:
        assert pose in build_prompt(template, CardGroup(1, "adult_or_mixed"), 1, has_style_reference=True)
        for count in (2, 3, 6):
            assert pose not in build_prompt(template, CardGroup(count, "adult_or_mixed"), 1, has_style_reference=True)
    assert "look or gesture between them" in CardGroup(2, "adult_or_mixed").composition
    assert "natural perspective" in CardGroup(6, "adult_or_mixed").composition


def test_staircase_interior_overrides_reference_decorations():
    prompt = build_prompt("grand_staircase", CardGroup(2, "adult_or_mixed"), 1, has_style_reference=True)
    assert "burgundy carpet runner, matte gold railings and matte gold architectural details" in prompt
    assert "warm, refined, softly diffused lighting" in prompt
    assert "free of Christmas ornaments, baubles, garlands, tinsel, glitter and any sparkling decorations" in prompt
    assert "take precedence over decorative elements in the style reference" in prompt
    assert "formal palace atmosphere and festive clothing" in prompt
    assert "large gold Christmas ornaments" not in prompt


def test_newyear_light_font_supports_cyrillic_and_other_cards_keep_bold_font():
    newyear_font = image_service._postcard_font(64, newyear=True)
    usual_font = image_service._postcard_font(64)
    assert newyear_font.getname() == ("Cormorant Garamond", "Light")
    assert usual_font.getname() == ("DejaVu Sans", "Bold")
    missing_glyph = bytes(newyear_font.getmask("\U0010FFFF"))
    for letter in "ЖёЯй":
        glyph = newyear_font.getmask(letter)
        assert any(glyph) and bytes(glyph) != missing_glyph
        assert sum(glyph) < sum(usual_font.getmask(letter))


@pytest.mark.parametrize("bottom,top", [
    ("#f0e2cd", "#362a40"),
    ("#362a40", "#f0e2cd"),
])
def test_greeting_fits_bottom_of_final_crop_with_colored_emoji(bottom, top):
    source = Image.new("RGB", (1023, 1536), bottom)
    draw = ImageDraw.Draw(source)
    draw.rectangle((0, 0, 1022, 1120), fill=top)
    # Synthetic stand-ins for the tree tip, people and tree base within the prompt's safe frame.
    landmarks = ((511, 108), (300, 490), (511, 1120))
    for point in landmarks:
        draw.point(point, fill="gold")
    buffer = BytesIO()
    source.save(buffer, "PNG")
    cropped = image_service._crop_newyear_card(buffer.getvalue())
    long_text = ("Пусть новый год принесёт радость, уют и долгие вечера с близкими! 💙\n"
                 "Мечтайте, смейтесь, вдохновляйтесь и берегите друг друга. ✨\n" + "Ура" * 30)
    long_text = long_text[:image_service.MAX_CARD_TEXT_LENGTH]
    assert len(long_text) == 200
    with Image.open(BytesIO(cropped)) as clean:
        assert clean.size == (1023, 1364)
        zone_top = clean.height - clean.height * TEXT_ZONE_PERCENT // 100
        assert all(clean.getpixel((x, y - 86)) == (255, 215, 0) for x, y in landmarks)
        blue_pixels = []
        for text in ("С Новым годом! 💙", long_text):
            rendered = image_service.add_text_to_image(cropped, text, mode="newyear_card")
            with Image.open(BytesIO(rendered)) as decorated:
                assert decorated.size == clean.size
                box = ImageChops.difference(clean, decorated).getbbox()
                assert box is not None
                assert box[1] >= zone_top
                assert 0.02 <= (clean.height - box[3]) / clean.height <= 0.03
                assert box[0] >= clean.width * 0.05 and box[2] <= clean.width * 0.95
                region = decorated.crop(box)
                colors = {color: count for count, color in region.getcolors(maxcolors=region.width * region.height)}
                assert (232, 199, 122) in colors  # #E8C77A gold on both backgrounds.
                assert (0, 0, 0) not in colors
                blue_pixels.append(sum(count for (r, g, b), count in colors.items()
                                       if b > 180 and r < 70 and 80 < g < 180))
        assert blue_pixels[0] > blue_pixels[1] > 0


async def test_rejected_photo_does_not_offer_completion_until_replaced(credit_db):
    await database.add_credits(USER, 1)
    generator = AsyncMock(side_effect=image_service.ImageModerationError("synthetic"))
    router = handlers.create_router(newyear_card_generator=generator)
    context = MemoryContext(chat_id=321, user_id=USER)
    start = await selected(router, context)
    failure = await tap(router, context, start)
    assert await context.get_state() == NewYearCardStates.photos
    assert (await context.get_data())["newyear_photos"] == []
    assert payloads(failure) == ["back_to_main"]
    assert_home(failure)
    assert (await database.get_user(USER))["balance"] == 1
    replacement = await message(router, context, "collect_newyear_photos", photos=(FIRST,))
    assert any(button.text == "Фото загружены" for button in buttons(replacement))


async def test_router_launch_retry_and_repeat_use_exact_credit_counts(credit_db, monkeypatch):
    await database.add_credits(USER, 2)
    generator = AsyncMock(side_effect=[
        image_service.GenerationTimeoutError("fake timeout"), [RESULT], [RESULT],
    ])
    attachment = AttachmentUpload(type="image", payload={"token": "mock-image"})
    upload = AsyncMock(side_effect=[RuntimeError("mock send failure"), attachment, attachment])
    monkeypatch.setattr(handlers, "upload_image_for_max", upload)
    router = handlers.create_router(newyear_card_generator=generator)
    context = MemoryContext(chat_id=321, user_id=USER)
    start = await selected(router, context)
    assert (await database.get_user(USER))["balance"] == 2

    failure = await tap(router, context, start)
    assert (await database.get_user(USER))["balance"] == 2
    assert await context.get_state() == NewYearCardStates.ready
    assert_home(failure)
    retry = next(p for p in payloads(failure) if ":retry:" in p)
    await tap(router, context, start)  # Stale button after the first provider call.
    assert generator.await_count == 1

    delivery_failed = await tap(router, context, retry)
    assert (await database.get_user(USER))["balance"] == 1
    assert await context.get_state() == NewYearCardStates.delivery
    assert_home(delivery_failed)
    send = next(p for p in payloads(delivery_failed) if ":deliver:" in p)
    delivered = await tap(router, context, send)
    assert_home(delivered)
    assert (await database.get_user(USER))["balance"] == 1
    assert generator.await_count == 2
    repeat = next(p for p in payloads(delivered) if ":repeat:" in p)
    await tap(router, context, repeat)
    await tap(router, context, repeat)
    assert await context.get_state() == NewYearCardStates.delivered
    assert generator.await_count == 3
    assert (await database.get_user(USER))["balance"] == 0
    assert all(call.args == ((FIRST, SECOND), TEMPLATE, CardGroup(3, "adult_or_mixed"))
               and call.kwargs["card_text"] is None for call in generator.await_args_list)
    group = CardGroup(3, "adult_or_mixed")
    counters = await database.get_all_counters()
    assert counters[OPEN_EVENT] == counters[event_key(CHOOSE_EVENT, TEMPLATE)] == 1
    assert counters[event_key(START_EVENT, TEMPLATE, group)] == 3
    assert counters[event_key(SUCCESS_EVENT, TEMPLATE, group)] == 2
    assert counters[event_key(REGENERATE_EVENT, TEMPLATE, group)] == 1
    assert counters[event_key(FAILED_EVENT, TEMPLATE, group, error="timeout")] == 1
    assert counters["gen_newyear_card"] == 2


async def test_no_credit_resume_and_stats_admin_view(credit_db, monkeypatch, sales_payments):
    from test_emergency_hold import make_message

    await database.mark_free_trial_used(USER)
    generator = AsyncMock(return_value=[RESULT])
    monkeypatch.setattr(handlers, "upload_image_for_max", AsyncMock(return_value=AttachmentUpload(
        type="image", payload={"token": "mock-image"},
    )))
    router = handlers.create_router(newyear_card_generator=generator, admin_user_id=999, payments=sales_payments)
    context = MemoryContext(chat_id=321, user_id=USER)
    await selected(router, context, "luxury_tree", count=2, age="teen")
    pending = await message(router, context, "collect_newyear_caption", text="С Новым годом! 🎄")
    generator.assert_not_awaited()
    assert "buy_1" in payloads(pending)
    assert_home(pending)
    resume = next(p for p in payloads(pending) if ":retry:" in p)
    sale = await tap(router, context, 'buy_1')
    assert resume in payloads(sale)
    issued = sales_payments._request_payment_link.await_args.args[0]['order_id']
    order = await database.get_payment_order(issued)
    assert (await deliver_webhook(sales_payments, order)).status == 200
    assert (await deliver_webhook(sales_payments, order)).status == 200
    assert (await database.get_user(USER))['balance'] == 1
    start = make_event()
    await function(router, 'start')(make_message(start.bot, '/start', user=USER), context)
    assert resume in payloads(start)
    assert_home(start)
    assert (await context.get_data())['newyear_photos'] == [FIRST, SECOND]
    await tap(router, context, resume)
    assert generator.await_args.kwargs["card_text"] == "С Новым годом! 🎄"
    assert (await database.get_user(USER))["balance"] == 0
    admin = make_event(text="/stats", sender=999)
    await function(router, "stats")(admin)
    reports = "\n".join(call.kwargs["text"] for call in admin.bot.send_message.await_args_list)
    assert "🎄 Новогодние открытки" in reports and "У роскошной ёлки" in reports
    assert "покупок пакетов 1" in reports


async def test_legacy_and_expired_choices_are_not_attributed(credit_db):
    await database.create_payment_order("before-choice", USER, 1, 9900, "Одна генерация")
    await database.record_newyear_card_activity(USER, "grand_staircase")
    async with aiosqlite.connect(database.DATABASE_PATH) as db:
        await db.execute("UPDATE newyear_card_intents SET selected_at = datetime('now', '-25 hours')")
        await db.commit()
    await database.create_payment_order("after-expiry", USER, 1, 9900, "Одна генерация")
    for number in ("before-choice", "after-expiry"):
        assert (await database.get_payment_order(number))["newyear_card_template"] is None
        await database.add_credits(USER, 1, payment_order_id=number, provider_payment_id=number)
    counters = await database.get_all_counters()
    assert all(not key.startswith(PURCHASE_EVENT) for key in counters)
    assert "Парадная лестница" in report(counters)


async def test_missing_configured_style_stops_before_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("NEWYEAR_CARD_REFERENCES_DIR", str(tmp_path))
    store = AsyncMock()
    monkeypatch.setattr(image_service, "_generate_and_store", store)
    with pytest.raises(image_service.GenerationNotConfigured, match="Референс"):
        await image_service.generate_newyear_card((FIRST,), "luxury_tree", CardGroup(2, "children"))
    store.assert_not_awaited()


async def test_cards_do_not_accept_photos_or_start_in_group_chats(credit_db):
    generator = AsyncMock()
    router = handlers.create_router(newyear_card_generator=generator)
    context = MemoryContext(chat_id=321, user_id=USER)
    opened = await tap(router, context, OPEN_EVENT, chat_type="chat")
    assert "newyear_template:stage_stars" in payloads(opened)
    await tap(router, context, "newyear_template:stage_stars", chat_type="chat")
    assert await context.get_state() != NewYearCardStates.photos
    assert await context.get_data() == {}
    generator.assert_not_awaited()
    assert OPEN_EVENT not in await database.get_all_counters()


def test_installer_preserves_original_bytes_and_rejects_replacement(tmp_path, monkeypatch):
    from zipfile import ZipFile
    import install_newyear_references as installer

    archive = tmp_path / 'originals.zip'
    directory = tmp_path / 'refs'
    original = {key: photo_bytes(color) for key, color in zip(TEMPLATES, ('blue', 'green', 'red'))}
    manifest = {key: (f'upload-{index}.png', sha256(data).hexdigest())
                for index, (key, data) in enumerate(original.items())}
    monkeypatch.setattr(installer, 'ORIGINALS', manifest)
    with ZipFile(archive, 'w') as archive_file:
        for key, data in original.items():
            archive_file.writestr(manifest[key][0], data)
    assert installer.install(archive, directory) == 3
    assert installer.install(archive, directory) == 3
    assert {key: (directory / f'{key}.png').read_bytes() for key in original} == original

    (directory / 'luxury_tree.png').write_bytes(b'existing different reference')
    with pytest.raises(ValueError, match='другой файл'):
        installer.install(archive, directory)
    assert (directory / 'luxury_tree.png').read_bytes() == b'existing different reference'

    with ZipFile(archive, 'w') as archive_file:
        for key, data in original.items():
            archive_file.writestr(manifest[key][0], data + b'altered')
    fresh = tmp_path / 'fresh'
    with pytest.raises(ValueError, match='SHA-256'):
        installer.install(archive, fresh)
    assert not fresh.exists()


@pytest.mark.usefixtures('credit_db')
async def test_newyear_private_reads_and_uploads_use_postcards_owner_scope(private_env, tmp_path, monkeypatch):
    from dataclasses import replace
    from config import Config
    from media_policy import current_policy
    import private_media as pm

    original_config, s3, owner, store = private_env
    source = store.put(photo_bytes('blue'), 'image/png', owner, operation_id='newyear-synthetic-source')
    config = replace(original_config, private_media_enabled=False, private_media_products=frozenset({'postcards'}),
                     image_api_key='synthetic-key', image_model='synthetic-model')
    monkeypatch.setattr(Config, 'from_env', classmethod(lambda cls:config))
    monkeypatch.setenv('PRIVATE_MEDIA_PRODUCTS', 'postcards')
    monkeypatch.setenv('PRIVATE_MEDIA_ENABLED', 'false')
    monkeypatch.setenv('NEWYEAR_CARD_REFERENCES_DIR', str(tmp_path))
    style = photo_bytes('gold')
    (tmp_path / 'stage_stars.png').write_bytes(style)
    response = httpx.Response(200, json={"data":[{"b64_json":base64.b64encode(photo_bytes('black')).decode()}]})
    edit = AsyncMock(return_value=SimpleNamespace(http_response=response))

    @asynccontextmanager
    async def client(config):
        yield SimpleNamespace(images=SimpleNamespace(with_raw_response=SimpleNamespace(edit=edit)))

    monkeypatch.setattr(image_service, '_image_api_client', client)
    context = MemoryContext(chat_id=321, user_id=1)
    await context.update_data(mode='newyear_card', newyear_template='stage_stars', newyear_photos=[source])
    event = make_event(sender=1)
    event.bot.upload_media = AsyncMock(return_value=AttachmentUpload(type='image', payload={'token':'mock'}))

    async def generate(event, data):
        assert current_policy().product == 'postcards' and current_policy().mode == 'private'
        assert pm.current_access().owner == owner.owner
        result, = await image_service.generate_newyear_card((source,), 'stage_stars', CardGroup(1, 'children'))
        assert pm.is_private(result)
        await image_service.upload_image_for_max(event.bot, result)
        return result

    result = await pm.MediaScopeMiddleware()(generate, event, {'_memory_context':context})
    assert s3.puts == 2
    event.bot.upload_media.assert_awaited_once()
    assert edit.await_args.kwargs['image'][-1] == ('christmas-style.png', style, 'image/png')
    with pytest.raises(pm.MediaAccessDenied):
        store.read(result, pm.Access(pm.Owner('max', '2')))


async def test_closed_legacy_card_reuses_owner_result_after_upload_failure(credit_db, monkeypatch):
    from private_media import Access, Owner, media_scope
    import legacy_image_storage

    monkeypatch.setenv('BOTMAX_LEGACY_AUTH_IMAGES', 'true')
    monkeypatch.setenv('MAX_BOT_TOKEN', 'synthetic')
    monkeypatch.setenv('STORAGE_BUCKET', 'vision-board-bot-images')
    monkeypatch.delenv('STORAGE_PUBLIC_BASE_URL', raising=False)
    source = f'https://storage.yandexcloud.net/vision-board-bot-images/vision-boards/{"a" * 32}.png'
    generator = AsyncMock(return_value=[source])
    try_read = Mock(side_effect=[OSError('synthetic transient S3 error'), photo_bytes('black')])
    monkeypatch.setattr(legacy_image_storage, 'read_delivery', try_read)
    create = make_event

    def with_upload(**kwargs):
        event = create(**kwargs)
        event.bot.upload_media = AsyncMock(return_value=AttachmentUpload(type='image', payload={'token': 'image'}))
        return event

    monkeypatch.setitem(globals(), 'make_event', with_upload)
    await database.add_credits(USER, 1)
    router = handlers.create_router(newyear_card_generator=generator)
    context = MemoryContext(chat_id=321, user_id=USER)
    with media_scope(Access(Owner('max', str(USER)))):
        start = await selected(router, context)
        failure = await tap(router, context, start)
        assert await context.get_state() == NewYearCardStates.delivery
        assert (await database.get_user(USER))['balance'] == 0
        assert_home(failure)
        retry = next(p for p in payloads(failure) if ':deliver:' in p)
        delivered = await tap(router, context, retry)
    assert await context.get_state() == NewYearCardStates.delivered
    assert (await database.get_user(USER))['balance'] == 0
    assert source not in str(delivered.bot.send_message.await_args_list)
    delivered.bot.upload_media.assert_awaited_once()
    generator.assert_awaited_once()


@pytest.mark.parametrize('template', tuple(TEMPLATES))
async def test_commercial_newyear_generates_and_redelivers_with_mixed_case_metadata(
    template, credit_db, live, tmp_path, monkeypatch,
):
    from private_media import Access, Owner, media_scope
    import legacy_media

    _, store = live
    monkeypatch.setenv('BOTMAX_LEGACY_AUTH_IMAGES', 'true')
    monkeypatch.setenv('NEWYEAR_CARD_REFERENCES_DIR', str(tmp_path))
    monkeypatch.setattr(handlers, 'EXAMPLES_DIR', tmp_path / 'unused-examples')
    style = photo_bytes('blue')
    (tmp_path / f'{template}.png').write_bytes(style)
    head = store.head_object

    def mixed_case_head(**kwargs):
        response = head(**kwargs)
        response['Metadata'] = {name.title(): value for name, value in response['Metadata'].items()}
        return response

    monkeypatch.setattr(store, 'head_object', mixed_case_head)
    result_image = photo_bytes('green')
    edit = AsyncMock(return_value=SimpleNamespace(http_response=httpx.Response(
        200, json={'data': [{'b64_json': base64.b64encode(result_image).decode()}]},
    )))

    @asynccontextmanager
    async def openai_stub(config):
        yield SimpleNamespace(images=SimpleNamespace(with_raw_response=SimpleNamespace(edit=edit)))

    download = image_service._download_photo

    async def max_download(session, url, **kwargs):
        if url == FIRST:
            return photo_bytes('red')
        return await download(session, url, **kwargs)

    monkeypatch.setattr(image_service, '_download_photo', max_download)
    monkeypatch.setattr(image_service, '_image_api_client', openai_stub)
    upload = AsyncMock(side_effect=[RuntimeError('synthetic MAX upload failure'),
                                    AttachmentUpload(type='image', payload={'token': 'postcard'})])
    create = make_event

    def with_upload(**kwargs):
        event = create(**kwargs)
        event.bot.upload_media = upload
        return event

    monkeypatch.setitem(globals(), 'make_event', with_upload)
    await database.add_credits(USER, 1)
    context = MemoryContext(chat_id=321, user_id=USER)
    router = handlers.create_router()
    with media_scope(Access(Owner('max', str(USER)))):
        menu = await tap(router, context, 'sub_ny')
        assert f'newyear_template:{template}' in payloads(menu)
        await tap(router, context, f'newyear_template:{template}')
        saved = await message(router, context, 'collect_newyear_photos', photos=(FIRST,))
        ref, = (await context.get_data())['newyear_photos']
        assert legacy_media.is_bucket_url(ref)
        await tap(router, context, payloads(saved)[0])
        count = await message(router, context, 'collect_newyear_group', text='6')
        ready = await tap(router, context, next(p for p in payloads(count) if 'adult_or_mixed' in p))
        failed = await tap(router, context, next(p for p in payloads(ready) if ':generate:' in p))
        assert await context.get_state() == NewYearCardStates.delivery
        assert (await database.get_user(USER))['balance'] == 0
        result = (await context.get_data())['newyear_result']
        delivered = await tap(router, context, next(p for p in payloads(failed) if ':deliver:' in p))
    assert await context.get_state() == NewYearCardStates.delivered
    assert (await context.get_data())['newyear_result'] == result
    assert (await database.get_user(USER))['balance'] == 0
    assert edit.await_args.kwargs['image'][-1] == ('christmas-style.png', style, 'image/png')
    assert 'exactly 6 distinct people' in edit.await_args.kwargs['prompt']
    edit.assert_awaited_once()
    assert upload.await_count == 2
    assert any(p.startswith(legacy_media.DOWNLOAD) for p in payloads(delivered))
    assert 'storage.yandexcloud' not in str(delivered.bot.send_message.await_args_list)


async def test_newyear_rejects_seventh_photo_and_preserves_successful_uploads(credit_db, monkeypatch):
    import newyear_card_flow

    photos = tuple(f'https://photos.example/{index}.png' for index in range(7))
    retain = AsyncMock(side_effect=[TimeoutError('synthetic'), photos[0], TimeoutError('synthetic'), *photos[1:6]])
    monkeypatch.setattr(newyear_card_flow, 'retain_image_url', retain)
    router = handlers.create_router()
    context = MemoryContext(chat_id=321, user_id=USER)
    await tap(router, context, 'newyear_template:stage_stars')
    overflow = await message(router, context, 'collect_newyear_photos', photos=photos)
    assert 'до 6 фото' in overflow.bot.send_message.await_args.kwargs['text']
    retain.assert_not_awaited()
    unsaved = await message(router, context, 'collect_newyear_photos', photos=(photos[0],))
    assert (await context.get_data())['newyear_photos'] == []
    assert payloads(unsaved) == ["back_to_main"]
    assert_home(unsaved)
    failed = await message(router, context, 'collect_newyear_photos', photos=photos[:2])
    assert 'недостающие фото' in failed.bot.send_message.await_args.kwargs['text']
    assert (await context.get_data())['newyear_photos'] == [photos[0]]
    assert any(button.text == "Фото загружены" for button in buttons(failed))
    assert_home(failed)
    saved = await message(router, context, 'collect_newyear_photos', photos=photos[:6])
    assert (await context.get_data())['newyear_photos'] == list(photos[:6])
    home = await tap(router, context, payloads(saved)[-1])
    assert 'cat_cards' in payloads(home)
    assert 'newyear_session' not in await context.get_data()


async def test_newyear_admin_generates_without_credit(credit_db, monkeypatch):
    await database.mark_free_trial_used(USER)
    generator = AsyncMock(return_value=[RESULT])
    uploader = AsyncMock(return_value=AttachmentUpload(type='image', payload={'token': 'admin-postcard'}))
    monkeypatch.setattr(handlers, 'upload_image_for_max', uploader)
    router = handlers.create_router(newyear_card_generator=generator, admin_user_id=USER)
    context = MemoryContext(chat_id=321, user_id=USER)
    ready = await selected(router, context)
    assert (await database.get_user(USER))['balance'] == 0
    await tap(router, context, ready)
    generator.assert_awaited_once()
    uploader.assert_awaited_once()
    assert (await database.get_user(USER))['balance'] == 0
    assert await context.get_state() == NewYearCardStates.delivered
