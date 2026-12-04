"""Synthetic source snapshot for the local TEST application. Never imported by Web runtime."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from secrets import token_bytes
import shutil
import sqlite3
from uuid import UUID, uuid4

from accounts.models import VerifiedIdentity
from accounts.repository import AccountRepository
from entitlements.models import GrantSpec, VerifiedGrantEvent
from entitlements.service import EntitlementService
from media_registry import registry_connection
from privacy.lifecycle.inventory import TestInventory
from privacy.lifecycle.models import Category, Material, Operator, Role, Store
from privacy.lifecycle.policies import PROPOSED, PolicyStatus
from privacy.lifecycle.repository import Checkpoint, SyntheticLifecycleRepository, SyntheticWitnessRepository
from privacy.lifecycle.service import LifecycleService
from privacy.models import Actor
from privacy.errors import RegistryUnavailable
from web_api.account_data.media import MIME, SyntheticMedia
from web_api.account_data.repository import SNAPSHOT_VERSION
from web_api.account_data.service import SyntheticAccountData

EMAILS = ('studio@example.test', 'guest@example.test', 'empty@example.test')
MAX_ACTOR = 8201

_SOURCE_COLUMNS = {
    'payment_orders': 'credits INTEGER NOT NULL DEFAULT 1',
    'photo_orders': "tariff INTEGER DEFAULT 590, generation_status TEXT DEFAULT 'awaiting_payment'",
    'audio_orders': """audio_format TEXT DEFAULT 'fun', submit_started INTEGER DEFAULT 0, job_id TEXT,
                       running INTEGER DEFAULT 0, delivered INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
                       free_access INTEGER DEFAULT 0, regeneration_used INTEGER DEFAULT 0, tracks_json TEXT""",
    'musical_orders': """tariff TEXT DEFAULT 'direct', running INTEGER DEFAULT 0, delivered INTEGER DEFAULT 0,
                         failed INTEGER DEFAULT 0, input_ready INTEGER DEFAULT 0, prepaid INTEGER DEFAULT 0, result_url TEXT""",
    'animation_orders': """tariff TEXT DEFAULT 'one', quantity INTEGER DEFAULT 1,
                           is_admin INTEGER DEFAULT 0, promo_bonus INTEGER DEFAULT 0""",
    'cartoon_orders': "tariff TEXT DEFAULT 'short', theme TEXT DEFAULT 'mother', result_url TEXT",
    'ded_moroz_payments': "claimed_id TEXT, variant TEXT DEFAULT 'single', children_count INTEGER",
}
_SCHEMA = """
CREATE TABLE account_data_test_format(version TEXT PRIMARY KEY);
CREATE TABLE account_data_owners(account_id TEXT PRIMARY KEY REFERENCES accounts(id), native_owner INTEGER UNIQUE NOT NULL);
CREATE TABLE account_data_max_policy(account_id TEXT PRIMARY KEY REFERENCES account_data_owners(account_id),
                                    max_user_id INTEGER NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)));
CREATE TABLE account_data_orders(
  public_id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
  ordinal INTEGER NOT NULL, source TEXT NOT NULL, source_ref TEXT NOT NULL, product TEXT NOT NULL,
  title TEXT NOT NULL, created_at TEXT, UNIQUE(source,source_ref), UNIQUE(account_id,public_id));
CREATE INDEX data_orders_page ON account_data_orders(account_id,ordinal DESC,public_id DESC);
CREATE TABLE account_data_works(
  public_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, order_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
  product TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL, kind TEXT NOT NULL, created_at TEXT,
  asset_id TEXT UNIQUE, FOREIGN KEY(account_id,order_id) REFERENCES account_data_orders(account_id,public_id));
CREATE INDEX data_works_page ON account_data_works(account_id,ordinal DESC,public_id DESC);
CREATE INDEX data_works_filtered_page ON account_data_works(account_id,product,ordinal DESC,public_id DESC);
CREATE TABLE photo_results(order_id TEXT, slot INTEGER, delivered INTEGER, PRIMARY KEY(order_id,slot));
CREATE TABLE animation_jobs(order_id TEXT, user_id INTEGER, slot INTEGER, status TEXT, task_id TEXT,
                            PRIMARY KEY(order_id,slot));
CREATE TABLE ded_moroz_orders(id TEXT PRIMARY KEY, user_id INTEGER, status TEXT, payment_order_id TEXT,
                              notified INTEGER, output_path TEXT, output_url TEXT);
"""
STAMP = '2026-11-26T10:00:00Z'


def prepare_legacy_auth_db(db):
    db.execute('''CREATE TABLE users(user_id INTEGER PRIMARY KEY, balance INTEGER, free_trial_used INTEGER,
                                   promo_image_balance INTEGER, free_animation_count INTEGER)''')
    db.execute('INSERT INTO users VALUES (?,17,1,3,2)', (MAX_ACTOR,))


class Seed:
    def __init__(self, db, media, registry, subjects):
        self.db, self.media, self.registry = db, media, registry
        self.subjects = subjects
        self.positions = {'studio': 0, 'guest': 0}
        for table, columns in _SOURCE_COLUMNS.items():
            db.execute(f'''CREATE TABLE {table} (
                order_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, status TEXT NOT NULL,
                amount_kopecks INTEGER NOT NULL, provider_payment_id TEXT, paid_at TEXT, {columns})''')

    def order(self, profile, ref, source, product, title, status='paid', **values):
        owner, native = self.subjects[profile]
        self.positions[profile] += 1
        ordinal = self.positions[profile]
        public = str(uuid4())
        paid = status in ('paid', 'manual', 'completed')
        self.db.execute(f"""INSERT INTO {source} (order_id,user_id,status,amount_kopecks,provider_payment_id,paid_at
                         {''.join(',' + column for column in values)})
                         VALUES ({','.join('?' for _ in range(6 + len(values)))})""",
                        (ref, native, status, 1, 'TEST-receipt-' + ref if paid else None,
                         STAMP if paid else None, *values.values()))
        self.db.execute('INSERT INTO account_data_orders VALUES (?,?,?,?,?,?,?,?)',
                        (public, owner, ordinal, source, ref, product, title, STAMP))
        return public

    def work(self, profile, order, title, product, kind, state, file=None):
        owner, _ = self.subjects[profile]
        public = str(uuid4())
        asset = uuid4().hex if file else None
        self.positions[profile] += 1
        if file:
            # Vite denies the source directory and the HTTP adapter serves only the detached copy.
            source = Path(__file__).resolve().parents[2] / 'tests' / 'fixtures' / 'web-account-media' / file
            path = self.media / asset
            shutil.copyfile(source, path)
            path.chmod(0o400)
            digest = hashlib.sha256()
            with path.open('rb') as data:
                for chunk in iter(lambda: data.read(64 * 1024), b''):
                    digest.update(chunk)
            self.registry.execute('INSERT INTO media_objects VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                  (asset, 'TEST-private', asset, 'account', owner, order, 'TEST-' + asset,
                                   digest.hexdigest(), path.stat().st_size, MIME[kind], 'ready', 1, 'order'))
        self.db.execute('INSERT INTO account_data_works VALUES (?,?,?,?,?,?,?,?,?,?)',
                        (public, owner, order, self.positions[profile], product, title, state, kind, STAMP, asset))


def populate(seed):
    # Date/ordinal assignment is internal. Public DTOs do not expose the native references.
    a = 'studio'
    order = seed.order(a, 'TEST-101', 'ded_moroz_payments', 'ded-moroz', 'Бумажный самолёт', claimed_id='TEST-ded-claim')
    seed.db.execute('INSERT INTO ded_moroz_orders VALUES (?,?,?,?,?,?,?)',
                    ('TEST-ded-claim', seed.subjects[a][1], 'cancelled', 'TEST-101', 0, None, None))
    seed.order(a, 'TEST-102', 'ded_moroz_payments', 'ded-moroz', 'Праздничный привет', 'pending')
    card = seed.order(a, 'TEST-103', 'payment_orders', 'postcards', 'Тёплые слова')
    song = seed.order(a, 'TEST-104', 'audio_orders', 'songs', 'Тихий вечер')
    cartoon = seed.order(a, 'TEST-105', 'cartoon_orders', 'cartoons', 'Бумажная история', 'manual')
    photo = seed.order(a, 'TEST-106', 'photo_orders', 'photosessions', 'Мягкий свет', generation_status='queued')
    seed.db.execute('INSERT INTO photo_results VALUES (?,?,?)', ('TEST-106', 1, 0))
    musical = seed.order(a, 'TEST-107', 'musical_orders', 'musical-postcards', 'Зимние огни', input_ready=1,
                         result_url='synthetic:source-result')
    animation = seed.order(a, 'TEST-108', 'animation_orders', 'animation', 'Первый снег')
    seed.db.execute('INSERT INTO animation_jobs VALUES (?,?,?,?,?)',
                    ('TEST-108', seed.subjects[a][1], 1, 'creating', None))
    delivered = seed.order(a, 'TEST-109', 'audio_orders', 'songs', 'Мелодия для близких',
                           delivered=1, tracks_json='[{}]', job_id='TEST-accepted')
    dream = seed.order(a, 'TEST-110', 'payment_orders', 'vision-board', 'Светлая мечта')
    seed.work(a, order, 'Зимнее поздравление', 'ded-moroz', 'video', 'unavailable')
    seed.work(a, cartoon, 'Бумажная история', 'cartoons', 'video', 'recovery')
    seed.work(a, animation, 'Первый снег', 'animation', 'video', 'error')
    seed.work(a, photo, 'Мягкий свет', 'photosessions', 'image', 'processing')
    seed.work(a, musical, 'Зимние огни', 'musical-postcards', 'video', 'ready', 'test-motion.mp4')
    seed.work(a, delivered, 'Мелодия для близких', 'songs', 'audio', 'ready', 'test-tone.mp3')
    seed.work(a, dream, 'Светлая мечта', 'vision-board', 'image', 'ready', 'dream.webp')
    seed.work(a, card, 'Тёплые слова', 'postcards', 'image', 'ready', 'card.webp')
    b = 'guest'
    guest = seed.order(b, 'TEST-201', 'payment_orders', 'postcards', 'Гостевая открытка')
    seed.work(b, guest, 'Гостевая открытка', 'postcards', 'image', 'ready', 'winter.webp')
    return song, photo


async def initialize_sources(path, directory):
    repo = AccountRepository(path)
    subjects = {}
    for index, email in enumerate(EMAILS):
        account = await repo.create_account_with_verified_email(
            email, verification=VerifiedIdentity('email', email, datetime.now(timezone.utc)))
        subjects[email.split('@')[0]] = (account.id, index + 9101)
    studio = subjects['studio'][0]
    media = directory / 'private'
    media.mkdir(mode=0o700)
    registry_path = directory / 'media.sqlite3'
    with closing(sqlite3.connect(path)) as db, db, registry_connection(registry_path, write=True) as registry:
        db.executescript(_SCHEMA)
        db.execute('INSERT INTO account_data_test_format VALUES (?)', (SNAPSHOT_VERSION,))
        db.executemany('INSERT INTO account_data_owners VALUES (?,?)', subjects.values())
        db.execute('INSERT INTO account_data_max_policy VALUES (?,?,1)', (studio, MAX_ACTOR))
        seed = Seed(db, media, registry, subjects)
        song, photo = populate(seed)

    ledger = EntitlementService(path)
    now = ledger.now()
    await ledger.grant(VerifiedGrantEvent(studio, 'synthetic', 'test-studio', now, (
        GrantSpec('photo_frame', 4, ('photosession',), order_ref=photo),
        GrantSpec('image_credit', 1, ('postcard', 'vision_board'), 'trial'),
        GrantSpec('animation', 2, ('animation',), 'promo'),
        GrantSpec('audio_order', 1, ('song_short',), order_ref=song),
    )), idempotency_key='test-grant-studio')
    reservation = await ledger.reserve(studio, 'audio_order', 'song_short', 1, order_ref=song,
                                       generation_ref='test-generation', idempotency_key='test-reserve')
    await ledger.mark_submitting(studio, reservation.id, idempotency_key='test-submitting')
    await ledger.mark_uncertain(studio, reservation.id, idempotency_key='test-uncertain')
    await ledger.grant(VerifiedGrantEvent(subjects['guest'][0], 'synthetic', 'test-guest', now, (
        GrantSpec('image_credit', 6, ('postcard', 'vision_board'), 'paid'),
    )), idempotency_key='test-grant-guest')

    primary, independent = directory / 'lifecycle', directory / 'independent'
    primary.mkdir(mode=0o700)
    independent.mkdir(mode=0o700)
    SyntheticLifecycleRepository.initialize(primary / 'lifecycle.sqlite3')
    witness = SyntheticWitnessRepository.initialize(independent / 'witness.sqlite3')
    checkpoint = witness.checkpoint()
    (independent / 'checkpoint.json').write_text(json.dumps([checkpoint.identity, checkpoint.sequence]))
    return open_sources(path, directory)


def inventory(path):
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            works = db.execute('SELECT public_id,account_id,kind FROM account_data_works WHERE asset_id IS NOT NULL LIMIT 129').fetchall()
            inputs = []
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='web_postcards'").fetchone():
                columns = {column[1] for column in db.execute('PRAGMA table_info(web_postcards)')}
                category = "CASE editor WHEN 1 THEN 'source_photo' ELSE 'image' END" if 'editor' in columns else "'image'"
                inputs = db.execute(f"SELECT material_id,owner,{category} FROM web_postcards LIMIT 129").fetchall()
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='web_fulfillment_orders'").fetchone():
                inputs.extend(db.execute("SELECT id,owner,'order' FROM web_fulfillment_orders LIMIT 129"))
                inputs.extend((str(UUID(asset)), owner, category) for asset, owner, category in db.execute('''
                    SELECT i.asset,o.owner,CASE o.subject WHEN 'child' THEN 'child_photo'
                        WHEN 'third_party' THEN 'third_party_photo' ELSE 'source_photo' END
                    FROM web_fulfillment_inputs i JOIN web_fulfillment_orders o ON o.id=i.order_id LIMIT 129'''))
    except sqlite3.Error:
        raise RegistryUnavailable('TEST inventory store is unavailable.') from None
    return TestInventory(tuple(
        Material(ref, Actor.from_web(owner).subject, Category(kind), Store.PRIVATE_MEDIA)
        for ref, owner, kind in (*works, *inputs)
    ))


def open_sources(path, directory):
    primary, independent = directory / 'lifecycle', directory / 'independent'
    checkpoint = Checkpoint(*json.loads((independent / 'checkpoint.json').read_text()))
    lifecycle_repo = SyntheticLifecycleRepository(primary / 'lifecycle.sqlite3')
    witness = SyntheticWitnessRepository(independent / 'witness.sqlite3')
    witness.checkpoint(checkpoint)
    active = replace(PROPOSED, version='TEST-account-data', status=PolicyStatus.ACTIVE, environment='TEST')
    lifecycle = LifecycleService(lifecycle_repo, witness, checkpoint, TestInventory(()), policy=active,
                                 operators=tuple(Operator(str(uuid4()), role) for role in Role),
                                 inventory_provider=lambda: inventory(path))
    return SyntheticAccountData(path, token_bytes(32),
                                SyntheticMedia(directory / 'private', directory / 'media.sqlite3', lifecycle))
