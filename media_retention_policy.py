"""Versioned storage commitments shared by MAX and Web."""

from datetime import datetime, timezone
import os


MINIMAL_MEDIA_START = 'BOTMAX_MINIMAL_MEDIA_START_UTC'
RESULT_WINDOW = 24 * 60 * 60
LEGACY_MAX_WINDOW = 7 * RESULT_WINDOW
LEGACY_WEB_AUDIO_WINDOW = 3 * RESULT_WINDOW
MAX_NOTICE_PRODUCTS = 'BOTMAX_MEDIA_NOTICE_PRODUCTS'
BEFORE_UPLOAD = ('🔒 Ваши фотографии — только ваши!\n\n'
                 'Мы не храним клиентские фотографии и готовые работы на постоянной основе.\n\n'
                 'Исходные материалы удаляются после завершения необходимой обработки. '
                 'Готовый результат доступен в нашем рабочем хранилище в течение 24 часов после выдачи.\n\n'
                 'Пожалуйста, скачайте и сохраните готовую работу на своё устройство.')
AT_DELIVERY = ('✨ Ваша работа готова!\n\nСкачайте и сохраните её на своё устройство.\n\n'
               '🔒 В целях защиты ваших персональных данных готовые работы удаляются из нашего рабочего '
               'хранилища по окончании 24 часов после выдачи. Доступность вложения в чате зависит от MAX.')
AFTER_REMOVAL = ('Срок хранения этой работы истёк. В целях защиты ваших персональных данных файл удалён из '
                 'нашего хранилища. Если вы сохранили работу, её можно загрузить повторно. '
                 'Если результат не получен или есть претензия к качеству, обратитесь в поддержку с номером заказа.')


def minimal_media_applies(created):
    cutoff = minimal_media_cutoff()
    return cutoff is not None and created >= cutoff


def max_notice_active(product, created):
    verified = {item.strip() for item in os.environ.get(MAX_NOTICE_PRODUCTS, '').split(',')}
    return bool(created is not None and product in verified and os.environ.get('BOTMAX_MEDIA_PERMANENT_DELETE') == 'true'
                and os.environ.get('BOTMAX_MEDIA_RETENTION_LEDGER') and minimal_media_applies(created))


def minimal_media_cutoff():
    value = os.environ.get(MINIMAL_MEDIA_START)
    if not value:
        return None
    cutoff = datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    if cutoff.strftime('%Y-%m-%dT%H:%M:%SZ') != value:
        raise ValueError('The media cutover must be a canonical UTC timestamp')
    return int(cutoff.timestamp())
