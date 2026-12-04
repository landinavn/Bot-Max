"""Share a delivered MAX attachment by forwarding its message."""
from maxapi.types import LinkButton
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

from config import DEFAULT_BOT_LINK

BOT_URL = DEFAULT_BOT_LINK
SHARE_TEXT = "Перешлите сообщение с готовым изображением друзьям прямо в MAX."
RETIRED_SHARE_TEXT = "Эта ссылка на изображение больше недоступна. Вы можете создать свою открытку."


def share_keyboard():
    return InlineKeyboardBuilder().row(LinkButton(text="Открыть бот", url=BOT_URL)).as_markup()
