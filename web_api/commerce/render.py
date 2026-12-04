"""Deterministic, bounded local TEST transport. No network clients."""

import asyncio
from io import BytesIO
from pathlib import Path
from textwrap import wrap

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .upload_storage import read_checked, thread_call

THEMES = {'winter': 'Морозное утро', 'lights': 'Тепло зимних огней'}
VISION = {'travel': 'Путешествие', 'home': 'Дом', 'career': 'Карьера', 'custom': 'Своё желание'}
PHOTOS = {'snow': ('Зимние горы', 'postcard-snow.webp'), 'paper': ('Ёлка в снегу', 'postcard-tree.webp')}
WISHES = {'warm': 'Пусть новый год принесёт тепло и радость!', 'snow': 'Счастливого Нового года и чудесной зимы!'}
PALETTES = {'winter': ('#172e3b', '#d0e5ea', '#95c6cf'), 'lights': ('#522c39', '#fff0cf', '#dfad72')}


class SyntheticRenderer:
    def __init__(self, fixtures: Path):
        self.fixtures = fixtures
        self.cpu = asyncio.Lock()

    async def correct(self, wish):
        return WISHES[wish].strip()

    async def generate(self, theme, photo, text):
        async with self.cpu:
            return await thread_call(self._draw, theme, self.fixtures / PHOTOS[photo][1], text)

    async def correct_editor(self, wish):
        return wish

    async def generate_vision(self, category, asset, text):
        async with self.cpu:
            return await thread_call(self._draw_editor, 'lights', asset, text, label='КАРТА ЖЕЛАНИЙ')

    async def generate_editor(self, theme, asset, text):
        async with self.cpu:
            return await thread_call(self._draw_editor, theme, asset, text)

    def _draw_editor(self, theme, asset, text, *, label='С НОВЫМ ГОДОМ'):
        with read_checked(asset.path, asset.version) as source:
            return self._draw(theme, source, text, editor=True, label=label)

    def _draw(self, theme, photo, text, *, editor=False, label='С НОВЫМ ГОДОМ'):
        background, ink, accent = PALETTES[theme]
        card = Image.new('RGB', (720, 900), background)
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle((27, 27, 692, 872), radius=34, outline=accent, width=2)
        draw.rounded_rectangle((43, 43, 676, 856), radius=26, outline=accent, width=1)
        with Image.open(photo) as source:
            picture = ImageOps.fit(source.convert('RGB'), (580, 432), method=Image.Resampling.LANCZOS)
        card.paste(picture, (70, 141))
        draw.rectangle((69, 140, 650, 573), outline=accent, width=2)
        draw.text((360, 92), label, fill=ink, anchor='mm',
                  font=ImageFont.truetype('DejaVuSans-Bold.ttf', 40))
        if editor:
            for size in range(29, 8, -1):
                font = ImageFont.truetype('DejaVuSans.ttf', size)
                glyph_width = max(font.getlength(character) for character in set(text) if character != '\n')
                width = int(580 / max(1, glyph_width))
                lines = [line for paragraph in text.split('\n') for line in (wrap(paragraph, width=width) or [''])]
                spacing = size + 3
                if len(lines) * spacing <= 216 and max(font.getlength(line) for line in lines) <= 588:
                    break
            first = 690 - (len(lines) - 1) * spacing / 2
        else:
            font = ImageFont.truetype('DejaVuSans.ttf', 29)
            lines, first, spacing = wrap(text, width=28), 650, 42
        for line, phrase in enumerate(lines):
            draw.text((360, first + line * spacing), phrase, fill=ink, anchor='mm', font=font)
        draw.text((360, 811), '◆   TEST   ◆', fill=accent, anchor='mm',
                  font=ImageFont.truetype('DejaVuSans.ttf', 17))
        output = BytesIO()
        card.save(output, format='WEBP', quality=88, method=4)
        return output.getvalue()
