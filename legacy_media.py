"""Owner-checked I/O in the existing closed bucket, independent of PrivateMedia."""

import asyncio
import hashlib
import hmac
import json
import os
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlsplit

from commercial_recovery import active, provider_ttls
from legacy_photo_recovery import signed_legacy_sdk
from private_media import MediaAccessDenied, MediaError, MediaProviderBlocked, current_access, transfer_slot
from private_media_migration import legacy_key

BUCKET = 'vision-board-bot-images'
HOSTS = ('storage.yandexcloud.net', 'storage.yandexcloud.ru')
DIRECT = tuple(f'https://{host}/{BUCKET}' for host in HOSTS)
_ROOTS = {'vision-boards', 'audio-previews', 'videos', 'legacy-inputs', 'studio', 'multstudio'}


def configured_bucket(config):
    return (config.storage_bucket == BUCKET
            and config.storage_endpoint_url.rstrip('/') in tuple(f'https://{host}' for host in HOSTS)
            and (config.storage_public_base_url or DIRECT[0]).rstrip('/') in DIRECT
            and bool(config.storage_access_key_id and config.storage_secret_access_key))


def locator(config, key):
    return (config.storage_public_base_url or DIRECT[0]).rstrip('/') + '/' + quote(key, safe='/')


def is_bucket_url(value):
    if not active() or not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        return ((url.hostname in HOSTS and url.path.split('/')[:2] == ['', BUCKET])
                or url.hostname in {f'{BUCKET}.{host}' for host in HOSTS})
    except ValueError:
        return False


def object_key(config, reference):
    if not configured_bucket(config):
        raise MediaAccessDenied('Unexpected legacy bucket configuration')
    from dataclasses import replace
    for base in DIRECT:
        key = legacy_key(replace(config, storage_public_base_url=base), reference)
        if key and key.split('/', 1)[0] in _ROOTS:
            return key
    raise MediaAccessDenied('Unrecognized legacy object locator')


def owner():
    from private_media import _GROUP_EVENT
    actor = current_access()
    if _GROUP_EVENT.get() or actor.owner is None or actor.owner.namespace != 'max':
        raise MediaAccessDenied('Legacy media requires the owner in a personal chat')
    return actor.owner.identifier


def _owner_tag(config, identifier, key):
    value = f'botmax-legacy-v1\0{identifier}\0{key}'.encode()
    return hmac.new(config.storage_secret_access_key.encode(), value, hashlib.sha256).hexdigest()


def _approved_previous(key, identifier):
    """Optional operator-reviewed ownership for untagged historical objects."""
    filename = os.environ.get('BOTMAX_LEGACY_REVIEWED_OBJECTS')
    if not filename:
        return False
    path = Path(filename)
    if not path.is_absolute():
        raise MediaAccessDenied('Invalid reviewed legacy manifest path')
    try:
        with path.open('rb') as stream:
            if os.fstat(stream.fileno()).st_mode & 0o077:
                raise MediaAccessDenied('Reviewed legacy manifest is accessible to other users')
            raw = stream.read(1024 * 1024 + 1)
        values = json.loads(raw) if len(raw) <= 1024 * 1024 else None
    except (OSError, ValueError):
        raise MediaAccessDenied('Reviewed legacy manifest is unavailable') from None
    if not isinstance(values, dict):
        raise MediaAccessDenied('Reviewed legacy manifest is invalid')
    return values.get(key) == identifier


def _normalized_metadata(response):
    """S3 user metadata names may be returned in a different case."""
    raw = response.get('Metadata', {})
    if not isinstance(raw, dict):
        raise MediaAccessDenied('Invalid legacy metadata')
    normalized = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise MediaAccessDenied('Invalid legacy metadata name')
        name = key.lower()
        if name in normalized and normalized[name] != value:
            raise MediaAccessDenied('Conflicting legacy metadata')
        normalized[name] = value
    return normalized


def put_owned(sdk, config, key, *, body, mime, size, checksum=None):
    identifier = owner()
    if not configured_bucket(config) or key.split('/', 1)[0] not in _ROOTS:
        raise MediaAccessDenied('Legacy write outside the configured bucket')
    from media_lifecycle_runtime import register_s3, require_readable

    reference = 'legacy:' + quote(key, safe='/')
    require_readable(reference)
    tag = _owner_tag(config, identifier, key)
    from botocore.exceptions import BotoCoreError, ClientError
    metadata = {'botmax-owner': tag}
    if checksum:
        metadata['botmax-sha256'] = checksum
    try:
        sdk.put_object(Bucket=BUCKET, Key=key, Body=body, ContentType=mime, Metadata=metadata, IfNoneMatch='*')
    except (BotoCoreError, ClientError) as error:
        status = getattr(error, 'response', {}).get('ResponseMetadata', {}).get('HTTPStatusCode')
        if not checksum or status not in (None, 412, 500, 502, 503, 504):
            raise
    meta = sdk.head_object(Bucket=BUCKET, Key=key)
    stored_metadata = _normalized_metadata(meta)
    if (meta.get('ContentLength') != size or meta.get('ContentType') != mime
            or any(stored_metadata.get(name) != value for name, value in metadata.items())):
        raise MediaError('Legacy upload could not be verified')
    register_s3(reference, BUCKET, key, meta, identifier)


def _stat(sdk, config, key, identifier):
    from media_lifecycle_runtime import require_readable

    require_readable('legacy:' + quote(key, safe='/'))
    meta = sdk.head_object(Bucket=BUCKET, Key=key)
    metadata = _normalized_metadata(meta)
    if 'botmax-owner' in metadata:
        tag = metadata['botmax-owner']
        if not isinstance(tag, str) or not tag.isascii() or not hmac.compare_digest(tag, _owner_tag(config, identifier, key)):
            raise MediaAccessDenied('Legacy object belongs to a different owner')
    elif not _approved_previous(key, identifier):
        raise MediaAccessDenied('Historical object ownership requires review')
    return meta


def _read(config, key, identifier, output, limit, kind):
    try:
        with closing(signed_legacy_sdk(config)) as sdk:
            meta = _stat(sdk, config, key, identifier)
            size = meta.get('ContentLength', 0)
            mime = meta.get('ContentType', '').split(';', 1)[0]
            if type(size) is not int or not 0 < size <= limit or (kind and not mime.startswith(kind + '/')):
                raise MediaError('Unexpected legacy media type or size')
            etag = meta.get('ETag')
            if not etag:
                raise MediaError('Missing legacy object integrity marker')
            with closing(sdk.get_object(Bucket=BUCKET, Key=key, IfMatch=etag)['Body']) as body:
                total = 0
                for chunk in iter(lambda: body.read(64 * 1024), b''):
                    total += len(chunk)
                    if total > size:
                        raise MediaError('Unexpected legacy object size')
                    output.write(chunk)
            if total != size:
                raise MediaError('Incomplete legacy object')
    except MediaError:
        raise
    except Exception:
        raise MediaError('Authenticated legacy read failed') from None


async def stream(reference, target, *, limit, kind=None):
    from config import Config
    config = Config.from_env()
    key, identifier = object_key(config, reference), owner()

    def download():
        with target.open('wb') as output:
            _read(config, key, identifier, output, limit, kind)

    async with transfer_slot():
        await asyncio.to_thread(download)


async def read_image(reference, limit):
    from config import Config
    from io import BytesIO
    config = Config.from_env()
    key, identifier = object_key(config, reference), owner()
    output = BytesIO()
    async with transfer_slot():
        await asyncio.to_thread(_read, config, key, identifier, output, limit, 'image')
    return output.getvalue()


async def vendor_input(reference, route):
    from config import Config
    from private_media import provider_input
    provider_input(reference, route)
    if not active():
        return reference
    ttl = provider_ttls().get(route)
    if ttl is None:
        raise MediaProviderBlocked('External URL route has not been verified')
    if not is_bucket_url(reference):
        return reference
    config = Config.from_env()
    key, identifier = object_key(config, reference), owner()

    def sign():
        try:
            with closing(signed_legacy_sdk(config)) as sdk:
                _stat(sdk, config, key, identifier)
                url = sdk.generate_presigned_url('get_object', Params={'Bucket': BUCKET, 'Key': key},
                                                 ExpiresIn=ttl, HttpMethod='GET')
            parsed = urlsplit(url)
            hosts = {*HOSTS, *(f'{BUCKET}.{host}' for host in HOSTS)}
            if (parsed.scheme != 'https' or parsed.netloc not in hosts or not parsed.query or parsed.fragment):
                raise MediaError('Expected a signed HTTPS GET for the legacy bucket')
            return url
        except MediaError:
            raise
        except Exception:
            raise MediaError('Legacy provider link preparation failed') from None

    return await asyncio.to_thread(sign)


DOWNLOAD = 'legacy_download:'
_IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp'}


def _download_kind(key):
    root = key.split('/', 1)[0]
    if root not in {'vision-boards', 'audio-previews', 'videos', 'studio', 'multstudio'}:
        raise MediaAccessDenied('Legacy attachment is not a result')
    suffix = Path(key).suffix.lower()
    if suffix in _IMAGE_EXTENSIONS:
        return 'image'
    if suffix == '.mp3':
        return 'audio'
    if suffix == '.mp4':
        return 'video'
    raise MediaAccessDenied('Unsupported legacy attachment type')


def download_payload(reference):
    import base64
    from config import Config
    config = Config.from_env()
    key, identifier = object_key(config, reference), owner()
    _download_kind(key)
    token = _owner_tag(config, identifier, 'download:' + key)[:32]
    data = base64.urlsafe_b64encode(key.encode()).decode().rstrip('=')
    result = f'{DOWNLOAD}{token}:{data}'
    if len(result) > 1024:
        raise MediaAccessDenied('Legacy download action is too long')
    return result


async def deliver(bot, user_id, payload):
    import base64
    from config import Config
    from image_service import upload_image_for_max
    from media_service import upload_audio_for_max, upload_video_for_max
    if not active() or not payload.startswith(DOWNLOAD) or len(payload) > 1024 or owner() != str(user_id):
        raise MediaAccessDenied('Invalid legacy download action')
    _, _, encoded = payload.removeprefix(DOWNLOAD).partition(':')
    try:
        key = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True).decode()
    except (ValueError, UnicodeError):
        raise MediaAccessDenied('Invalid legacy download action') from None
    reference = locator(Config.from_env(), key)
    if not hmac.compare_digest(payload, download_payload(reference)):
        raise MediaAccessDenied('Invalid legacy download action')
    uploaders = {'image': upload_image_for_max, 'audio': upload_audio_for_max, 'video': upload_video_for_max}
    attachment = await uploaders[_download_kind(key)](bot, reference)
    return await bot.send_message(user_id=user_id, text='Ваш файл', attachments=[attachment])


async def retain_input(url):
    from io import BytesIO
    from uuid import uuid4
    import aiohttp
    from config import Config
    from image_service import MAX_PHOTO_BYTES, _download_photo, _photo_format

    owner()
    if is_bucket_url(url):
        # Avoid storing another copy of a reference that is already owned and readable.
        await read_image(url, MAX_PHOTO_BYTES)
        return url
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise MediaAccessDenied('Legacy source requires HTTPS')
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        data = await _download_photo(session, url, allow_redirects=False)
    filename, mime = _photo_format(data)
    key = f'legacy-inputs/{uuid4().hex}{Path(filename).suffix}'
    config = Config.from_env()

    def upload():
        with closing(signed_legacy_sdk(config)) as sdk, BytesIO(data) as body:
            put_owned(sdk, config, key, body=body, mime=mime, size=len(data))

    await asyncio.to_thread(upload)
    return locator(config, key)
