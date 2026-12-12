"""Working commerce backed by the existing MAX adapters and split receipt controller."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import os
import re
from pathlib import Path
import time

from accounts.storage import connect
from config import Config
from entitlements.image_cutover import source_marker
from entitlements.image_ipc import ImageClient, socket_endpoint
from entitlements.repository import one
from payment_receipts.guard import target_guard
from payment_receipts.live_links import SplitWebCheckout
from payment_receipts.live_runtime import _configuration
from safe_logging import get_logger
from web_api.account_data.media import WorkingMedia
from web_api.account_data.service import WorkingAccountData
from web_api.account_data.working_retention import WorkingMediaAccess
from web_api.account_data.workspace import install_working_index
from web_api.privacy_backend import WorkingWebPrivacy
from web_payment_checkout import WebCheckoutStore

from .core_checkout import CoreCheckout
from .editor import Editor
from .fulfillment import Fulfillment
from .max_images import MaxImageProvider
from .max_motion import MaxFulfillmentProvider, MaxMotionFulfillment
from .max_photos import MaxPhotoFulfillment
from .max_songs import MaxSongProvider
from .postcard_privacy import PostcardPrivacy
from .postcards import Postcards
from .private_adapter import WorkingPostcardMedia
from .service_orders import ServiceOrders
from .store import Store
from .trial import claim_trial
from .upload_storage import secure_directory
from .worker import PostcardWorker


WEB_GENERATION_OWNER = 'landinavn@mail.ru'

IMAGE_ROUTES = frozenset({'postcard', 'builder', 'vision_board'})

_IMAGE_FIELDS = {
    'image_api_key', 'image_model', 'image_quality',
    'bucket', 'storage_endpoint', 'storage_region', 'storage_access_key', 'storage_secret_key', 'storage_principals',
}


def _switch(name):
    value = os.getenv(name, 'false')
    if value not in {'false', 'true'}:
        raise ValueError('Invalid working cabinet switch')
    return value == 'true'


def _hosts(value):
    return tuple(item.strip() for item in value.split(','))


@dataclass(frozen=True)
class WorkingProfile:
    directory: Path
    media_config: Config
    song_hosts: tuple[str, ...]
    link_role: object
    form_hostname: str
    issue_links: bool
    provider_approved: bool = False
    kling_hosts: tuple = ()
    heygen_hosts: tuple = ()
    heygen_examples: Path | None = None
    image_routes: frozenset[str] | None = None
    terms_sha256: str | None = None
    public_registration: bool = False

    @classmethod
    def from_env(cls):
        directory = Path(os.environ['WEB_COMMERCIAL_DATA'])
        if not directory.is_absolute() or directory.resolve() != directory:
            raise ValueError('Canonical working media directory required')
        if not _switch('WEB_PRIVATE_STORAGE_APPROVED'):
            raise ValueError('Working private storage requires confirmation')
        path = Path(os.environ['WEB_PROVIDER_CONFIG'])
        raw_routes = os.getenv('WEB_IMAGE_ROUTES')
        routes = None if raw_routes is None else frozenset(raw_routes.split(','))
        public_registration = _switch('WEB_PUBLIC_REGISTRATION')
        terms_sha256 = os.getenv('WEB_COMMERCE_TERMS_SHA256')
        if routes is not None and not routes <= IMAGE_ROUTES:
            raise ValueError('Select approved Web image routes')
        if public_registration and (not routes or not _switch('WEB_CLOSED_SALES_APPROVED')):
            raise ValueError('Public registration requires an approved image sales profile')
        if routes is not None and (not terms_sha256 or not re.fullmatch('[0-9a-f]{64}', terms_sha256)):
            raise ValueError('Pin the approved purchase terms for Web images')
        fields = _IMAGE_FIELDS if routes is not None else _IMAGE_FIELDS | {'ttapi_key', 'song_hosts'}
        kling = _switch('WEB_KLING_PRIVATE_SOURCE_APPROVED')
        heygen = _switch('WEB_HEYGEN_PRIVATE_SOURCE_APPROVED')
        if routes is not None and (kling or heygen):
            raise ValueError('Video providers are outside the Web image profile')
        if kling:
            fields = fields | {'piapi_key', 'kling_source_hosts', 'kling_download_hosts'}
        if heygen:
            fields = fields | {'heygen_source_hosts', 'heygen_audio_hosts', 'heygen_video_hosts', 'heygen_examples_dir'}
        values = _configuration(path, fields)
        from payment_receipts.live_runtime import writer_hostname

        config = Config(
            token='web-only', photo_path=directory / 'unused', image_api_key=values['image_api_key'],
            image_model=values['image_model'], image_quality=values['image_quality'], ttapi_key=values.get('ttapi_key'),
            piapi_key=values.get('piapi_key'), private_media_bucket=values['bucket'], private_media_enabled=True,
            private_media_storage_verified=True, private_media_registry=directory / 'provider-media.sqlite3',
            private_media_access_key_id=values['storage_access_key'], private_media_secret_access_key=values['storage_secret_key'],
            storage_endpoint_url=values['storage_endpoint'], storage_region=values['storage_region'],
            private_media_principals=frozenset(_hosts(values['storage_principals'])),
        )
        role = socket_endpoint(os.environ['WEB_PAYMENT_LINK_SOCKET'], int(os.environ['WEB_PAYMENT_LINK_UID']))
        filename = Path(os.environ['WEB_PAYMENT_HOST_CONFIG'])
        return cls(directory, config, _hosts(values['song_hosts']) if 'song_hosts' in values else (), role, writer_hostname(filename),
                   _switch('WEB_CLOSED_SALES_APPROVED'), _switch('WEB_CLOSED_PROVIDER_APPROVED'),
                   (_hosts(values['kling_source_hosts']), _hosts(values['kling_download_hosts'])) if kling else (),
                   tuple(_hosts(values['heygen_' + kind + '_hosts']) for kind in ('source','audio','video')) if heygen else (),
                   Path(values['heygen_examples_dir']) if heygen else None, routes, terms_sha256, public_registration)


class WorkingCommerce:
    def __init__(self, settings, privacy, finance, profile, *, approved_emails, clock=time.time):
        if (not settings.working_commerce or type(privacy) is not WorkingWebPrivacy
                or type(finance) is not ImageClient or type(profile) is not WorkingProfile
                or privacy.service._repository.path != settings.web_privacy_registry):
            raise ValueError('Working authority profile required')
        if finance.endpoint == profile.link_role:
            raise ValueError('Separate payment and rights service endpoints required')
        if not approved_emails or len(approved_emails) > 10:
            raise ValueError('Working cabinet needs approved login recipients')
        if profile.issue_links and not profile.provider_approved:
            raise ValueError('Payment issuance requires approval for working fulfillment')
        self.approved_emails = None if profile.public_registration else frozenset(approved_emails)
        self.image_routes = profile.image_routes
        self.cabinet = None
        self.admin_accounts = frozenset(settings.admin_accounts)
        self.wallet_ready = False
        self.worker_available = False
        self.provider_approved = profile.provider_approved
        self.web_privacy, self.finance = privacy, finance
        directory = secure_directory(profile.directory)
        self.store = Store(settings.database, clock=clock, working=True)
        lifecycle = WorkingMediaAccess(settings.database, fulfillment=self.image_routes is None)
        media = WorkingMedia(secure_directory(directory / 'local'), directory / 'local-media.sqlite3', lifecycle)
        self.data = WorkingAccountData(settings.database, settings.secret, media)
        self.payment = self.data.payment = CoreCheckout(SplitWebCheckout(
            WebCheckoutStore(settings.database, hostname=profile.form_hostname), profile.link_role,
            clock=clock, issue_enabled=profile.issue_links), settings.database)
        self.data.snapshot.core_orders = True
        self.data.image_wallet, self.data.media_clock = finance, clock
        from hmac import digest

        self.consent = PostcardPrivacy(privacy, digest(settings.secret, b'working-commerce-scopes-1', 'sha256'),
                                       terms_sha256=profile.terms_sha256)
        self.postcards = Postcards(self.store, finance, self.consent, media, None)
        self.postcards.editor_provider = MaxImageProvider(profile.media_config)
        self.postcards.unlimited_owner = self.unlimited_owner
        self.data.owner_image_receipt = self.postcards.owner_image_receipt
        private = WorkingPostcardMedia(secure_directory(directory / 'private-render'), lifecycle, profile.media_config)
        self.postcards.private_media = self.data.private_postcards = private
        self.worker = PostcardWorker(Editor(self, directory, private_media=private), directory)
        self.service_orders = self.fulfillment = None
        if self.image_routes is not None:
            return
        self.service_orders = self.data.service_orders = ServiceOrders(self, MaxSongProvider(profile.media_config, profile.song_hosts))
        self.service_orders.editor = self.worker.editor
        motion = (MaxMotionFulfillment(profile.media_config, source_hosts=profile.kling_hosts[0],
                                       download_hosts=profile.kling_hosts[1], approved=True)
                  if profile.kling_hosts else None)
        provider = MaxFulfillmentProvider(MaxPhotoFulfillment(profile.media_config), motion)
        ded = None
        if profile.heygen_hosts:
            from dataclasses import replace
            from ded_moroz import Settings
            from .max_ded_moroz import MaxDedMorozProvider

            source_hosts, audio_hosts, video_hosts = profile.heygen_hosts
            settings = replace(Settings.from_config(profile.media_config), examples=profile.heygen_examples)
            ded = MaxDedMorozProvider(profile.media_config, settings,
                                      source_hosts=source_hosts, audio_hosts=audio_hosts, video_hosts=video_hosts)
        self.fulfillment = self.data.fulfillment = Fulfillment(self, self.worker.editor, provider, ded_provider=ded)

    async def unlimited_owner(self, owner):
        return (self.cabinet is not None and owner in self.admin_accounts
                and WEB_GENERATION_OWNER in self.cabinet.administrators
                and await self.cabinet.email(owner) == WEB_GENERATION_OWNER
                and await self.allows_account(owner))

    async def allows_account(self, owner):
        async with connect(self.store.path, 5, readonly=True) as db:
            record = await one(db, """SELECT provider_subject FROM account_identities
                WHERE account_id=? AND provider='email' AND verified_at IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM account_link_restrictions WHERE account_id=?)""", (owner, owner))
        return record is not None and (self.approved_emails is None or record['provider_subject'] in self.approved_emails)

    async def trial(self, owner):
        from web_api.security import APIError

        if self.image_routes is not None and (
                not self.worker_available or not await self.consent.active_terms()):
            raise APIError(409, 'generation_unavailable')
        await claim_trial(self.store, self.data.ledger, owner, authority=self.finance)

    async def prepare(self, *, check_wallet=True):
        from media_lifecycle_runtime import operator_summary

        if await asyncio.to_thread(operator_summary) is None:
            raise ValueError('The existing working media lifecycle must be readable')
        async with connect(self.store.path, 5, readonly=True) as db:
            guard = await target_guard(db)
            scope = await one(db, 'SELECT identity FROM live_payment_scope')
            cohort = await source_marker(db)
            if (guard is None or guard[1] != 'web' or not guard[3].startswith('ed25519:')
                    or scope != {'identity': guard[0]} or cohort is None):
                raise ValueError('Prepare the witnessed Web payment scope and image rights before startup')
        if check_wallet:
            await self.verify_wallet(cohort)
        await install_working_index(self.store.path)
        await self.store.install()
        if self.image_routes is not None:
            if not await self.consent.active_terms():
                raise ValueError('Approved Web purchase terms are not active')
        else:
            await self.service_orders.install()
            await self.fulfillment.install()
        return cohort

    async def verify_wallet(self, cohort=None):
        await self.finance.require_cohort(cohort or self.finance.cohort)
        if self.image_routes is not None and await self.finance.call(None, 'image_profile') is not True:
            raise ValueError('Web images require the restricted wallet write profile')
        self.wallet_ready = True

    async def require_sale_wallet(self):
        if self.image_routes is None:
            return
        from accounts.errors import AccountError
        from entitlements.errors import EntitlementError
        from payment_receipts.registry import RegistryUnavailable
        from web_api.security import APIError

        if not self.worker_available:
            raise APIError(503, 'generation_unavailable')
        try:
            await self.verify_wallet()
        except (AccountError, EntitlementError, RegistryUnavailable, ValueError, OSError):
            raise APIError(503, 'wallet_unavailable') from None

    async def _fulfill(self):
        log = get_logger(__name__)
        while True:
            try:
                if await self.fulfillment.tick():
                    continue
            except Exception as error:
                log.event('request_failed', stage='working_web_fulfillment', error=error)
            await asyncio.sleep(1)

    @asynccontextmanager
    async def running(self, app):
        if self.cabinet is None:
            async with self.run_commerce():
                yield
        else:
            # The register's original readiness ordering needs the Web WAL
            # keeper and Web Unix HTTP endpoint before the wallet can start.
            async with self.cabinet.running(app):
                cohort = await self.prepare(check_wallet=False)
                task = asyncio.create_task(self._start_with_wallet(cohort))
                try:
                    yield
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def _start_with_wallet(self, cohort):
        from accounts.errors import AccountError
        from entitlements.errors import EntitlementError
        from payment_receipts.registry import RegistryUnavailable

        log = get_logger(__name__)
        while not self.wallet_ready:
            try:
                await self.verify_wallet(cohort)
            except (AccountError, EntitlementError, RegistryUnavailable, OSError, ValueError) as error:
                log.event('request_failed', stage='web_image_wallet_wait', error=error)
                await asyncio.sleep(2)
        if self.provider_approved:
            try:
                async with self.image_worker():
                    await asyncio.Event().wait()
            except Exception as error:
                log.event('request_failed', stage='web_image_worker', error=error)

    @asynccontextmanager
    async def image_worker(self):
        async with self.worker.running():
            self.worker_available = True
            try:
                yield
            finally:
                self.worker_available = False

    @asynccontextmanager
    async def run_commerce(self):
        await self.prepare()
        if not self.provider_approved:
            yield
            return
        if self.image_routes is not None:
            async with self.image_worker():
                yield
            return
        async with self.worker.running(), self.service_orders.running():
            await self.fulfillment.recover()
            task = asyncio.create_task(self._fulfill())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
