from contextlib import nullcontext
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from hashlib import sha256
from pathlib import Path
import os
from re import search
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image, ImageChops, ImageDraw
import pytest

from config import POSTCARD_REFERENCE_RULES
from newyear_cards import CardGroup, TEMPLATES, build_prompt
from postcard_caption import PALETTES, caption_zone, render_artwork
from postcard_seasonal import caption_prompt
from web_api.commerce import max_images as target
from web_api.security import APIError

SHORT = "С праздником! ✨"
LONG = "Пусть родные всегда будут рядом.\nПусть дома будет тепло.\nПусть сбываются мечты.\nС праздником!"


def make_png():
    image = Image.new("RGB", (1024, 1536), "#C8AF8E")
    ImageDraw.Draw(image).rectangle((51, 251, 531, 702), fill="#16342C")
    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def baseline():
    path = os.environ.get("PARITY_BASELINE")
    if not path:
        pytest.skip("Set PARITY_BASELINE to the verified pre-install production adapter")
    spec = spec_from_file_location("web_api.commerce.parity_before", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def provider():
    return target.MaxImageProvider(SimpleNamespace(private_media_storage_verified=True, private_media_read_only=False))


async def authorized():
    return True


@pytest.mark.parametrize("name", list(TEMPLATES))
async def test_exact_max_prompt_outside_layout_and_required_reference(monkeypatch, name):
    artwork = make_png()
    adapter = provider()
    send = AsyncMock(return_value=(artwork,))
    validate = Mock()
    monkeypatch.setattr(target, "load_style_reference", lambda _: artwork)
    monkeypatch.setitem(target.REFERENCE_SHA256, name, sha256(artwork).hexdigest())
    monkeypatch.setattr(target.image_service, "_validate_newyear_style_reference", validate)
    monkeypatch.setattr(target.image_service, "_generate_image_bytes", send)
    monkeypatch.setattr(target.image_service, "finish_builder_prompt",
                        Mock(side_effect=AssertionError("MAX reference already has identity rules")))
    monkeypatch.setattr(target, "_verified_bytes", lambda _: artwork)
    monkeypatch.setattr(target, "generation_scope", lambda *args: nullcontext())
    group = CardGroup(2, "adult_or_mixed")
    original = build_prompt(name, group, 1, has_style_reference=True)
    layout_start = "Extend the natural floor below the subjects "
    layout_end = "Render no text, even in the reserved area. " + TEMPLATES[name].text_zone
    head = original.split(layout_start)[0]
    tail = original.split(layout_end)[1]

    heights = []
    for greeting in (SHORT, LONG, None):
        result = await adapter.card("owner", "order", "op", event="newyear", sources=(object(),),
                                    people=2, age=group.age_group, greeting=greeting, authorize=authorized,
                                    template="ny_" + name)
        with Image.open(BytesIO(result)) as image:
            assert image.format == "WEBP"
            assert image.size == (1023, 1364)
        supplied = send.await_args.kwargs
        assert supplied["local_style_reference"] == artwork and supplied["identity_images"] == (artwork,)
        actual = supplied["prompt_override"]
        assert actual.startswith(head) and actual.endswith(tail)
        assert POSTCARD_REFERENCE_RULES not in actual
        assert "bottom 24%" not in actual
        if greeting:
            heights.append(int(search(r"(\d+)% of the final image height and", actual)[1]))
            assert greeting not in actual
            assert TEMPLATES[name].text_zone in actual
        else:
            assert "without reserving any space" in actual
    assert heights[0] < heights[1] < 25
    assert send.await_count == validate.call_count == 3


@pytest.mark.parametrize("missing", [None, b"wrong reference", FileNotFoundError("missing")])
async def test_missing_reference_never_enters_provider(monkeypatch, missing):
    loader = Mock(side_effect=missing) if isinstance(missing, Exception) else Mock(return_value=missing)
    monkeypatch.setattr(target, "load_style_reference", loader)
    send = AsyncMock()
    monkeypatch.setattr(target.image_service, "_generate_image_bytes", send)
    with pytest.raises(APIError) as failure:
        await provider().card("owner", "order", "op", event="newyear", template="ny_stage_stars",
                              sources=(object(),), people=1, age="adult_or_mixed", greeting=SHORT,
                              authorize=authorized)
    assert failure.value.code == "newyear_reference_unavailable"
    send.assert_not_awaited()


def test_reference_webp_lossless_under_the_size_cap():
    source = make_png()
    exact_crop = target.image_service._crop_newyear_card(source)
    result = target._finish(source, None, "newyear_card", template="ny_stage_stars")
    assert result[12:16] == b"VP8L"
    with Image.open(BytesIO(exact_crop)) as crop, Image.open(BytesIO(result)) as webp:
        assert ImageChops.difference(crop.convert("RGB"), webp.convert("RGB")).getbbox() is None


def test_reference_encoding_fallback_order_and_existing_cap(monkeypatch):
    source = make_png()
    save = Image.Image.save
    seen = []
    def capture(self, file, format=None, **options):
        if format != "WEBP":
            return save(self, file, format, **options)
        seen.append("lossless" if options.get("lossless") else options["quality"])
        file.write(b"x" * (11 if options.get("quality") != 68 else 10))
    monkeypatch.setattr(target, "OUTPUT_LIMIT", 10)
    monkeypatch.setattr(Image.Image, "save", capture)
    assert len(target._finish(source, SHORT, "newyear_card", template="ny_luxury_tree")) == 10
    assert seen == ["lossless", 100, 95, 92, 88, 78, 68]


async def test_vision_prompt_inputs_and_webp_match_production_byte_for_byte(monkeypatch):
    send = AsyncMock(return_value=(make_png(),))
    monkeypatch.setattr(target.image_service, "_generate_image_bytes", send)
    monkeypatch.setattr(target, "generation_scope", lambda *args: nullcontext())
    monkeypatch.setattr(target, "_verified_bytes", lambda _: b"fixture")
    before = baseline()
    monkeypatch.setattr(before, "generation_scope", lambda *args: nullcontext())
    monkeypatch.setattr(before, "_verified_bytes", lambda _: b"fixture")
    config = SimpleNamespace(private_media_storage_verified=True, private_media_read_only=False)
    legacy, updated = before.MaxImageProvider(config), target.MaxImageProvider(config)
    monkeypatch.setattr(target, "render_artwork", Mock(side_effect=AssertionError("caption applied to vision board")))
    options = dict(source=object(), wish="Горы", authorize=authorized)
    args = ("owner", "order", "op")
    for name, pos, kwargs in (
        ("vision", args, options),
        ("generate_vision", ("travel", object(), "Горы"),
         dict(owner="owner", order="order", operation=SimpleNamespace(key="op"), authorize=authorized)),
    ):
        old = await getattr(legacy, name)(*pos, **kwargs)
        request = send.await_args
        new = await getattr(updated, name)(*pos, **kwargs)
        assert send.await_args == request
        assert new == old


@pytest.mark.parametrize("template", ["mode_ny", "mode_bday_young", "sfamilysnowglobe", "vintagechristmascard", "ussrcalendar2027"])
def test_prompt_and_render_share_layout_for_every_kind(template):
    base = "Greeting card. Keep the bottom third uncluttered for a greeting applied later."
    short, long, none = (caption_prompt(base, text, template) for text in (SHORT, LONG, None))
    assert "bottom third" not in short + long + none
    for greeting, prompt in ((SHORT, short), (LONG, long)):
        center, percent, width = caption_zone(greeting, template)
        assert f"{percent}% of the final image height and {width}% of its width" in prompt
        assert f"{center}% of the final image height" in prompt
        assert greeting not in prompt
    assert caption_zone(SHORT, template)[1] < caption_zone(LONG, template)[1]
    assert ("bottom 41%" in none and "no separate space" in none) if template == "ussrcalendar2027" else "without reserving any space" in none
    image = Image.new("RGB", (1024, 1536), "#C8AF8E")
    result = render_artwork(image, None, template)
    diff = ImageChops.difference(image, result).getbbox()
    assert diff is None or template == "ussrcalendar2027" and diff[1] == round(image.height * .59)


@pytest.mark.parametrize(("color", "index"), [("#101518", 1), ("#FFFFFF", 0)])
def test_contrasting_ink_without_backing_on_uniform_background(color, index):
    image = Image.new("RGB", (1024, 1536), color)
    result = render_artwork(image, "С Рождеством!", "vintagechristmascard")
    from PIL import ImageColor
    ink = ImageColor.getrgb(PALETTES["vintagechristmascard"][index])
    assert any(rgb == ink for _, rgb in result.getcolors(result.width * result.height))
