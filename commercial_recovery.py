"""Restore the normal router with an explicit allowlist for commercial operations."""

from contextlib import contextmanager
from contextvars import ContextVar
import os
import re

from media_policy import PRODUCTS

SETTING = 'BOTMAX_COMMERCIAL_PRODUCTS'
PROVIDER_SETTING = 'BOTMAX_LEGACY_PROVIDER_TTLS'
NOTICE = 'Услуга пока недоступна. Оплаченные заказы и материалы сохранены.'
ROUTES = {
    'animation': {'piapi-kling'},
    'cartoon': {'piapi-kling', 'heygen-animation'},
    'ded_moroz': {'heygen-avatar', 'heygen-video'},
    'multstudio': {'piapi-kling', 'piapi-kling-avatar', 'heygen-scene', 'heygen-silent'},
}
ALL_ROUTES = frozenset().union(*ROUTES.values())
_PRODUCT = ContextVar('commercial_product', default=None)


@contextmanager
def product_scope(product):
    token = _PRODUCT.set(product)
    try:
        yield
    finally:
        _PRODUCT.reset(token)


def scoped_product():
    return _PRODUCT.get()


def active():
    return SETTING in os.environ


def products():
    return frozenset(name.strip() for name in os.environ.get(SETTING, '').split(',') if name.strip())


def provider_ttls():
    values = {}
    for item in filter(None, os.environ.get(PROVIDER_SETTING, '').split(',')):
        route, _, ttl = item.strip().partition('=')
        if route not in ALL_ROUTES or route in values or not re.fullmatch(r'[0-9]{1,3}', ttl) or not 1 <= int(ttl) <= 900:
            raise ValueError(f'Некорректная запись {PROVIDER_SETTING}.')
        values[route] = int(ttl)
    return values


def validate(config):
    if not active():
        return
    live = products()
    if live - PRODUCTS:
        raise ValueError(f'Неизвестная услуга в {SETTING}.')
    from legacy_media import configured_bucket
    if live and (config.private_media_enabled or not configured_bucket(config)):
        raise ValueError('Услуги требуют авторизованного доступа к закрытому legacy-бакету.')
    verified_routes = provider_ttls().keys() if live else ()
    if any(not ROUTES.get(product, set()) <= verified_routes for product in live):
        raise ValueError('Для включённой услуги отсутствует подтверждённый TTL внешнего провайдера.')


def allowed(product):
    return not active() or product in products()


def credits_available():
    return not active() or bool(products() & {'postcards', 'vision_board'})


def require(product):
    if not allowed(product):
        from private_media import MediaUnavailable
        raise MediaUnavailable(NOTICE)


def require_credits():
    if not credits_available():
        from private_media import MediaUnavailable
        raise MediaUnavailable(NOTICE)


def require_invoice(order_id):
    if not active():
        return
    product_prefixes = (
        (('audio-',), 'song'), (('music_', 'promo_music_card_'), 'musical_card'),
        (('cartoon_', 'promo_cartoon_'), 'cartoon'), (('photo_', 'promo_photo_'), 'photosession'),
        (('animate_',), 'animation'), (('dm_',), 'ded_moroz'),
    )
    for prefixes, product in product_prefixes:
        if isinstance(order_id, str) and order_id.startswith(prefixes):
            require(product)
            return
    if isinstance(order_id, str) and order_id.startswith(('max-', 'promo_111_', 'promo_333_', 'promo_799_')):
        require_credits()
        return
    from private_media import MediaUnavailable
    raise MediaUnavailable(NOTICE)


_ACTION_GROUPS = (
    ('ded_moroz', ('dm_', 'ded_moroz'), {'cat_ded_moroz_family', 'cat_ded_moroz'}),
    ('photosession', ('photo_', 'studio_photo'), {'promo_photo', 'cat_photo'}),
    ('musical_card', ('video_', 'music_', 'musical_'), {'cat_video', 'upsell_music', 'retry_music_checkout',
        'retry_video_song_audio', 'mother_music_broadcast_start', 'audio_video_teacher'}),
    ('animation', ('animate_', 'animation_'), {'cat_animation', 'cat_animate', 'upsell_animate', 'upsell_video'}),
    ('custom_order', ('custom_',), {'cat_cartoon_long'}),
    ('cartoon', ('cartoon_', 'mother_', 'restore_cartoon_', 'avatar_', 'theme_'), {'cat_cartoon', 'promo_cartoon', 'confirm_video_2'}),
    ('song', ('audio_', 'gift_', 'song_product_', 'song_review:', 'song_setup:'), {'cat_audio', 'upsell_song_discount'}),
    ('postcards', ('newyear_', 'mode_'), {'postcard_retry'}),
)


_PRODUCT_COMMANDS = {
    '/dm_test': 'ded_moroz', '/dm_resume': 'ded_moroz',
    '/mother_song_start': 'cartoon', '/mother_minute': 'cartoon', '/mother_resume': 'cartoon',
    '/test_audio_fun_success': 'song', '/test_audio_gift_success': 'song',
}

_READ_ONLY_ENTRY = frozenset({'cat_ded_moroz_family', 'cat_ded_moroz', 'cat_photo', 'cat_video',
                              'cat_animation', 'cat_animate', 'cat_cartoon', 'cat_audio',
                              'custom_order', 'cat_cartoon_long'})

def event_product(payload, state):
    if payload in _READ_ONLY_ENTRY:
        return None
    if payload in {'mode_vision', 'create_poster'}:
        return 'vision_board'
    if (payload == 'promo_music_card' or payload.startswith(('song_product_mode:', 'pcb:action:music_reload:'))
            or (not payload and (state.get('music_reupload_order') or state.get('music_card_request') or state.get('music_saved_reload')))):
        return 'musical_card'
    if payload.startswith('song_product_theme:'):
        return 'cartoon'
    if payload.startswith(('video_song:', 'song_review:', 'song_setup:')):
        if state.get('cartoon_flow') or state.get('cartoon_theme'):
            return 'cartoon'
        if state.get('video_flow'):
            return 'musical_card'
    if payload.startswith(('audio_paid_download:', 'audio_paid_lyrics:', 'audio_paid_instrumental:')) or payload == 'dm_last':
        return None
    for product, prefixes, exact in _ACTION_GROUPS:
        if payload in exact or payload.startswith(prefixes):
            return product
    if not payload or payload == 'more' or payload.startswith('more:'):
        if state.get('animation_order_id'):
            return 'animation'
        if any(key.startswith('custom_') for key in state):
            return 'custom_order'
        if state.get('newyear_session'):
            return 'postcards'
        from media_policy import infer_product
        return infer_product(state)
    return None


class CommercialMiddleware:
    async def __call__(self, handler, event, data):
        if not active():
            return await handler(event, data)
        from maxapi.types import MessageCreated, MessageCallback
        if not isinstance(event, (MessageCreated, MessageCallback)):
            return await handler(event, data)
        message = event.message
        callback = event.callback if isinstance(event, MessageCallback) else None
        payload = getattr(callback, 'payload', '') or ''
        text = (getattr(getattr(message, 'body', None), 'text', None) or '').strip()
        command = text.split(' ', 1)[0].split('@', 1)[0] if callback is None and text.startswith('/') else ''
        if command and command not in _PRODUCT_COMMANDS and command != '/buy':
            return await handler(event, data)
        context = data.get('_memory_context')
        state = await context.get_data() if context is not None else {}
        product = _PRODUCT_COMMANDS.get(command) if command else event_product(payload, state)
        buying_credits = command == '/buy' or payload.startswith('buy_') or payload in {'promo1111_menu', 'help_payment'}
        blocked_promo = payload.startswith('buy_promo_799') and not allowed('animation')
        outside_dialog = product and getattr(getattr(message, 'recipient', None), 'chat_type', None) != 'dialog'
        if (outside_dialog or blocked_promo or (buying_credits and not credits_available())
                or (not buying_credits and product and not allowed(product))):
            user_id = event.get_ids()[1]
            if callback is not None:
                await event.ack(notification=NOTICE)
            elif user_id is not None:
                await event.bot.send_message(user_id=user_id, text=NOTICE)
            return
        with product_scope(product):
            return await handler(event, data)



def real_demo_allowed(name):
    if not active():
        return True
    approved = {value.strip() for value in os.environ.get('BOTMAX_CONFIRMED_REAL_DEMOS', '').split(',')}
    return name in approved
