"""Deterministic, bounded local TEST transport. No network clients."""

import asyncio
from io import BytesIO
from pathlib import Path
from textwrap import wrap

from PIL import Image, ImageDraw, ImageFont, ImageOps

THEMES = {'winter': 'Морозное утро', 'lights': 'Тепло зимних огней'}
PHOTOS = {'snow': ('Зимние горы', 'postcard-snow.webp'), 'paper': ('Ёлка в снегу', 'postcard-tree.webp')}
WISHES = {'warm': 'Пусть новый год принесёт тепло и радость!', 'snow': 'Счастливого Нового года и чудесной зимы!'}
PALETTES = {'winter': ('#172e3b', '#d0e5ea', '#95c6cf'), 'lights': ('#522c39', '#fff0cf', '#dfad72')}


class SyntheticRenderer:
    def __init__(self, fixtures: Path):
        self.fixtures = fixtures

    async def correct(self, wish):
        return WISHES[wish].strip()

    async def generate(self, theme, photo, text):
        return await asyncio.to_thread(self._draw, theme, photo, text)

    def _draw(self, theme, photo, text):
        background, ink, accent = PALETTES[theme]
        card = Image.new('RGB', (720, 900), background)
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle((27, 27, 692, 872), radius=34, outline=accent, width=2)
        draw.rounded_rectangle((43, 43, 676, 856), radius=26, outline=accent, width=1)
        with Image.open(self.fixtures / PHOTOS[photo][1]) as source:
            picture = ImageOps.fit(source.convert('RGB'), (580, 432), method=Image.Resampling.LANCZOS)
        card.paste(picture, (70, 141))
        draw.rectangle((69, 140, 650, 573), outline=accent, width=2)
        draw.text((360, 92), 'С НОВЫМ ГОДОМ', fill=ink, anchor='mm',
                  font=ImageFont.truetype('DejaVuSans-Bold.ttf', 40))
        for line, phrase in enumerate(wrap(text, width=28)):
            draw.text((360, 650 + 42 * line), phrase, fill=ink, anchor='mm',
                      font=ImageFont.truetype('DejaVuSans.ttf', 29))
        draw.text((360, 811), '◆   TEST   ◆', fill=accent, anchor='mm',
                  font=ImageFont.truetype('DejaVuSans.ttf', 17))
        output = BytesIO()
        card.save(output, format='WEBP', quality=88, method=4)
        return output.getvalue()
