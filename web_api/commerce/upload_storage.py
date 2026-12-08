"""Bounded local editor ingress and private WebP storage."""

import asyncio
from contextlib import contextmanager
import hashlib
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import uuid

from PIL import Image, ImageOps
from starlette.requests import ClientDisconnect

from media_registry import registry_connection
from media_lifecycle_runtime import configured, require_readable
from media_lifecycle_web import register_web_file
from private_media import PREFIX
from web_api.account_data.media import version
from web_api.security import APIError

RAW_LIMIT = 8 * 1024**2
PIXELS = 16_000_000
SIDE = 16_384
NORMAL_SIDE = 2048
NORMAL_LIMIT = 2 * 1024**2
SOURCE_QUOTA = 96 * 1024**2
DISK_MARGIN = 16 * 1024**2
READ_SECONDS = 30
CHUNK = 64 * 1024
MIMES = {'image/jpeg': 'JPEG', 'image/png': 'PNG', 'image/webp': 'WEBP'}
_UUID_PATTERN = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
UPLOAD_PATH = re.compile(r'/api/v1/(?:commerce/editor/' + _UUID_PATTERN + '/photo/' + _UUID_PATTERN
                         + r'|commerce/fulfillment/' + _UUID_PATTERN + r'/photo/[1-6])')
OPERATOR_RESULT_PATH = re.compile(r'/api/v1/admin/fulfillment/' + _UUID_PATTERN +
                                  r'/(?:results/[1-7]|studio-video/(?:preview|final)/(?:[1-9]|10))')
_HEX = re.compile(r'[a-f0-9]{32}')


def secure_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('TEST upload directories must be private.')
    return path


def regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1 and not info.st_mode & 0o077


@contextmanager
def read_checked(path, expected):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as file:
        current = os.fstat(file.fileno())
        if not regular(current) or version(current) != expected:
            raise OSError('TEST material changed')
        yield file
        if version(os.fstat(file.fileno())) != expected:
            raise OSError('TEST material changed')


async def thread_call(function, *args, **kwargs):
    # A cancelled consumer must not close its file or release its CPU slot while
    # the underlying thread still owns the input.
    work = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.gather(work, return_exceptions=True)
        raise


def save_private(media, identifier, owner, order, operation, data, now, *, retry=False, kind="image"):
    if not _HEX.fullmatch(identifier):
        raise ValueError('Expected a server-generated media identifier.')
    mime = {'image': 'image/webp', 'audio': 'audio/mpeg', 'video': 'video/mp4'}[kind]
    root = media.directory
    require_readable(PREFIX + identifier)
    filename = root / identifier
    digest = hashlib.sha256(data).hexdigest()
    with tempfile.NamedTemporaryFile(dir=root, prefix='.write-') as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        os.chmod(tmp.name, 0o400)
        try:
            os.link(tmp.name, filename)
        except FileExistsError:
            if not retry:
                raise
            with read_checked(filename, version(filename.lstat())) as file:
                if hashlib.file_digest(file, 'sha256').hexdigest() != digest:
                    raise APIError(409, 'photo_slot_used') from None
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    with registry_connection(media.registry.path, write=True) as db:
        expected = (identifier, 'TEST-private', identifier, 'account', owner, order,
                    operation, digest, len(data), mime, 'ready')
        current = db.execute('SELECT * FROM media_objects WHERE id=?', (identifier,)).fetchone()
        if current is None:
            db.execute('INSERT INTO media_objects VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', (*expected, now, 'order'))
        elif not retry or tuple(current)[:11] != expected or current['owner_access'] != 'order':
            raise APIError(409, 'photo_slot_used')
    if configured():
        info = filename.lstat()
        if not regular(info) or info.st_size != len(data):
            raise OSError('Local media changed before lifecycle registration')
        register_web_file(root, identifier, owner, digest, info)
    return digest, len(data)


def dimensions(width, height):
    if min(width, height) < 1 or max(width, height) > SIDE or width * height > PIXELS:
        raise APIError(413, 'image_dimensions')


def image_kind(file, size):
    first = file.read(32)
    file.seek(0)
    if first.startswith(b'\xff\xd8\xff'):
        return 'JPEG'
    if first.startswith(b'\x89PNG\r\n\x1a\n'):
        if len(first) < 24 or first[12:16] != b'IHDR':
            raise APIError(422, 'invalid_image')
        dimensions(int.from_bytes(first[16:20], 'big'), int.from_bytes(first[20:24], 'big'))
        return 'PNG'
    if first[:4] == b'RIFF' and first[8:12] == b'WEBP':
        inspect_webp(file, size, first)
        return 'WEBP'
    raise APIError(415, 'unsupported_image')


def inspect_webp(file, size, first):
    # Check the frame as well as the extended canvas before native decoding.
    if int.from_bytes(first[4:8], 'little') + 8 != size:
        raise APIError(422, 'invalid_image')
    offset, canvas, frame = 12, None, None
    for _ in range(128):
        if offset == size:
            if frame is not None and (canvas is None or canvas == frame):
                file.seek(0)
                return
            break
        file.seek(offset)
        chunk = file.read(8)
        if len(chunk) != 8:
            break
        fourcc, length = chunk[:4], int.from_bytes(chunk[4:], 'little')
        if offset + 8 + length + length % 2 > size:
            break
        if fourcc in (b'ANIM', b'ANMF'):
            raise APIError(415, 'animated_image')
        if fourcc == b'VP8X':
            if offset != 12 or length != 10:
                break
            header = file.read(10)
            if header[0] & 0x02:
                raise APIError(415, 'animated_image')
            canvas = (1 + int.from_bytes(header[4:7], 'little'), 1 + int.from_bytes(header[7:10], 'little'))
            dimensions(*canvas)
        if fourcc in (b'VP8 ', b'VP8L'):
            if frame is not None:
                break
            if fourcc == b'VP8L' and length >= 5:
                header = file.read(5)
                if header[0] != 0x2f:
                    break
                packed = int.from_bytes(header[1:], 'little')
                frame = (1 + (packed & 0x3fff), 1 + ((packed >> 14) & 0x3fff))
            elif fourcc == b'VP8 ' and length >= 10:
                header = file.read(10)
                if header[3:6] != b'\x9d\x01\x2a':
                    break
                frame = (int.from_bytes(header[6:8], 'little') & 0x3fff,
                         int.from_bytes(header[8:10], 'little') & 0x3fff)
            else:
                break
            dimensions(*frame)
        offset += 8 + length + length % 2
    raise APIError(422, 'invalid_image')


def inspect_header(image):
    dimensions(*image.size)
    if getattr(image, 'is_animated', False) or getattr(image, 'n_frames', 1) != 1:
        raise APIError(415, 'animated_image')


def normalize(file, size, mime):
    kind = image_kind(file, size)
    if kind != MIMES[mime]:
        raise APIError(415, 'image_type_mismatch')
    try:
        with Image.open(file, formats=[kind]) as verification:
            inspect_header(verification)
            verification.verify()
        file.seek(0)
        with Image.open(file, formats=[kind]) as image:
            if kind == 'JPEG':
                image.draft('RGB', (NORMAL_SIDE, NORMAL_SIDE))
            image.load()
            image.thumbnail((NORMAL_SIDE, NORMAL_SIDE), Image.Resampling.LANCZOS)
            oriented = ImageOps.exif_transpose(image)
            clean = Image.new('RGB', oriented.size, 'white')
            if 'A' in oriented.getbands() or 'transparency' in oriented.info:
                layer = oriented.convert('RGBA')
                clean.paste(layer, mask=layer.getchannel('A'))
            else:
                clean.paste(oriented.convert('RGB'))
        output = BytesIO()
        clean.save(output, format='WEBP', quality=86, method=3)
        if not 0 < output.tell() <= NORMAL_LIMIT:
            raise APIError(413, 'normalized_image_too_large')
        return output.getvalue()
    except Image.DecompressionBombError:
        raise APIError(413, 'image_dimensions') from None
    except (OSError, ValueError, SyntaxError, OverflowError, EOFError):
        raise APIError(422, 'invalid_image') from None


class IncomingImages:
    def __init__(self, quarantine: Path, source: Path, cpu):
        self.quarantine = secure_directory(quarantine)
        self.source = secure_directory(source)
        self.cpu = cpu
        self.slot = asyncio.Lock()
        self.source_quota = SOURCE_QUOTA

    def require_space(self):
        used = sum(entry.stat(follow_symlinks=False).st_size for entry in os.scandir(self.source))
        free = shutil.disk_usage(self.quarantine).free
        if used + NORMAL_LIMIT > self.source_quota or free < RAW_LIMIT + NORMAL_LIMIT + DISK_MARGIN:
            raise APIError(507, 'upload_quota')

    def remove_orphaned_temporary_files(self):
        for root in (self.quarantine, self.source):
            with os.scandir(root) as entries:
                for entry in entries:
                    if root == self.quarantine or entry.name.startswith('.write-'):
                        os.unlink(entry.path)

    async def receive(self, request, length, mime):
        """One upload and decoder per process. No whole-request buffering."""
        total = 0
        path = self.quarantine / uuid.uuid4().hex
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w+b') as output:
                async with asyncio.timeout(READ_SECONDS):
                    async for data in request.stream():
                        total += len(data)
                        if total > RAW_LIMIT or (length is not None and total > length):
                            raise APIError(413, 'upload_too_large')
                        for offset in range(0, len(data), CHUNK):
                            await thread_call(output.write, memoryview(data)[offset:offset + CHUNK])
                if not total or (length is not None and total != length):
                    raise APIError(422, 'invalid_image')
                output.seek(0)
                async with self.cpu:
                    return await thread_call(normalize, output, total, mime)
        except ClientDisconnect:
            raise APIError(400, 'upload_interrupted') from None
        except TimeoutError:
            raise APIError(408, 'upload_timed_out') from None
        finally:
            path.unlink(missing_ok=True)
