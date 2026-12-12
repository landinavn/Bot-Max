"""Verify or re-deliver an already issued paid photo slot through authenticated S3."""

import argparse
import asyncio
from contextlib import closing
from getpass import getpass
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
import sys

from emergency_hold import claim_attempt
from private_media import MediaUnavailable
from private_media_migration import legacy_key, read_legacy_object

_GENERATED_PHOTO = re.compile(r'vision-boards/[a-f0-9]{32}\.png').fullmatch
_LEGACY_BUCKET = 'vision-board-bot-images'


def saved_photo(database_path, config, order_id, slot):
    if config.storage_bucket != _LEGACY_BUCKET:
        raise MediaUnavailable('Unexpected legacy bucket')
    uri = Path(database_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        row = db.execute('''SELECT o.user_id,r.image_url FROM photo_results r
                           JOIN photo_orders o ON o.order_id=r.order_id
                           WHERE o.order_id=? AND r.slot=? AND o.status='paid' AND r.delivered=1''',
                         (order_id, slot)).fetchone()
    if not row or type(row[0]) is not int or row[0] <= 0:
        raise MediaUnavailable('Previously delivered paid slot unavailable')
    key = legacy_key(config, row[1])
    if not key or not _GENERATED_PHOTO(key):
        raise MediaUnavailable('Generated legacy photo required')
    return row[0], key


def signed_legacy_sdk(config):
    import boto3
    from botocore.config import Config
    from botocore.session import Session

    endpoints = {'https://storage.yandexcloud.net', 'https://storage.yandexcloud.ru'}
    endpoint = config.storage_endpoint_url.rstrip('/')
    if (endpoint not in endpoints or not config.storage_access_key_id
            or not config.storage_secret_access_key):
        raise MediaUnavailable('Legacy S3 settings unavailable')
    session = Session()
    session.get_component('config_store').set_config_variable('profile', None)
    return boto3.Session(aws_access_key_id=config.storage_access_key_id,
                         aws_secret_access_key=config.storage_secret_access_key,
                         region_name=config.storage_region, botocore_session=session).client(
        's3', endpoint_url=endpoint, config=Config(signature_version='s3v4', connect_timeout=5,
                                                  read_timeout=15, retries={'total_max_attempts': 1}),
    )


async def recover(config, database_path, order_id, slot, *, deliver=False):
    from image_service import _photo_format, _prepare_max_image
    from max_client import create_max_bot
    from maxapi.enums.upload_type import UploadType
    from maxapi.types import InputMediaBuffer

    owner, key = saved_photo(database_path, config, order_id, slot)
    with closing(signed_legacy_sdk(config)) as sdk:
        data, mime = read_legacy_object(config, key, sdk, expected_mime='image/png')
    if mime != 'image/png' or _photo_format(data)[1] != mime:
        raise MediaUnavailable('Unexpected legacy photo format')
    image, filename = _prepare_max_image(data)
    if not deliver:
        return 'authorized_legacy_read_ok'

    registry = config.private_media_registry
    parent = registry.parent
    if not registry.is_file() or parent.stat().st_mode & 0o077:
        raise MediaUnavailable('Prepare the protected registry directory first')
    receipt = sha256(f'{order_id}:{slot}'.encode()).hexdigest()
    claim_attempt(parent / ('.legacy-photo-delivery-' + receipt))
    async with create_max_bot(config.token) as bot:
        attachment = await bot.upload_media(InputMediaBuffer(buffer=image, filename=filename, type=UploadType.IMAGE))
        if not isinstance(attachment.payload.token, str) or not attachment.payload.token.strip():
            raise MediaUnavailable('MAX did not confirm the upload')
        sent = await bot.send_message(user_id=owner, text='Сохранённый кадр вашей фотосессии.', attachments=[attachment])
        if sent is None:
            raise MediaUnavailable('MAX delivery requires verification')
    return 'legacy_photo_delivery_confirmed'


def main():
    from config import Config
    from database import DATABASE_PATH

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--slot', type=int, required=True)
    parser.add_argument('--deliver', action='store_true', help='Explicitly send the original result to its recorded owner')
    args = parser.parse_args()
    try:
        if not sys.stdin.isatty():
            raise ValueError
        order_id = getpass('Номер заказа (ввод скрыт): ').strip()
        if not order_id or len(order_id) > 200 or not 1 <= args.slot <= 7:
            raise ValueError
        print(asyncio.run(recover(Config.from_env(), DATABASE_PATH, order_id, args.slot, deliver=args.deliver)))
    except FileExistsError:
        print('legacy_photo_delivery_already_attempted')
        raise SystemExit(1) from None
    except Exception:
        print('legacy_photo_recovery_stopped')
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
