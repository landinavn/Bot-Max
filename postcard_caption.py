"""Postcard lettering and a calendar grid applied locally to generated artwork."""

from calendar import Calendar
from math import ceil

from PIL import Image, ImageColor, ImageDraw, ImageOps

from image_service import (
    _EMOJI_RE, _color_emoji_layout, _color_emoji_slots, _postcard_font,
    _wrap_card_text, validate_card_text,
)
from postcard_seasonal import CALENDAR_TEMPLATE


PLUM = ("#542039", "#FAEFEF")
PINE = ("#214133", "#FBF2DD")
BLUE = ("#243A56", "#EAF2F9")
BROWN = ("#50321F", "#FBEDDA")
CALENDAR_YEAR = 2027
CALENDAR_TOP = .59
MONTHS_RU = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
             "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
WEEKDAYS_RU = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
PALETTES = {
    CALENDAR_TEMPLATE: ("#762C29", "#FAEACD"),
    "sfamilysnowglobe": BLUE,
    "vintagechristmascard": (PINE[0], "#FAEACD"),
    "mode_ny": BLUE,
    "mode_ny_family": PINE,
    "mode_ny_cozy": BROWN,
    "mode_ny_fairytale": BLUE,
    "mode_ny_elegant": BROWN,
    "ny_stage_stars": PLUM,
    "ny_luxury_tree": PINE,
    "ny_grand_staircase": PLUM,
    "mode_halloween": BROWN,
    "mode_goodmorning": BROWN,
    "mode_teacher": BLUE,
    "mode_coach": BLUE,
}


def _caption_style(template):
    reference = bool(template and template.startswith("ny_"))
    center = .51 if template == CALENDAR_TEMPLATE else .86
    limit = .13 if template == CALENDAR_TEMPLATE else .21
    return reference, center, limit


def _fit_caption(draw, width, height, text, template):
    validate_card_text(text)
    text, emoji = _color_emoji_slots(text)
    reference, center, limit = _caption_style(template)
    special_font = reference or template == "vintagechristmascard"
    font_max = max(1, height // 22)
    if _EMOJI_RE.search(text):
        probe = _postcard_font(font_max, newyear=special_font)
        missing = probe.getmask("\U0010FFFF")
        def supported(match):
            glyph = probe.getmask(match[0])
            return "" if glyph.size == missing.size and bytes(glyph) == bytes(missing) else match[0]
        text = _EMOJI_RE.sub(supported, text)
    if not text.strip():
        return None

    pad_x, pad_y = max(1, round(width * .038)), max(1, round(height * .012))
    max_width = round(width * .84) - 2 * pad_x
    max_height = round(height * limit) - 2 * pad_y
    spaces = {ord(key): "\u2003" for key in emoji}

    for size in range(font_max, 0, -1):
        font = _postcard_font(size, newyear=special_font)
        spacing = max(1, size // 5)
        wrapped = _wrap_card_text(text, draw, font, max_width, spaces=spaces, break_long_words=True)
        if emoji:
            box, lines, icons = _color_emoji_layout(wrapped, draw, font, emoji, spaces, spacing, 0, "center")
        else:
            box = draw.multiline_textbbox((0, 0), wrapped, font=font, spacing=spacing, align="center")
            lines, icons = (), ()
        left, top, right, bottom = box
        if right - left <= max_width and bottom - top <= max_height:
            break
    else:
        raise ValueError("Text cannot fit the postcard")

    x = round((width - right - left) / 2)
    y = round(height * center - (top + bottom) / 2)
    bounds = (x + left - pad_x, y + top - pad_y, x + right + pad_x, y + bottom + pad_y)
    return bounds, pad_y, x, y, wrapped, font, spacing, lines, icons


def caption_zone(text, template):
    if not text:
        return None
    reference, center, _ = _caption_style(template)
    width, height = (1023, 1364) if reference else (1024, 1536)
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    fit = _fit_caption(draw, width, height, text, template)
    if fit is None:
        return None
    (left, top, right, bottom) = fit[0]
    # Give the image model a small guard around the measured artwork, in percentages.
    return round(center * 100), ceil((bottom - top) / height * 100) + 2, ceil((right - left) / width * 100) + 2


def _linear(value):
    value /= 255
    return value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4


def _luminance(rgb):
    return sum(weight * _linear(channel) for weight, channel in zip((.2126, .7152, .0722), rgb))


def _contrast(low, high):
    return (high + .05) / (low + .05)


def _caption_colors(image, bounds, template):
    dark, light = PALETTES.get(template, PLUM)
    dark_lum, light_lum = (_luminance(ImageColor.getrgb(color)) for color in (dark, light))
    sample = image.crop(bounds).resize((20, 12), Image.Resampling.BOX)
    pixels = sample.get_flattened_data() if hasattr(sample, "get_flattened_data") else sample.getdata()
    values = sorted(map(_luminance, pixels))
    darkest, brightest = values[2], values[-3]
    if dark_lum <= darkest and _contrast(dark_lum, darkest) >= 4.5:
        return dark, None
    if brightest <= light_lum and _contrast(brightest, light_lum) >= 4.5:
        return light, None
    return dark, (*ImageColor.getrgb(light), 242)


def render_caption(image, text, template):
    composed = image.convert("RGB")
    draw = ImageDraw.Draw(composed, "RGBA")
    fit = _fit_caption(draw, *composed.size, text, template)
    if fit is None:
        return image
    bounds, radius, x, y, wrapped, font, spacing, lines, icons = fit
    ink, backing = _caption_colors(composed, bounds, template)
    if backing:
        draw.rounded_rectangle(bounds, radius=radius, fill=backing)
    if lines:
        for line_x, baseline, line in lines:
            draw.text((round(x + line_x), round(y + baseline)), line, font=font, anchor="ls", fill=ink)
    else:
        draw.multiline_text((x, y), wrapped, font=font, align="center", spacing=spacing, fill=ink)
    for icon_x, icon_y, glyph, size in icons:
        icon = ImageOps.contain(glyph, (size, size), Image.Resampling.LANCZOS)
        position = (round(x + icon_x + (size - icon.width) / 2),
                    round(y + icon_y + (size - icon.height) / 2))
        composed.paste(icon, position, icon)
    return composed


def render_calendar(image):
    """Build the 2027 calendar from actual dates, with weeks starting on Monday."""
    result = image.convert("RGB")
    draw = ImageDraw.Draw(result)
    width, height = result.size
    top = round(height * CALENDAR_TOP)
    accent, paper = PALETTES[CALENDAR_TEMPLATE]
    ink = "#452D22"
    draw.rectangle((0, top, width, height), fill=paper)
    draw.rectangle((0, top, width, top + max(1, width // 260) - 1), fill=accent)
    year_center = top + height * .029
    year_font = _postcard_font(max(1, width // 24))
    month_font = _postcard_font(max(1, width // 46))
    day_font = _postcard_font(max(1, width // 70))
    draw.text((width / 2, year_center), str(CALENDAR_YEAR), font=year_font, fill=accent, anchor="mm")
    margin = width * .052
    column = (width - 2 * margin) / 3
    first_month = top + height * .055
    row = (height - first_month - height * .013) / 4
    calendar = Calendar()
    for month, name in enumerate(MONTHS_RU, 1):
        block_row, block_column = divmod(month - 1, 3)
        left = margin + column * block_column
        upper = first_month + row * block_row
        draw.text((left + column / 2, upper + row * .12), name, font=month_font, fill=accent, anchor="mm")
        for day, weekday in enumerate(WEEKDAYS_RU):
            x = left + column * (day + .5) / 7
            draw.text((x, upper + row * .30), weekday, font=day_font, fill=accent if day >= 5 else ink,
                      anchor="mm")
        for week_index, week in enumerate(calendar.monthdayscalendar(CALENDAR_YEAR, month)):
            for day, number in enumerate(week):
                if number:
                    x = left + column * (day + .5) / 7
                    y = upper + row * (.42 + week_index * .10)
                    draw.text((x, y), str(number), font=day_font, fill=accent if day >= 5 else ink,
                              anchor="mm")
    return result


def render_artwork(image, text, template):
    result = render_caption(image, text, template) if text else image
    return render_calendar(result) if template == CALENDAR_TEMPLATE else result
