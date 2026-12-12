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
from privacy.repository import WorkingPrivacyRepository, _check_directory

from .account_data.service import WorkingAccountData
from .account_data.workspace import install_working_index
from .closed_runtime import ClosedSender
from .config import APISettings
from .privacy_backend import WorkingWebPrivacy


def _check_accounts_file(path, reader_gid, *, shared):
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    shared_mode = mode == 0o640 and info.st_gid == reader_gid
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
            or (not shared_mode and (shared or mode != 0o600))):
        raise ValueError('Use private Web-local accounts files with the configured reader group.')


def _share_accounts_sidecar(path, reader_gid):
    """SQLite creation honors the writer's umask, so grant the reader explicitly."""
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
            or mode not in (0o600, 0o640) or info.st_gid not in (reader_gid, os.getegid())):
        raise ValueError('Unsafe shared accounts sidecar.')
    # The canonical data directory has a single trusted writer. Avoid opening
    # another descriptor here: closing it could drop SQLite's process locks.
    if info.st_gid != reader_gid:
        os.chown(path, -1, reader_gid, follow_symlinks=False)
    if mode != 0o640:
        os.chmod(path, 0o640, follow_symlinks=False)
    _check_accounts_file(path, reader_gid, shared=True)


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
        registry = settings.web_privacy_registry
        legacy = root / 'privacy.sqlite3'
        private = root / 'privacy' / 'privacy.sqlite3'
        if (root.resolve(strict=True) != root or settings.database != root / 'accounts.sqlite3'
                or registry not in (legacy, private)):
            raise ValueError('The owner cabinet uses its own canonical data directory.')
        if account_reader_gid is not None and not 0 < account_reader_gid < 2**32-1:
            raise ValueError('Use an explicit non-root accounts reader group.')
        info = root.lstat()
        mode = stat.S_IMODE(info.st_mode)
        shared = mode == 0o710 and info.st_gid == account_reader_gid
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or (mode != 0o700 and not shared):
            raise ValueError('The owner cabinet uses its own canonical data directory and owner.')
        if shared and registry == legacy:
            raise ValueError('The privacy registry must use a private subdirectory under a shared data directory.')
        if registry == private:
            _check_directory(private.parent)
        if os.path.lexists(root / '.privacy-registry-move'):
            raise ValueError('Finish the offline privacy registry move before starting.')
        other = legacy if registry == private else private
        if any(os.path.lexists(str(other) + suffix) for suffix in ('', '.required', '.journals-checkpoint')):
            raise ValueError('An unexpected privacy registry exists in the other layout.')
        accounts = settings.database
        if shared or os.path.lexists(accounts):
            _check_accounts_file(accounts, account_reader_gid, shared=shared)
        if os.path.lexists(registry):
            info = registry.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError('Use a private Web-local privacy registry.')
        self.shared_accounts_gid = account_reader_gid if shared else None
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
            if registry.parent != database.parent:
                raise ValueError('Restore or explicitly provision the existing private registry first.')
            WorkingPrivacyRepository.initialize(registry)

    @asynccontextmanager
    async def running(self, app):
        if self.shared_accounts_gid is not None:
            _check_accounts_file(self.settings.database, self.shared_accounts_gid, shared=True)
            for suffix in ('-wal','-shm','-journal'):
                sidecar = Path(str(self.settings.database) + suffix)
                if os.path.lexists(sidecar):
                    _share_accounts_sidecar(sidecar, self.shared_accounts_gid)
        if await inspect_schema(self.settings.database) != 'applied':
            raise ValueError('Prepare the private accounts database first.')
        await self.counts()
        required = (Permission.PERSONAL_DATA, Permission.TERMS)
        privacy = self.load_privacy()
        if not await privacy.run(lambda: all(privacy.service.current_document(kind) for kind in required)):
            raise ValueError('Activate the approved Web terms and personal-data consent first.')
        if self.shared_accounts_gid is None:
            yield
        else:
            # Keep initialized WAL and SHM available while read-only roles cannot create them.
            async with connect(self.settings.database, 5) as keeper:
                async with keeper.execute('PRAGMA journal_mode=WAL') as cursor:
                    if (await cursor.fetchone())[0] != 'wal':
                        raise ValueError('Shared accounts require SQLite WAL.')
                async with keeper.execute('SELECT count(*) FROM accounts') as cursor:
                    await cursor.fetchone()
                for suffix in ('-wal','-shm'):
                    _share_accounts_sidecar(Path(str(self.settings.database) + suffix), self.shared_accounts_gid)
                yield


def _addresses(key):
    return frozenset(normalize_email(address.strip()) for address in os.environ[key].split(',') if address.strip())


def configured_cabinet():
    reader = os.getenv('BOTMAX_OWNER_ACCOUNT_READER_GID')
    return OwnerCabinet(APISettings.from_env(), Path(os.environ['BOTMAX_OWNER_DATA_ROOT']),
                        _addresses('BOTMAX_CLOSED_SMTP_RECIPIENTS'), _addresses('BOTMAX_CLOSED_ADMIN_EMAILS'),
                        account_reader_gid=int(reader) if reader is not None else None)


def owner_app():
    if os.getenv('WEB_WORKING_COMMERCE') == 'true':
        if not os.getenv('WEB_IMAGE_ROUTES'):
            raise ValueError('The deployed cabinet requires an explicit Web image allowlist')
        from .closed_runtime import closed_app

        return closed_app()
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
