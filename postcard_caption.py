"""Postcard lettering and a calendar grid applied locally to generated artwork."""

from calendar import Calendar

from PIL import Image, ImageDraw, ImageOps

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


def render_caption(image, text, template):
    validate_card_text(text)
    text, emoji = _color_emoji_slots(text)
    if not emoji:
        # Keep supported lettering if color emoji fonts are unavailable.
        text = _EMOJI_RE.sub("", text)
    if not text.strip():
        return image

    width, height = image.size
    pad_x, pad_y = max(1, round(width * .038)), max(1, round(height * .012))
    max_width = round(width * .84) - 2 * pad_x
    calendar = template == CALENDAR_TEMPLATE
    max_height = round(height * (.13 if calendar else .21)) - 2 * pad_y
    font_max = max(1, height // 22)
    ink, paper = PALETTES.get(template, PLUM)
    composed = image.convert("RGB")
    draw = ImageDraw.Draw(composed, "RGBA")
    spaces = {ord(key): "\u2003" for key in emoji}

    for size in range(font_max, 0, -1):
        font = _postcard_font(size, newyear=bool(template and
                              (template.startswith("ny_") or template == "vintagechristmascard")))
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

    center_y = height * (.51 if calendar else .86)
    x = round((width - right - left) / 2)
    y = round(center_y - (top + bottom) / 2)
    draw.rounded_rectangle(
        (x + left - pad_x, y + top - pad_y, x + right + pad_x, y + bottom + pad_y),
        radius=pad_y, fill=(*bytes.fromhex(paper[1:]), 242),
    )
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
