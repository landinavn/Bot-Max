#!/usr/bin/env python3
"""Isolated kernel-UID regression, using synthetic data and no provider network."""
import asyncio
from contextlib import closing, suppress
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import time
from uuid import uuid4

import httpx

from accounts import AccountRepository, VerifiedIdentity
from accounts.storage import connect
from auth.security import generate_token
from account_linking.approved_terms import main as approve_terms
from privacy.documents import DocumentRegistry
from privacy.models import Actor, Permission, Scope
from privacy.repository import WorkingPrivacyRepository
from privacy.service import PrivacyService
from web_api.owner_cabinet import configured_cabinet, owner_app


OWNER, CONTROLLER, MAX, READER = 997, 993, 994, 982
NAMES = ('privacy.sqlite3', 'privacy.sqlite3.required', 'privacy.sqlite3.journals-checkpoint')
EMAIL = 'owner@example.test'


def fork_role(uid, groups, fn):
    pid = os.fork()
    if pid == 0:
        try:
            os.setgroups(groups)
            os.setgid(uid)
            os.setuid(uid)
            fn()
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    return pid


def wait(pid):
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0


def mode(path):
    info = path.stat()
    return info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)


async def startup(accounts, full, barrier=None):
    app = owner_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(base_url='https://app.wish-bot.ru',
                                    transport=httpx.ASGITransport(app=app)) as client:
            assert (await client.get('/api/v1/health/ready')).status_code == 200
            assert (await client.get('/api/v1/auth/privacy-notice')).json()['version'] == 'test-eight'
            if full:
                async with connect(accounts, 5) as db:
                    await db.execute("UPDATE accounts SET updated_at='fixture-after-startup'")
                    await db.commit()
                    assert await app.state.owner_cabinet.allows_account(account_id(accounts))
                key = generate_token()
                async with connect(accounts, 5) as db:
                    await app.state.auth.repository._insert_session(
                        db, str(uuid4()), account_id(accounts), key, int(time.time()))
                    await db.commit()
                response = await client.get('/api/v1/account/privacy/documents',
                                            cookies={app.state.settings.session_cookie:key})
                assert response.status_code == 200, response.text
                assert len(response.json()['documents']) == 8
                response = await client.get('/api/v1/account/privacy/history',
                                            cookies={app.state.settings.session_cookie:key})
                assert response.status_code == 200 and len(response.json()['events']) == 1
        if barrier is not None:
            ready, release = barrier
            os.write(ready, b'y')
            assert os.read(release, 1) == b'y'


def account_id(accounts):
    with closing(sqlite3.connect(accounts.as_uri()+'?mode=ro', uri=True)) as db:
        return db.execute('SELECT id FROM accounts').fetchone()[0]


def verify_controller(accounts, private):
    for suffix in ('','-wal','-shm'):
        path = Path(str(accounts)+suffix)
        assert mode(path) == (OWNER,READER,0o640)
        with path.open('rb') as stream:
            stream.read(1)
        try:
            os.open(path, os.O_RDWR)
        except PermissionError:
            pass
        else:
            raise AssertionError('Controller could open a Web file for writing')
    assert account_id(accounts)
    try:
        with closing(sqlite3.connect(accounts.as_uri()+'?mode=rw', uri=True)) as db:
            db.execute("UPDATE accounts SET updated_at='forbidden-controller-change'")
    except sqlite3.OperationalError as error:
        assert 'readonly' in str(error).lower()
    else:
        raise AssertionError('The controller obtained SQLite write access')
    for name in NAMES:
        denied(private / name)


def denied(path):
    try:
        path.read_bytes()
    except PermissionError:
        return
    raise AssertionError('Protected file is accessible')


def run():
    assert os.geteuid() == 0, 'Use an isolated container with a mapped root'
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        root.chmod(0o711)
        data, backup = root/'owner', root/'backup'
        for folder in (data, backup):
            folder.mkdir(mode=0o700)
            os.chown(folder,OWNER,READER)
        accounts = data/'accounts.sqlite3'
        private = data/'privacy'
        os.environ.update({
            'WEB_API_DATABASE':str(accounts), 'WEB_PRIVACY_REGISTRY':str(data/NAMES[0]),
            'WEB_API_AUTH_SECRET':'b'*64,'WEB_PRIVACY_ENABLED':'true','BOTMAX_OWNER_DATA_ROOT':str(data),
            'BOTMAX_CLOSED_SMTP_RECIPIENTS':EMAIL,'BOTMAX_CLOSED_ADMIN_EMAILS':EMAIL,
            'SMTP_HOST':'localhost','SMTP_PORT':'465','SMTP_FROM_EMAIL':'isolated@example.test',
            'SMTP_TLS_MODE':'tls','BOTMAX_OWNER_ACCOUNT_READER_GID':str(READER),
        })

        def prepare():
            import importlib.util
            import shutil

            async def provision():
                await configured_cabinet().prepare()
                return await AccountRepository(accounts).create_account_with_verified_email(
                    EMAIL, verification=VerifiedIdentity('email', EMAIL, datetime.now(timezone.utc)))

            account = asyncio.run(provision())
            registry = WorkingPrivacyRepository(data/NAMES[0])
            registry_id = registry.identity()
            content = 'Изолированные документы.'
            digest = sha256(content.encode()).hexdigest()
            docs = DocumentRegistry(registry).install_approved([
                (kind,'test-eight','ru',digest,content) for kind in Permission
            ],activate=True)
            PrivacyService(registry).confirm(Actor.from_web(account.id),Permission.MARKETING,Scope(),
                next(doc.reference for doc in docs if doc.kind is Permission.MARKETING),str(uuid4()))
            asyncio.run(startup(accounts,False))
            spec = importlib.util.spec_from_file_location('offline_move', Path(__file__).with_name('move-web-privacy.py'))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            for name in NAMES:
                shutil.copyfile(data/name,backup/name)
                (backup/name).chmod(0o600)
            assert module.move(data,backup,apply=True) == 'moved'
            assert module.move(data,backup,apply=True) == 'already_moved'
            assert WorkingPrivacyRepository(private/NAMES[0]).identity() == registry_id
            assert all((private/name).read_bytes() == (backup/name).read_bytes() for name in NAMES)
            text = backup/'synthetic-terms.txt'
            text.write_text(content)
            sys.argv = ['approved_terms',str(private/NAMES[0]),str(text),'test-nine',digest,'--activate']
            approve_terms()
            with sqlite3.connect(private/NAMES[0]) as db:
                before = sqlite3.connect(backup/NAMES[0])
                for table in ('consent_events','dispatch_events','registry_identity'):
                    assert db.execute('SELECT * FROM '+table).fetchall() == before.execute('SELECT * FROM '+table).fetchall()
                assert db.execute("SELECT * FROM documents WHERE kind!='max_linking_terms'").fetchall() == before.execute('SELECT * FROM documents').fetchall()
                assert db.execute("SELECT count(*) FROM documents WHERE kind='max_linking_terms' AND status='active'").fetchone()==(1,)
                before.close()
            os.chown(accounts,-1,READER)
            accounts.chmod(0o640)
            data.chmod(0o710)

        wait(fork_role(OWNER,[READER],prepare))
        os.environ['WEB_PRIVACY_REGISTRY'] = str(private/NAMES[0])
        for _ in range(2):
            read_ready, write_ready = os.pipe()
            read_release, write_release = os.pipe()

            def owner():
                # Match the Web service's umask and real supplementary reader group.
                os.umask(0o077)
                os.close(read_ready)
                os.close(write_release)
                asyncio.run(startup(accounts,True,(write_ready,read_release)))

            pid = fork_role(OWNER,[READER],owner)
            os.close(write_ready)
            os.close(read_release)
            try:
                assert os.read(read_ready,1) == b'y'
                wait(fork_role(CONTROLLER,[READER],lambda: verify_controller(accounts,private)))
                wait(fork_role(MAX,[],lambda: [denied(private / name) for name in NAMES]))
            finally:
                with suppress(BrokenPipeError):
                    os.write(write_release,b'y')
                os.close(write_release)
                os.close(read_ready)
                wait(pid)
    print('PASS: production lifespan, ready, 8 documents, consent history, ninth document, 2 WAL restarts, UID 993/994/997')


if __name__ == '__main__':
    run()
