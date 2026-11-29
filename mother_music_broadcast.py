"""The final-day campaign for the Mother's Day musical card."""
from pathlib import Path

from maxapi.types import CallbackButton
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

import black_friday as friday
import black_friday_broadcast
from mother_broadcast import example_attachment

CAMPAIGN = 'mother_music_friday_final_20261129'
TITLE = '🎵 День мамы'
EXAMPLE = Path(__file__).resolve().parent / 'examples' / 'mother-musical-card.mp4'
TEXT = (
    'Мама никогда не просит подарков 🤍\n\n'
    'Но представь, как она услышит песню, в которой звучит её имя. '
    'В ней — ваши воспоминания и твоё «спасибо» за всё, что она для тебя сделала 🥹\n\n'
    'Подари ей песню, которую захочется слушать снова и снова 🎶\n\n'
    '🎵 Сделай музыкальную открытку для мамы. Посмотри пример в этом сообщении.\n\n'
    '🖤 Сегодня последний день Чёрной пятницы. '
    'Успей оплатить услуги со скидкой до 23:59 по Москве.\n\n'
    'Музыкальную открытку можно оплатить сегодня, а фото загрузить и создать открытку с песней позже, '
    'когда будет удобно. Если заказываешь отдельную песню, бот пришлёт её в чат после оплаты.\n\n'
    '👇 Нажимай «Старт», чтобы сделать подарок маме.'
)


def available():
    return friday.END - 24 * 60 * 60 <= friday.now() < friday.END


async def message(bot):
    video = await example_attachment(bot, path=EXAMPLE)
    keyboard = InlineKeyboardBuilder().row(
        CallbackButton(text='🚀 Старт', payload='mother_music_broadcast_start')).row(
        CallbackButton(text='🏠 Главная страница', payload='back_to_main')).as_markup()
    return TEXT, [video, keyboard]


async def preview(event, *, confirm=False):
    from handlers import _reply
    text, attachments = await message(event.bot)
    if await _reply(event, text, attachments=attachments) is None:
        raise RuntimeError('MAX не подтвердил отправку предпросмотра.')
    if confirm and available():
        keyboard = InlineKeyboardBuilder().row(CallbackButton(
            text='📣 Отправить всем подписчикам', payload='mother_music_broadcast_confirm')).as_markup()
        await _reply(event, 'Предпросмотр рассылки. Нажмите кнопку, чтобы отправить её всем подписчикам.',
                     attachments=[keyboard])
    elif confirm:
        await _reply(event, 'Рассылка доступна 29 ноября до 23:59 по Москве.')


async def send(event, lock):
    await black_friday_broadcast.send(event, lock, campaign=CAMPAIGN, title=TITLE,
                                      available=available, message=message)
