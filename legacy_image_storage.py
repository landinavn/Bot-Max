"""Authenticated delivery of bot-generated images from the closed legacy bucket."""

import os
import re
from contextlib import closing, contextmanager
from contextvars import ContextVar

from config import Config
from legacy_photo_recovery import signed_legacy_sdk
from private_media import MediaAccessDenied, current_access
from private_media_migration import legacy_key, read_legacy_object

_BUCKET = 'vision-board-bot-images'
_GENERATED = re.compile(r'vision-boards/[a-f0-9]{32}\.png').fullmatch
_delivery = ContextVar('legacy_image_delivery', default=None)


def enabled():
    return os.environ.get('BOTMAX_LEGACY_AUTH_IMAGES', '').strip().lower() == 'true'


def image_key(config, reference):
    if config.storage_bucket != _BUCKET:
        return None
    key = legacy_key(config, reference)
    return key if key and _GENERATED(key) else None


def uses_attachment(reference):
    return enabled() and bool(image_key(Config.from_env(), reference))


@contextmanager
def owned_delivery(reference, user_id):
    """Use only with result fields written by the bot in the owner's dialog FSM."""
    if not uses_attachment(reference):
        yield
        return
    owner = current_access().owner
    if owner is None or owner.namespace != 'max' or owner.identifier != str(user_id):
        raise MediaAccessDenied('Legacy image delivery requires its authenticated owner')
    token = _delivery.set(reference)
    try:
        yield
    finally:
        _delivery.reset(token)


def read_delivery(reference, limit):
    # Never turn a URL from a shared token, a provider response or user text into an authenticated GET.
    if _delivery.get() != reference:
        raise MediaAccessDenied('Legacy image is outside the owner delivery scope')
    config = Config.from_env()
    key = image_key(config, reference)
    if key is None:
        raise MediaAccessDenied('Unexpected legacy image locator')
    with closing(signed_legacy_sdk(config)) as sdk:
        return read_legacy_object(config, key, sdk, expected_mime='image/png', limit=limit)[0]
