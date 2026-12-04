"""Russian pilot screens and conservative bounds for MAX SDK 1.2.3."""

from maxapi.types import CallbackButton
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

from .models import Action, Permission


MESSAGE_LIMIT = 3500  # UTF-16 units, below the SDK check of len(text) < 4000.
CALLBACK_LIMIT = 64   # Local UTF-8 byte bound, below the SDK's documented 256 characters.
BUTTON_LIMIT = 6
TITLE = 'Конфиденциальность и мои данные'
UNAVAILABLE = 'Реестр согласий временно недоступен. Попробуйте позже.'
NO_DOCUMENT = 'Активный документ недоступен.'
BACK = ('Назад', 'pv:menu')
CANCEL_PHOTO = ('Отказаться и выйти', 'pv:stop')

LABELS = {
    Permission.PERSONAL_DATA: 'Обработка персональных данных',
    Permission.TERMS: 'Оферта сервиса',
    Permission.PHOTO: 'Использование фотографий',
    Permission.THIRD_PARTY_PHOTO: 'Разрешение другого взрослого',
    Permission.CHILD_REPRESENTATIVE: 'Полномочия представителя ребёнка',
    Permission.MARKETING: 'Рекламные уведомления',
    Permission.ANALYTICS: 'Аналитика',
    Permission.PORTFOLIO: 'Публикация в портфолио',
}
DOCUMENTS = tuple(LABELS)
GLOBAL_CHOICES = frozenset({
    Permission.PERSONAL_DATA, Permission.TERMS, Permission.PHOTO, Permission.MARKETING, Permission.ANALYTICS,
})
WITHDRAWALS = (
    Permission.PERSONAL_DATA, Permission.PHOTO, Permission.THIRD_PARTY_PHOTO,
    Permission.CHILD_REPRESENTATIVE, Permission.MARKETING,
)
DECISIONS = {
    Action.GRANT: 'Предоставлено', Action.ACCEPT: 'Оферта принята',
    Action.ATTEST: 'Подтверждение записано', Action.DECLINE: 'Отклонено', Action.REVOKE: 'Отозвано',
}
ATTESTATIONS = {
    Permission.THIRD_PARTY_PHOTO: 'Вы заявляете, что у вас есть разрешение другого взрослого. Бот его не проверяет.',
    Permission.CHILD_REPRESENTATIVE: 'Вы заявляете о полномочиях представителя ребёнка. Бот не проверяет родство или документы.',
}

HOME = (
    ('Мои согласия', 'pv:history'), ('Документы сервиса', 'pv:docs:0'),
    ('Рекламные уведомления', 'pv:ads'), ('Аналитика', 'pv:analytics'),
    ('Отзыв согласия', 'pv:withdraw'), ('Другие настройки', 'pv:other'),
)
PHOTO_CHOICES = (
    ('Моя', 'pv:photo:own'), ('Другого взрослого', 'pv:photo:adult'),
    ('Ребёнка', 'pv:photo:child'), ('Нескольких людей', 'pv:photo:group'), CANCEL_PHOTO,
)
GROUP_CHOICES = (
    ('Только взрослые', 'pv:photo:adults'), ('Взрослые и дети', 'pv:photo:mixed'),
    ('Только дети', 'pv:photo:children'), CANCEL_PHOTO,
)


def units(text: str) -> int:
    return len(text.encode('utf-16-le')) // 2


def document_parts(text: str):
    """Yield exact substrings in order, including whitespace and line breaks."""
    start = size = 0
    for index, character in enumerate(text):
        width = 2 if ord(character) > 0xFFFF else 1
        if size + width > MESSAGE_LIMIT:
            yield text[start:index]
            start, size = index, 0
        size += width
    if start < len(text):
        yield text[start:]


def keyboard(buttons):
    if not buttons:
        return []
    if len(buttons) > BUTTON_LIMIT:
        raise ValueError('Too many privacy buttons.')
    builder = InlineKeyboardBuilder()
    for title, payload in buttons:
        if len(payload.encode('utf-8')) > CALLBACK_LIMIT:
            raise ValueError('Privacy callback exceeds the local limit.')
        builder.row(CallbackButton(text=title, payload=payload))
    return [builder.as_markup()]


def document_button(permission):
    return LABELS[permission], f'pv:doc:{DOCUMENTS.index(permission)}'


def version_caption(document):
    return f'{LABELS[document.kind]}\nВерсия {document.reference.version}\nSHA-256 {document.reference.sha256}'


def summary_line(event):
    day = event.occurred_at.strftime('%d.%m.%Y %H:%M UTC')
    scope = ' · тестовый шаг фото' if event.scope.product is not None else ''
    return f'{LABELS[event.permission]}{scope}\n{DECISIONS[event.action]} · {day} · версия {event.document.version}'
