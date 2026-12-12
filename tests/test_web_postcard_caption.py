from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image, ImageChops, ImageColor

from web_api.commerce import max_images
from postcard_caption import PALETTES, render_caption
from web_api.commerce.upload_storage import version


@pytest.mark.parametrize("background", ["#191A28", "#EEE4CA"])
def test_adaptive_centered_caption(background):
    image = Image.new("RGB", (1024, 1536), background)
    short = render_caption(image, "С Рождеством!", "vintagechristmascard")
    long = render_caption(image, "С Рождеством!\nЖелаю тепла и радости\nПусть близкие будут рядом!", "vintagechristmascard")
    snow = render_caption(image, "С Рождеством!", "mode_ny")
    short_box = ImageChops.difference(short, image).getbbox()
    long_box = ImageChops.difference(long, image).getbbox()
    assert short_box and long_box
    assert 0 < short_box[3] - short_box[1] < long_box[3] - long_box[1] < image.height * .22
    for box in (short_box, long_box):
        assert abs((box[1] + box[3]) / 2 - image.height * .86) <= 2
        assert abs((box[0] + box[2]) / 2 - image.width / 2) <= 2
    for template, result in (("vintagechristmascard", short), ("mode_ny", snow)):
        ink = ImageColor.getrgb(PALETTES[template][1 if background == "#191A28" else 0])
        crop = result.crop(short_box)
        assert any(color == ink for _, color in crop.getcolors(crop.width * crop.height))


@pytest.mark.parametrize("greeting", ["Счастливого Рождества! 🎄", None])
async def test_real_web_adapter_uses_christmas_prompt_and_keeps_greeting_local(tmp_path, monkeypatch, greeting):
    seen = []
    picture = BytesIO()
    Image.new("RGB", (1024, 1536), "#C8AF8E").save(picture, format="PNG")
    png = picture.getvalue()
    path = tmp_path / "source.png"
    path.write_bytes(png)
    path.chmod(0o600)
    source = SimpleNamespace(kind="image", path=path, size=len(png), sha256=sha256(png).hexdigest(),
                             version=version(path.stat()))
    config = SimpleNamespace(private_media_storage_verified=True, private_media_read_only=False)

    async def authorize():
        return True

    async def provider(*args, prompt_override, identity_images, **kwargs):
        assert args[2] is config
        assert identity_images == (png,)
        assert kwargs["authorize"] is authorize
        seen.append(prompt_override)
        return (png,)

    monkeypatch.setattr(max_images, "generation_scope", lambda *args: nullcontext())
    monkeypatch.setattr(max_images.image_service, "_generate_image_bytes", provider)
    assert max_images.builder_catalog()["templates"]["christmas"] == (
        ("Винтажное Рождество", "vintagechristmascard"),)
    result = await max_images.MaxImageProvider(config).generate_builder(
        {"event": "christmas", "template": "vintagechristmascard"},
        (source,), greeting, owner="owner", order="order", operation=SimpleNamespace(key="operation"),
        authorize=authorize,
    )
    assert len(seen) == 1
    assert all(term in seen[0] for term in ("vintage Christmas", "fireplace", "stockings", "wreath",
                                           "candlelight", "evergreen and ivory cream"))
    if greeting:
        assert greeting not in seen[0]
        assert "centered at 86%" in seen[0]
    else:
        assert "without reserving any space" in seen[0]
    with Image.open(BytesIO(result)) as output:
        assert output.size == (1024, 1536)
        from PIL import ImageStat
        lower = output.crop((100, 1170, 924, 1480)).convert("L")
        assert (ImageStat.Stat(lower).stddev[0] > 4) == bool(greeting)


def test_web_layout_replaces_large_legacy_blank_space():
    prompt = max_images.card_design("newyear", has_photo=True, template="mode_ny")
    updated = max_images.caption_prompt(prompt, "Короткий текст")
    assert "large empty space" not in updated
    assert "bottom third" not in updated
    assert "centered at 86%" in updated
    assert "Короткий текст" not in updated


def test_calendar_prints_2027_dates_with_monday_first(monkeypatch):
    from PIL import ImageDraw
    from postcard_caption import CALENDAR_TOP, MONTHS_RU, render_calendar

    drawn = []
    draw_text = ImageDraw.ImageDraw.text

    def track(draw, xy, text, *args, **kwargs):
        drawn.append((xy, text))
        return draw_text(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", track)
    image = Image.new("RGB", (1024, 1536), "#C8AF8E")
    result = render_calendar(image)
    assert ImageChops.difference(result, image).getbbox()[1] == round(image.height * CALENDAR_TOP)
    text = [word for _, word in drawn]
    month_markers = [text.index(month) for month in MONTHS_RU] + [len(text)]
    assert text[0] == "2027"
    days = [drawn[a + 8:b] for a, b in zip(month_markers, month_markers[1:])]
    assert [len(month) for month in days] == [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    assert days[0][0][0][0] == drawn[month_markers[0] + 5][0][0]
    assert days[-1][-1][0][0] == drawn[month_markers[-2] + 5][0][0]
    assert days[-1][-1][1] == "31"
    with_greeting = render_caption(image, "С Новым 2027 годом!", "ussrcalendar2027")
    assert ImageChops.difference(with_greeting, image).getbbox()[3] < round(image.height * CALENDAR_TOP)


@pytest.mark.parametrize(("template", "terms"), [
    ("ussrcalendar2027", ("Soviet-era retro", "lithographic grain", "bottom 41%")),
    ("sfamilysnowglobe", ("inside one large clear glass", "wooden pedestal", "Do not place any participant outside")),
])
def test_added_templates_are_catalogued_and_have_distinct_art_directions(template, terms):
    choices = dict((key, title) for title, key in max_images.builder_catalog()["templates"]["newyear"])
    assert template in choices
    draft_prompt = max_images.card_design("newyear", has_photo=True, template=template)
    final_prompt = max_images.caption_prompt(draft_prompt, None, template)
    assert all(term in final_prompt for term in terms)
