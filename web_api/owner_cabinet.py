"""Small production Web role for owner access and account records only."""

import argparse
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import stat

from accounts.migrations import inspect_schema, migrate
from accounts.models import normalize_email
from accounts.storage import connect
from auth.smtp import SMTPEmailSender, SMTPSettings
from privacy.models import Permission
from privacy.repository import WorkingPrivacyRepository

from .account_data.service import WorkingAccountData
from .account_data.workspace import install_working_index
from .closed_runtime import ClosedSender
from .config import APISettings
from .privacy_backend import WorkingWebPrivacy


class OwnerCabinet:
    def __init__(self, settings, root, approved, administrators, *, account_reader_gid=None):
        forbidden = (
            settings.working_commerce, settings.web_commerce_enabled,
            settings.web_account_data_enabled, settings.web_postcard_generation_enabled,
            settings.web_postcard_upload_enabled, settings.web_prodamus_enabled,
            settings.article_database, settings.public_stats_database,
        )
        if (settings.environment != 'production' or not settings.web_privacy_enabled or any(forbidden)
                or not approved or len(approved) > 10 or not administrators or not administrators <= approved):
            raise ValueError('The owner cabinet requires private Web settings and an explicit allowlist.')
        if (root.resolve(strict=True) != root or settings.database != root / 'accounts.sqlite3'
                or settings.web_privacy_registry != root / 'privacy.sqlite3'):
            raise ValueError('The owner cabinet uses its own canonical data directory.')
        if account_reader_gid is not None and not 0 < account_reader_gid < 2**32-1:
            raise ValueError('Use an explicit non-root accounts reader group.')
        info = root.stat()
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != os.getuid() or (mode != 0o700 and (mode, info.st_gid) != (0o710, account_reader_gid)):
            raise ValueError('The owner cabinet data directory must belong to its service UID.')
        for path in (settings.database, settings.web_privacy_registry):
            if path.exists() or path.is_symlink():
                info = path.lstat()
                limited_read = path == settings.database and (stat.S_IMODE(info.st_mode), info.st_gid) == (0o640, account_reader_gid)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                        or (info.st_mode & 0o077 and not limited_read)):
                    raise ValueError('Use private Web-local database files.')
        self.settings = settings
        self.approved = approved
        self.administrators = administrators
        self.wallet = None
        if settings.max_linking_enabled:
            from account_linking.ipc import configured_image_wallet
            from entitlements.models import token

            cohort = token(os.environ.get('WEB_IMAGE_AUTHORITY_COHORT'))
            self.wallet = configured_image_wallet(cohort=cohort)
            if self.wallet is None:
                raise ValueError('Owner linking requires the separate image rights service')
        self.data = WorkingAccountData(settings.database, settings.secret, None, read_only=True)
        self.privacy = None

    async def email(self, account_id):
        async with connect(self.settings.database, 1, readonly=True) as db:
            cursor = await db.execute("""SELECT provider_subject FROM account_identities
                WHERE account_id=? AND provider='email' AND verified_at IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM account_link_restrictions r WHERE r.account_id=account_identities.account_id)""", (account_id,))
            record = await cursor.fetchone()
        return record[0] if record else None

    async def allows_account(self, account_id):
        return await self.email(account_id) in self.approved

    async def role(self, account_id):
        role = {'admin': await self.email(account_id) in self.administrators}
        if self.wallet is not None:
            role['max_linking'] = True
        return role

    async def counts(self):
        async with connect(self.settings.database, 1, readonly=True) as db:
            cursor = await db.execute("""SELECT
                (SELECT count(*) FROM accounts) AS accounts,
                (SELECT count(*) FROM account_data_orders) AS orders,
                (SELECT count(*) FROM account_data_works) AS works""")
            return dict(await cursor.fetchone())

    def load_privacy(self):
        if self.privacy is None:
            self.privacy = WorkingWebPrivacy(WorkingPrivacyRepository(self.settings.web_privacy_registry))
        return self.privacy

    async def prepare(self):
        database = self.settings.database
        if not database.exists():
            os.close(os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        await migrate(database)
        await install_working_index(database)
        registry = self.settings.web_privacy_registry
        if not registry.exists():
            WorkingPrivacyRepository.initialize(registry)

    @asynccontextmanager
    async def running(self, app):
        if await inspect_schema(self.settings.database) != 'applied':
            raise ValueError('Prepare the private accounts database first.')
        await self.counts()
        required = (Permission.PERSONAL_DATA, Permission.TERMS)
        privacy = self.load_privacy()
        if not await privacy.run(lambda: all(privacy.service.current_document(kind) for kind in required)):
            raise ValueError('Activate the approved Web terms and personal-data consent first.')
        yield


def _addresses(key):
    return frozenset(normalize_email(address.strip()) for address in os.environ[key].split(',') if address.strip())


def configured_cabinet():
    reader = os.getenv('BOTMAX_OWNER_ACCOUNT_READER_GID')
    return OwnerCabinet(APISettings.from_env(), Path(os.environ['BOTMAX_OWNER_DATA_ROOT']),
                        _addresses('BOTMAX_CLOSED_SMTP_RECIPIENTS'), _addresses('BOTMAX_CLOSED_ADMIN_EMAILS'),
                        account_reader_gid=int(reader) if reader is not None else None)


def owner_app():
    from .app import create_app

    cabinet = configured_cabinet()
    mail = SMTPEmailSender(SMTPSettings.from_env())
    return create_app(cabinet.settings, sender=ClosedSender(cabinet.approved, mail),
                      privacy_backend=cabinet.load_privacy(), owner_cabinet=cabinet)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'check'))
    args = parser.parse_args()
    async def execute():
        cabinet = configured_cabinet()
        if args.action == 'prepare':
            await cabinet.prepare()
        else:
            SMTPSettings.from_env()
            async with cabinet.running(None):
                pass
    asyncio.run(execute())


if __name__ == '__main__':
    main()
