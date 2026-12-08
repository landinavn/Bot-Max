"""Account-scoped TEST PrivateMedia through an isolated S3-compatible client."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from threading import Lock
from types import SimpleNamespace

from botocore.exceptions import ClientError

from media_policy import PolicyStore, select_policy, policy_scope
from private_media import Access, MediaError, MediaUnavailable, Owner, PREFIX, PrivateMedia
from privacy.errors import PrivacyError
from privacy.models import Actor
from web_api.account_data.media import Asset, version
from web_api.security import APIError
from .upload_storage import DISK_MARGIN, NORMAL_LIMIT, SOURCE_QUOTA, read_checked, regular, secure_directory, thread_call

BUCKET = 'TEST-web-postcards-private'
PRINCIPAL = 'TEST-web-postcard-writer'
KEY = re.compile(r'media/v1/([a-f0-9]{32})\.webp')
MODE_MARKER = 'web-postcard-provider.test'


class SyntheticS3:
    """Keep bytes on an isolated fixture disk so loss of process preserves PUT state."""

    def __init__(self, root, fault=None):
        self.root = secure_directory(root)
        self.fault = fault
        self._writer = Lock()

    def _path(self, bucket, key):
        match = KEY.fullmatch(key)
        if bucket != BUCKET or not match:
            raise MediaUnavailable('Unknown TEST object')
        return self.root / match[1]

    def _fault(self, stage, value=None):
        return self.fault(stage, value) if self.fault else value

    def get_bucket_acl(self, *, Bucket):
        if Bucket != BUCKET:
            raise MediaUnavailable('Unexpected TEST bucket')
        actor = {'Type': 'CanonicalUser', 'ID': PRINCIPAL}
        return {'Owner': actor, 'Grants': [{'Grantee': actor}]}

    def get_bucket_policy(self, *, Bucket):
        if Bucket != BUCKET:
            raise MediaUnavailable('Unexpected TEST bucket')
        return {'Policy': '{"Statement":[]}'}

    def put_object(self, *, Bucket, Key, Body, ContentType, Metadata, CacheControl, ContentDisposition):
        target = self._path(Bucket, Key)
        if (ContentType != 'image/webp' or CacheControl != 'private, no-store'
                or not ContentDisposition.startswith('attachment; ') or not 0 < len(Body) <= NORMAL_LIMIT):
            raise MediaUnavailable('Unexpected TEST object attributes')
        self._fault('before_put')
        with self._writer:
            self._save_object(target, Body, ContentType, Metadata)
        self._fault('after_put')

    def _save_object(self, target, body, mime, metadata):
        used = sum(file.stat().st_size for file in self.root.glob('*/body'))
        if used + len(body) > SOURCE_QUOTA or shutil.disk_usage(self.root).free < DISK_MARGIN + len(body):
            raise MediaUnavailable('TEST private object quota reached')
        temp = Path(tempfile.mkdtemp(prefix='.put-', dir=self.root))
        try:
            head = {'ContentLength': len(body), 'ContentType': mime, 'Metadata': metadata}
            for name, data in [('body', body), ('head', json.dumps(head).encode())]:
                with (temp / name).open('xb') as file:
                    file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
                (temp / name).chmod(0o400)
            self._sync(temp)
            os.rename(temp, target)
            self._sync(self.root)
        finally:
            if temp.exists():
                shutil.rmtree(temp)

    @staticmethod
    def _open(path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if not regular(os.fstat(fd)):
            os.close(fd)
            raise MediaUnavailable('Invalid TEST object file')
        return os.fdopen(fd, 'rb')

    @staticmethod
    def _sync(directory):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _head(self, target):
        try:
            with self._open(target / 'head') as file:
                return json.loads(file.read(2048))
        except FileNotFoundError:
            raise ClientError({'Error': {'Code': 'NoSuchKey'}}, 'HeadObject') from None

    def head_object(self, *, Bucket, Key):
        return self._fault('head', self._head(self._path(Bucket, Key)))

    def get_object(self, *, Bucket, Key):
        target = self._path(Bucket, Key)
        response = self._fault('get', self._head(target))
        if 'Body' not in response:
            response['Body'] = self._open(target / 'body')
        return response


@dataclass(frozen=True)
class StoredAsset:
    identifier: str
    sha256: str
    size: int


class AccountPostcardMedia:
    def __init__(self, root, lifecycle, storage):
        self.cache = secure_directory(root / 'verified')
        self.lifecycle = lifecycle
        self.storage = storage
        self.downloads = asyncio.Semaphore(2)
        self.worker_read = asyncio.Semaphore(1)

    def clear_interrupted_buffers(self):
        for prefix in ('asset-*', 'result-*'):
            for path in self.cache.glob(prefix):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)

    @staticmethod
    def access(owner, order, role='user'):
        return Access(Owner('account', owner), role=role, order_id=order,
                      entitlements=frozenset({order}), private_required=True)

    def put(self, owner, order, operation, data, *, product="postcard"):
        access = self.access(owner, order, 'service')
        config = self.storage.config
        policy_product = {'postcard': 'postcards', 'vision_board': 'vision_board'}[product]
        policy = PolicyStore(config).bind(select_policy(config, access.owner, policy_product, operation, private_required=True))
        with policy_scope(policy):
            self.storage.put(data, 'image/webp', access, operation_id=operation, owner_access='order')
        return hashlib.sha256(data).hexdigest(), len(data)

    def _record(self, owner, entry):
        access = self.access(owner, entry['order_id'])
        row = self.storage.operation_record(access, entry['operation_id'])
        if (row['state'] != 'ready' or row['owner_access'] != 'order'
                or row['content_type'] != 'image/webp' or not 0 < row['size'] <= NORMAL_LIMIT
                or (entry.get('asset_id') and row['id'] != entry['asset_id'])
                or (entry.get('result_hash') is not None and row['sha256'] != entry['result_hash'])
                or (entry.get('result_size') is not None and row['size'] != entry['result_size'])):
            raise MediaUnavailable('Bound TEST media did not match')
        return StoredAsset(row['id'], row['sha256'], row['size'])

    async def metadata(self, owner, entry):
        try:
            if entry['state'] != 'ready' or not await self.lifecycle.processing_allowed(Actor.from_web(owner), entry['public_id']):
                raise APIError(409, 'material_unavailable')
            return await thread_call(self._record, owner, entry)
        except (MediaError, OSError, PrivacyError):
            raise APIError(409, 'material_unavailable') from None

    @asynccontextmanager
    async def open_asset(self, owner, entry, *, worker=False):
        async with (self.worker_read if worker else self.downloads):
            async with self._buffer_asset(owner, entry) as pair:
                yield pair

    @asynccontextmanager
    async def open_sources(self, owner, entries):
        from newyear_cards import MAX_REFERENCES

        if not 1 <= len(entries) <= MAX_REFERENCES:
            raise APIError(409, 'material_unavailable')
        async with self.worker_read, AsyncExitStack() as buffers:
            yield [await buffers.enter_async_context(self._buffer_asset(owner, entry)) for entry in entries]

    @asynccontextmanager
    async def _buffer_asset(self, owner, entry):
        stored = await self.metadata(owner, entry)
        with tempfile.TemporaryDirectory(prefix='asset-', dir=self.cache) as directory:
            path = Path(directory) / 'webp'
            try:
                await thread_call(self.storage.download_file, PREFIX+stored.identifier,
                                  self.access(owner, entry['order_id']), path, limit=NORMAL_LIMIT)
                if not await self.still_allowed(owner, entry, stored):
                    raise APIError(409, 'material_unavailable')
                yield Asset(path, 'image', stored.size, version(path.stat()), stored.sha256), stored
            except (MediaError, OSError):
                raise APIError(409, 'material_unavailable') from None

    async def still_allowed(self, owner, entry, stored):
        return await self.metadata(owner, entry) == stored

    async def saved_result(self, owner, order, operation):
        # Unpublished result authorization comes from the currently checked draft input.
        access = self.access(owner, order, 'service')
        with tempfile.TemporaryDirectory(prefix='result-', dir=self.cache) as directory:
            try:
                identifier = await thread_call(self.storage.recover_write, access, operation)
                row = await thread_call(self.storage.operation_record, access, operation)
                if row['id'] != identifier or row['content_type'] != 'image/webp' or row['size'] > NORMAL_LIMIT:
                    return None
                await thread_call(self.storage.download_file, PREFIX+identifier, access, Path(directory) / 'webp', limit=NORMAL_LIMIT)
                return StoredAsset(identifier, row['sha256'], row['size'])
            except (MediaError, OSError):
                return None

    async def check_source(self, owner, entry, asset, stored):
        if not await self.still_allowed(owner, entry, stored):
            return False

        def digest_matches():
            with read_checked(asset.path, asset.version) as file:
                return hashlib.file_digest(file, 'sha256').hexdigest() == stored.sha256

        try:
            return await thread_call(digest_matches)
        except OSError:
            return False


class PrivatePostcardMedia(AccountPostcardMedia):
    def __init__(self, root, lifecycle, transport):
        if type(transport) is not SyntheticS3 or transport.root != root / 'objects':
            raise ValueError('Explicit isolated S3 TEST transport required')
        config = SimpleNamespace(private_media_registry=root / 'registry.sqlite3', private_media_bucket=BUCKET,
                                 storage_bucket=None, private_media_enabled=True,
                                 private_media_principals=frozenset({PRINCIPAL}))
        super().__init__(root, lifecycle, PrivateMedia(config, client=transport, strict_content_type=True))

    def clear_interrupted_buffers(self):
        super().clear_interrupted_buffers()
        for path in self.storage.client.root.glob('.put-*'):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)


class WorkingPostcardMedia(AccountPostcardMedia):
    def __init__(self, root, lifecycle, config):
        if not config.private_media_storage_verified or config.private_media_read_only:
            raise ValueError('Working postcard storage has not been approved')
        super().__init__(root, lifecycle, PrivateMedia(config, strict_content_type=True))
