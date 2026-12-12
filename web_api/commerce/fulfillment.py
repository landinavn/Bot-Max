"""Private, separately authorized fulfillment for media packages and assisted orders."""
from dataclasses import dataclass
import json
import re
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from accounts.storage import connect
from commercial_catalog import FULFILLMENT_CATEGORIES, FULFILLMENT_PRODUCTS, QUOTED_PRODUCTS, SERVICE_RIGHTS, service_offers
from entitlements import VerifiedOutcome
from entitlements.errors import InsufficientRights
from media_lifecycle_runtime import fenced
from media_lifecycle_web import PUBLISH_NOTICE, UNPAID_SERVICE_WINDOW, notice_values
from private_media import MediaError
from privacy.errors import DocumentUnavailable, PrivacyAccessDenied
from privacy.models import Action, Actor, Permission, Product, Scope
from privacy.scope_mapping import MaterialSource, OrderSource
from web_api.privacy_backend import document_summary
from web_api.security import APIError
from web_payment_checkout import CheckoutConflict

from .store import index_order, one, timestamp
from .studio_review import PROOF_SCHEMA, SCHEMA as STUDIO_SCHEMA, SOURCE_SCHEMA, StudioReview
from .upload_storage import read_checked, save_private, thread_call
from .ded_moroz_review import DedMorozReview, SCHEMA as DED_SCHEMA, freeze as freeze_ded
from .max_ded_moroz import PRODUCTS as DED_PRODUCTS

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS web_fulfillment_orders (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES accounts(id),
        command TEXT NOT NULL, product TEXT NOT NULL, offer TEXT NOT NULL, subject TEXT NOT NULL,
        theme TEXT NOT NULL, second_theme TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
        submitted INTEGER NOT NULL DEFAULT 0, details TEXT NOT NULL DEFAULT '',
        stage TEXT NOT NULL DEFAULT 'draft' CHECK(stage IN ('draft','processing','manual','ready','expired')),
        quote_amount INTEGER, quote_revision TEXT, ready_at INTEGER,
        UNIQUE(owner,command), UNIQUE(owner,id)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS web_fulfillment_inputs (
        order_id TEXT NOT NULL REFERENCES web_fulfillment_orders(id), slot INTEGER NOT NULL,
        asset TEXT NOT NULL UNIQUE, checksum TEXT NOT NULL, size INTEGER NOT NULL, PRIMARY KEY(order_id,slot)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS web_fulfillment_slots (
        order_id TEXT NOT NULL REFERENCES web_fulfillment_orders(id), slot INTEGER NOT NULL,
        asset TEXT NOT NULL UNIQUE, work TEXT NOT NULL UNIQUE, reservation TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK(state IN ('queued','manual','submitting','polling','held','failed','ready')),
        provider_job TEXT, updated INTEGER NOT NULL, checksum TEXT, size INTEGER, ready_at INTEGER,
        attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt BETWEEN 1 AND 3),
        PRIMARY KEY(order_id,slot)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS web_fulfillment_audit (
        sequence INTEGER PRIMARY KEY, operator TEXT NOT NULL, order_id TEXT NOT NULL,
        action TEXT NOT NULL, observed INTEGER NOT NULL, slot INTEGER
    ) STRICT""",
    """CREATE INDEX IF NOT EXISTS web_fulfillment_work_queue
       ON web_fulfillment_slots(state,updated,order_id,slot)""",
)

ATTESTATIONS = {'third_party': Permission.THIRD_PARTY_PHOTO, 'child': Permission.CHILD_REPRESENTATIVE}
GROUP_ATTESTATIONS = {'group_adults': (Permission.THIRD_PARTY_PHOTO,),
                      'group_children': (Permission.THIRD_PARTY_PHOTO, Permission.CHILD_REPRESENTATIVE)}
POSITIVE = {Permission.PHOTO: Action.GRANT, **{p: Action.ATTEST for p in ATTESTATIONS.values()}}
PHOTO_GROUP_SUBJECTS = {
    'photo_temp_fam3': ('group_adults', 'group_children'),
    'photo_temp_fam4': ('group_adults', 'group_children'),
    **dict.fromkeys(('photo_temp_toddlers', 'photo_temp_mom_daughter', 'photo_temp_rabbit',
                    'photo_temp_mom_daughter_5'), ('group_children',)),
}
PHOTOS_OPTIONAL = frozenset(QUOTED_PRODUCTS)


def category(product):
    return FULFILLMENT_CATEGORIES[FULFILLMENT_PRODUCTS[product]]


def choices(product):
    family = FULFILLMENT_PRODUCTS[product]
    if family == 'photosession':
        from handlers import PHOTO_NY_ALL_TEMPLATES, PHOTO_STYLES
        from studio_photosessions import STUDIO_BIRTHDAY_CALLBACK

        return {**PHOTO_STYLES, STUDIO_BIRTHDAY_CALLBACK: 'День рождения в студии',
                **{key: label for key, (label, _) in PHOTO_NY_ALL_TEMPLATES.items()}}
    if family == 'cartoon':
        from handlers import CARTOON_THEMES
        if product in ('mother', 'mother_bday'):
            key = 'theme_' + product
            return {key: CARTOON_THEMES[key]}
        return {key: label for key, label in CARTOON_THEMES.items() if key not in ('theme_mother', 'theme_mother_bday')}
    if family == 'animation':
        return {'photo_animation': 'Оживить фото'}
    return {'default': 'Персональное оформление'}


def output_kind(product):
    return 'image' if product in ('photosession', 'custom_order') else 'video'


def required_photos(row, expected, *, ded_working=False):
    family = FULFILLMENT_PRODUCTS[row['product']]
    if row['product'] in PHOTOS_OPTIONAL or (ded_working and row['product'] == 'ded_family'):
        return 0
    return 2 if family == 'photosession' and expected == 7 else 1


def slot_key(identifier, slot):
    return f'web-fulfillment:{identifier}:{slot}'


def attempt_key(job):
    return slot_key(job['order_id'], job['slot']) + f":attempt:{job['attempt']}"


class RejectedMediaJob(RuntimeError):
    """The provider definitively failed without a usable result."""


@dataclass(frozen=True)
class CompletedMediaJob:
    data: bytes


class Fulfillment:
    def __init__(self, commerce, editor, provider, *, ded_provider=None):
        self.commerce, self.editor, self.provider = commerce, editor, provider
        self.store, self.ledger = commerce.store, commerce.data.ledger
        self.privacy = commerce.consent
        self.media = commerce.data.media
        self.studio = StudioReview(self)
        self.ded = DedMorozReview(self, ded_provider) if ded_provider else None

    async def install(self):
        async with self.store.write() as db:
            for ddl in (*SCHEMA, *DED_SCHEMA):
                await db.execute(ddl)
            fields = await db.execute('PRAGMA table_info(web_fulfillment_slots)')
            if not any(row['name'] == 'attempt' for row in await fields.fetchall()):
                await db.execute('ALTER TABLE web_fulfillment_slots ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt BETWEEN 1 AND 3)')
            fields = await db.execute('PRAGMA table_info(web_fulfillment_orders)')
            if not any(row['name'] == 'studio_review' for row in await fields.fetchall()):
                await db.execute('ALTER TABLE web_fulfillment_orders ADD COLUMN studio_review INTEGER NOT NULL DEFAULT 0 CHECK(studio_review IN (0,1))')
            await db.execute(STUDIO_SCHEMA)
            await db.execute(SOURCE_SCHEMA)
            await db.execute(PROOF_SCHEMA)

    def offers(self):
        offers = service_offers(self.store.now(), prefix=self.commerce.payment.web.offer_prefix)
        return {key:offer for key,offer in offers.items()
                if self.provider.offer_enabled(offer) or self.ded and offer.product in DED_PRODUCTS}

    def themes(self, product, *, offer=None):
        if self.ded and product in DED_PRODUCTS:
            return choices(product)
        return self.provider.themes(product, offer=offer)

    def _ded_order(self, row):
        return self.ded is not None and row['product'] in DED_PRODUCTS

    def catalog(self):
        offers = [dict(product=offer.product, code=offer.code, title=offer.name, quantity=offer.credits,
                       amount_kopecks=offer.amount_kopecks, themes=self.themes(offer.product, offer=offer.code))
                  for offer in self.offers().values() if offer.product in FULFILLMENT_PRODUCTS]
        offers.extend(dict(product=product, code='quote', title=title, quantity=1, amount_kopecks=None)
                      for product, title in QUOTED_PRODUCTS.items())
        return {'offers': offers, 'themes': {product: self.themes(product) for product in FULFILLMENT_PRODUCTS},
                'photo_subjects': PHOTO_GROUP_SUBJECTS if self.store.working else {}}

    async def _owned(self, db, owner, identifier):
        row = await one(db, 'SELECT * FROM web_fulfillment_orders WHERE id=? AND owner=?', (identifier, owner))
        if row is None:
            raise APIError(404, 'not_found')
        return row

    async def _checkout(self, db, row):
        return await one(db, 'SELECT order_num FROM web_checkout_drafts WHERE owner=? AND draft_id=?',
                         (row['owner'], row['id']))

    async def read(self, owner, identifier):
        async with connect(self.store.path, 3, readonly=True) as db:
            return await self._owned(db, owner, identifier)

    def _scope(self, row):
        actor = Actor.from_web(row['owner'])
        order = self.privacy.mapper.order(actor.subject, Product(FULFILLMENT_PRODUCTS[row['product']]),
                                          OrderSource.WEB_FULFILLMENT, UUID(row['id']).hex)
        return actor, self.privacy.mapper.material(actor.subject, order, MaterialSource.PRIVATE_MEDIA, UUID(row['id']).hex)

    def _required(self, row):
        if row['subject'] in GROUP_ATTESTATIONS:
            return (Permission.PHOTO, *GROUP_ATTESTATIONS[row['subject']])
        if self._photo_group(row['product'], row['theme'], row['second_theme']):
            # Old drafts did not distinguish adult-only groups. Require both attestations.
            return (Permission.PHOTO, *GROUP_ATTESTATIONS['group_children'])
        return (Permission.PHOTO, ATTESTATIONS[row['subject']]) if row['subject'] in ATTESTATIONS else (
            (Permission.PHOTO,) if row['subject'] == 'adult' else ())

    def permission_items(self, row):
        actor, scope = self._scope(row)
        service = self.privacy.service
        result = []
        for permission in self._required(row):
            latest, active, allowed = service.consent_status(actor, permission, scope)
            doc = service.current_document(permission) if active else None
            previous = service.material_withdrawal_document(actor, permission, scope)
            result.append(dict(permission=permission, allowed=allowed, last_action=latest.action if latest else None,
                               document={**document_summary(doc), 'text': doc.text} if doc else None,
                               withdrawal_document={**document_summary(previous), 'text': previous.text} if previous else None))
        return result

    def challenge(self, row, permission, action, reference, *, paid=False):
        actor, scope = self._scope(row)
        service = self.privacy.service
        if permission not in self._required(row) or action not in (POSITIVE[permission], Action.REVOKE, Action.DECLINE):
            raise PrivacyAccessDenied('Unexpected permission')
        if action is not Action.REVOKE and (row['stage'] in ('expired','ready') or
                                            not paid and self.store.now() >= row['expires']):
            raise APIError(409, 'draft_unavailable')
        doc = service.material_withdrawal_document(actor, permission, scope) if action is Action.REVOKE else service.current_document(permission)
        if doc is None or doc.reference != reference:
            raise DocumentUnavailable('Permission document changed')
        challenge = service.issue_challenge(actor, permission, scope, reference, action, ttl_seconds=180, enforce_budget=True)
        return dict(challenge=challenge.token, expires_at=challenge.expires_at)

    def decide(self, row, token, *, withdrawal=False):
        actor, scope = self._scope(row)
        self.privacy.service.consume_challenge_token(actor, token, permits=lambda permission, bound, action:
            bound == scope and permission in self._required(row) and (action is Action.REVOKE) == withdrawal)
        return self.permission_items(row)

    async def allowed(self, row):
        actor, scope = self._scope(row)
        service = self.privacy.service
        observed = await self.privacy.backend.run(lambda: all(service.has_permission(actor, permission, bound) for permission, bound in (
            (Permission.PERSONAL_DATA, Scope()), (Permission.TERMS, Scope()),
            *((permission, scope) for permission in self._required(row)),
        )))
        return observed and await self.media.lifecycle.processing_allowed(actor, row['id'])

    async def _require(self, row):
        if not await self.allowed(row):
            raise APIError(409, 'photo_permission_required')

    def _offer(self, row):
        return self.offers().get((row['product'], row['offer']))

    def _photo_group(self, product, theme, second_theme):
        if self.store.working and product == 'photosession':
            groups = tuple(PHOTO_GROUP_SUBJECTS[t] for t in (theme, second_theme) if t in PHOTO_GROUP_SUBJECTS)
            return min(groups, key=len, default=())
        return ()

    async def create(self, owner, command, product, offer, subject, theme, second_theme):
        fixed = self.offers().get((product, offer))
        if product not in FULFILLMENT_PRODUCTS or (fixed is None and (product not in QUOTED_PRODUCTS or offer != 'quote')):
            raise APIError(422, 'invalid_service_offer')
        themes = self.themes(product, offer=offer)
        photo_group = self._photo_group(product, theme, second_theme)
        if (theme not in themes or (bool(second_theme) != (product == 'photosession' and fixed.credits == 7))
                or (second_theme and (second_theme not in themes or second_theme == theme))
                or (subject == 'none' and product not in PHOTOS_OPTIONAL)
                or (product.startswith('ded_') and subject != 'child')
                or (theme == 'theme_bday_kid' and subject != 'child')
                or (photo_group and subject not in photo_group)
                or (not photo_group and subject in GROUP_ATTESTATIONS)):
            raise APIError(422, 'invalid_service_options')
        now, identifier = self.store.now(), str(uuid4())
        values = (product, offer, subject, theme, second_theme)
        async with self.store.write() as db:
            previous = await one(db, 'SELECT * FROM web_fulfillment_orders WHERE owner=? AND command=?', (owner, command))
            if previous:
                if tuple(previous[key] for key in ('product','offer','subject','theme','second_theme')) != values:
                    raise APIError(409, 'idempotency_conflict')
                return previous['id']
            await db.execute('''INSERT INTO web_fulfillment_orders
                (id,owner,command,product,offer,subject,theme,second_theme,created,expires,studio_review)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                             (identifier, owner, command, *values, now, now + UNPAID_SERVICE_WINDOW, int(product == 'multstudio')))
            await index_order(db, owner, identifier, 'web_fulfillment_orders',
                              fixed.name if fixed else QUOTED_PRODUCTS[product], now, product=category(product))
            await self.store.admit_media_retention(db, identifier, owner, now, FULFILLMENT_PRODUCTS[product])
        return identifier

    async def status(self, owner, identifier):
        async with connect(self.store.path, 3, readonly=True) as db:
            row = await self._owned(db, owner, identifier)
            order = await self._checkout(db, row)
            cursor = await db.execute('SELECT slot,state,work FROM web_fulfillment_slots WHERE order_id=? ORDER BY slot', (identifier,))
            slots = [dict(item) for item in await cursor.fetchall()]
            cursor = await db.execute('SELECT slot FROM web_fulfillment_inputs WHERE order_id=? ORDER BY slot', (identifier,))
            photos = [item[0] for item in await cursor.fetchall()]
        payment = None
        fixed = self._offer(row)
        quantity = fixed.credits if fixed else 1
        amount = fixed.amount_kopecks if fixed else row['quote_amount']
        if order:
            view = await self.commerce.payment.read(owner, order['order_num'][4:], product=row['product'])
            state = await self.commerce.payment.display(view)
            payment = dict(id=view.intent.order.order_num[4:], state=state,
                           payment_url=view.payment_link if state == 'pending' else None,
                           payment_flow='prodamus_mock' if self.commerce.payment.synthetic else 'prodamus',
                           simulator=self.commerce.payment.link_token(view))
            amount, quantity = view.intent.order.amount_kopecks, view.intent.credits
        stage = 'expired' if row['stage'] == 'draft' and not order and self.store.now() >= row['expires'] else row['stage']
        ded_working = self._ded_order(row)
        return dict(id=identifier, product=row['product'], offer=row['offer'], subject=row['subject'], theme=row['theme'],
                    stage=stage, submitted=bool(row['submitted']), amount_kopecks=amount,
                    studio_review=bool(row['studio_review']),
                    ded_review=ded_working,
                    quote_revision=row['quote_revision'], quantity=quantity, photos=photos,
                    photo_limit=(0 if row['subject'] == 'none' else quantity if row['product'] == 'animation'
                                 else 6 if row['product'] in PHOTOS_OPTIONAL else required_photos(row, quantity)),
                    required_photos=required_photos(row, quantity, ded_working=ded_working), slots=[dict(slot=item['slot'], state=item['state'],
                        work=item['work'] if item['state'] == 'ready' else None) for item in slots], checkout=payment)

    async def _editable(self, db, owner, identifier, *, pending=False):
        row = await self._owned(db, owner, identifier)
        order = await self._checkout(db, row)
        if row['stage'] != 'draft' or (order and not pending) or (not order and self.store.now() >= row['expires']):
            raise APIError(409, 'draft_unavailable')
        return row

    @fenced
    async def store_photo(self, owner, identifier, slot, request, size, mime, recheck):
        row = await self.read(owner, identifier)
        await self._require(row)
        if row['subject'] == 'none':
            raise APIError(409, 'photo_permission_required')
        status = await self.status(owner, identifier)
        if not 1 <= slot <= status['photo_limit']:
            raise APIError(422, 'invalid_service_source')
        paid = status['checkout'] and status['checkout']['state'] == 'paid'
        continuing = row['product'] == 'animation' and paid and status['stage'] in ('draft','processing')
        if not continuing and (status['stage'] != 'draft' or status['checkout'] or row['submitted']):
            raise APIError(409, 'draft_unavailable')
        if slot in status['photos']:
            raise APIError(409, 'photo_slot_used')
        async with self.editor.images.slot:
            await thread_call(self.editor.images.require_space)
            data = await self.editor.images.receive(request, size, mime)
        if not await recheck():
            raise APIError(401, 'unauthenticated')
        await self._require(await self.read(owner, identifier))
        # The immutable per-slot key permits recovery after the media write and before SQL commit.
        from uuid import uuid5
        asset = uuid5(UUID(identifier), f'input:{slot}').hex
        async with self.store.write() as db:
            current = await self._owned(db, owner, identifier)
            if not continuing or current['stage'] not in ('draft','processing'):
                current = await self._editable(db, owner, identifier)
                if current['submitted']:
                    raise APIError(409, 'draft_locked')
            if await one(db, 'SELECT 1 FROM web_fulfillment_inputs WHERE order_id=? AND slot=?', (identifier, slot)):
                raise APIError(409, 'photo_slot_used')
            checksum, length = await thread_call(save_private, self.editor.media, asset, owner, identifier,
                                                 f'web-fulfillment-input:{slot}', data, self.store.now(), retry=True)
            await db.execute('INSERT INTO web_fulfillment_inputs VALUES (?,?,?,?,?)', (identifier, slot, asset, checksum, length))

    @fenced
    async def submit(self, owner, identifier, details):
        row = await self.read(owner, identifier)
        await self._require(row)
        children = details['children']
        saved = freeze_ded(row['product'], details) if self._ded_order(row) else json.dumps(details, ensure_ascii=False)
        if row['product'] == 'ded_single' and len(children) != 1 or row['product'] == 'ded_family' and not 2 <= len(children) <= 6:
            raise APIError(422, 'invalid_service_options')
        if children and row['subject'] != 'child':
            raise APIError(422, 'invalid_service_options')
        async with self.store.write() as db:
            row = await self._editable(db, owner, identifier)
            offer = self._offer(row)
            if offer is None and row['product'] not in QUOTED_PRODUCTS:
                raise APIError(409, 'checkout_unavailable')
            minimum = required_photos(row, offer.credits if offer else 1, ded_working=self._ded_order(row))
            cursor = await db.execute('SELECT slot FROM web_fulfillment_inputs WHERE order_id=? ORDER BY slot', (identifier,))
            if [r[0] for r in await cursor.fetchall()][:minimum] != list(range(1, minimum + 1)):
                raise APIError(409, 'photo_required')
            if row['product'] in QUOTED_PRODUCTS and not details['note']:
                raise APIError(422, 'invalid_service_options')
            if row['quote_revision'] is not None:
                raise APIError(409, 'draft_locked')
            await db.execute('UPDATE web_fulfillment_orders SET details=?,submitted=1 WHERE id=?',
                             (saved, identifier))

    @fenced
    async def checkout(self, owner, identifier, command, revision):
        row = await self.read(owner, identifier)
        await self._require(row)
        async with connect(self.store.path, 3, readonly=True) as db:
            current = await self._checkout(db, row)
        if current:
            return
        if not row['submitted'] or row['stage'] != 'draft':
            raise APIError(409, 'checkout_unavailable')
        service = self.commerce.payment.web
        try:
            if row['product'] in QUOTED_PRODUCTS:
                if row['quote_revision'] is None or row['quote_revision'] != revision:
                    raise APIError(409, 'quote_changed')
                await service.create_assisted(owner, product=row['product'], code=row['offer'],
                                              amount=row['quote_amount'], version=revision, command=command, draft=identifier)
            else:
                await service.create_service(owner, product=row['product'], code=row['offer'], command=command, draft=identifier)
        except CheckoutConflict as error:
            raise APIError(409, 'checkout_unavailable') from error

    @fenced
    async def start(self, owner, identifier):
        row = await self.read(owner, identifier)
        await self._require(row)
        payment = (await self.status(owner, identifier))['checkout']
        if payment is None or payment['state'] != 'paid':
            raise APIError(409, 'payment_required')
        async with self.store.write() as db:
            row = await self._owned(db, owner, identifier)
            animation = row['product'] == 'animation'
            if row['stage'] != 'draft' and not (animation and row['stage'] == 'processing'):
                return
            order = 'web-' + payment['id']
            ticket = await one(db, 'SELECT credits FROM web_checkout_terms WHERE order_num=?', (order,))
            manual = self.provider.manual(row['product'])
            stage = 'manual' if manual else 'processing'
            kind = SERVICE_RIGHTS[row['product']]
            positions = range(1, ticket['credits']+1)
            if animation:
                cursor = await db.execute('''SELECT i.slot FROM web_fulfillment_inputs i WHERE i.order_id=? AND i.slot<=?
                    AND NOT EXISTS(SELECT 1 FROM web_fulfillment_slots s WHERE s.order_id=i.order_id AND s.slot=i.slot)
                    ORDER BY i.slot''', (identifier,ticket['credits']))
                positions = [item[0] for item in await cursor.fetchall()]
            lots = await self.ledger._lots(db, owner)
            lots = [lot for lot in lots if lot['package_ref'] == order]
            try:
                for slot in positions:
                    key = attempt_key({'order_id': identifier, 'slot':slot, 'attempt':1})
                    reservation = await self.ledger._reserve_in(db, owner, dict(kind=kind, product=row['product'],
                        quantity=1, order_ref=None if kind == 'animation' else order, generation_ref=key), key+':reserve', lots=lots)
                    lots = [lot for lot in await self.ledger._lots(db, owner) if lot['package_ref'] == order]
                    await db.execute('''INSERT INTO web_fulfillment_slots(order_id,slot,asset,work,reservation,state,updated)
                        VALUES (?,?,?,?,?,?,?)''',
                                     (identifier, slot, uuid4().hex, str(uuid4()), reservation.id,
                                      'manual' if manual else 'queued', self.store.now()))
            except InsufficientRights:
                raise APIError(409, 'payment_required') from None
            if positions:
                if self._ded_order(row):
                    await self.ded.open(db, row)
                await db.execute('UPDATE web_fulfillment_orders SET stage=? WHERE id=?', (stage, identifier))

    async def operator_queue(self):
        async with connect(self.store.path, 3, readonly=True) as db:
            cursor = await db.execute("""SELECT f.id,f.product,f.stage,f.created,f.quote_amount,
                (SELECT COUNT(*) FROM web_fulfillment_slots s WHERE s.order_id=f.id AND s.state='held') AS held
                FROM web_fulfillment_orders f WHERE (f.stage='draft' AND f.submitted=1 AND f.expires>?
                    AND f.product IN ('multstudio','custom_order')) OR stage='manual' OR EXISTS (
                        SELECT 1 FROM web_fulfillment_slots s WHERE s.order_id=f.id AND s.state IN ('held','failed'))
                ORDER BY f.created,f.id LIMIT 50""", (self.store.now(),))
            return [dict(row) for row in await cursor.fetchall()]

    async def operator_order(self, operator, identifier):
        async with connect(self.store.path, 3, readonly=True) as db:
            row = await one(db, '''SELECT * FROM web_fulfillment_orders f WHERE id=? AND submitted=1
                AND (product IN ('multstudio','custom_order') OR stage='manual'
                    OR EXISTS(SELECT 1 FROM web_fulfillment_slots s WHERE s.order_id=f.id AND s.state IN ('held','failed'))
                    OR EXISTS(SELECT 1 FROM web_fulfillment_audit a WHERE a.order_id=f.id AND a.action='publish'))''',
                            (identifier,))
        if not row or not row['submitted']:
            raise APIError(404, 'not_found')
        await self._require(row)
        if row['details']:
            async with self.store.write() as db:
                await self._audit(db, operator, identifier, 'read_brief')
        return {**await self.status(row['owner'], identifier), 'details': json.loads(row['details']) if row['details'] else None}

    @fenced
    async def operator_input(self, operator, identifier, slot):
        async with connect(self.store.path, 3, readonly=True) as db:
            row = await one(db, '''SELECT * FROM web_fulfillment_orders WHERE id=? AND submitted=1
                AND (stage='manual' OR (product IN ('multstudio','custom_order') AND stage='draft' AND expires>?)
                  OR EXISTS (SELECT 1 FROM web_fulfillment_slots s WHERE s.order_id=web_fulfillment_orders.id AND s.state='held'))''',
                            (identifier,self.store.now()))
            item = await one(db, 'SELECT * FROM web_fulfillment_inputs WHERE order_id=? AND slot=?', (identifier,slot))
        if row is None or item is None:
            raise APIError(404, 'not_found')
        await self._require(row)
        asset = await self._input(row, item)
        async with self.store.write() as db:
            await self._audit(db, operator, identifier, 'download_input', slot)
        return asset, row

    @fenced
    async def quote(self, operator, identifier, amount):
        async with connect(self.store.path, 3, readonly=True) as db:
            reviewed = await one(db, 'SELECT * FROM web_fulfillment_orders WHERE id=?', (identifier,))
        if not reviewed or reviewed['product'] not in QUOTED_PRODUCTS or not reviewed['submitted']:
            raise APIError(404, 'not_found')
        await self._require(reviewed)
        async with self.store.write() as db:
            await self._editable(db, reviewed['owner'], identifier)
            version = self.commerce.payment.web.offer_prefix + '-quote-' + uuid4().hex[:16]
            await db.execute('UPDATE web_fulfillment_orders SET quote_amount=?,quote_revision=? WHERE id=?',
                             (amount, version, identifier))
            await self._audit(db, operator, identifier, 'quote')

    async def _audit(self, db, operator, identifier, action, slot=None):
        await db.execute('INSERT INTO web_fulfillment_audit(operator,order_id,action,observed,slot) VALUES (?,?,?,?,?)',
                         (operator, identifier, action, self.store.now(), slot))

    async def _inputs(self, row, slot):
        async with connect(self.store.path, 3, readonly=True) as db:
            cursor = await db.execute('''SELECT * FROM web_fulfillment_inputs
                WHERE order_id=? AND (?!=\'animation\' OR slot=?) ORDER BY slot''', (row['id'],row['product'],slot))
            resources = [dict(item) for item in await cursor.fetchall()]
        return [await self._input(row, item) for item in resources]

    async def _input(self, row, item):
        if not await self.media.lifecycle.processing_allowed(Actor.from_web(row['owner']), str(UUID(item['asset']))):
            raise APIError(409, 'material_unavailable')
        return await thread_call(self.editor.media._asset, row['owner'], row['id'],
            dict(asset_id=item['asset'], kind='image', result_hash=item['checksum'], result_size=item['size'],
                 operation_id=f"web-fulfillment-input:{item['slot']}"))

    async def _earlier_frame(self, row, slot):
        async with connect(self.store.path, 3, readonly=True) as db:
            earlier = await one(db, '''SELECT s.asset,s.checksum,s.size FROM web_fulfillment_slots s
                JOIN entitlement_reservations r ON r.id=s.reservation AND r.account_id=?
                WHERE s.order_id=? AND s.slot=? AND s.state='ready' AND r.state='committed' ''',
                                (row['owner'], row['id'], slot))
        if earlier is None:
            raise APIError(409, 'material_unavailable')
        return await thread_call(self.media._asset, row['owner'], row['id'], dict(
            asset_id=earlier['asset'], kind='image', result_hash=earlier['checksum'],
            result_size=earlier['size'], operation_id=slot_key(row['id'], slot)))

    async def _transition(self, db, job, target, suffix, outcome=None):
        key = attempt_key(job)
        await self.ledger._transition_in(db, job['owner'], job['reservation'], target, key + ':' + suffix, outcome)

    async def _claim(self):
        async with self.store.write() as db:
            job = await one(db, '''SELECT s.*,o.owner,o.product FROM web_fulfillment_slots s
                JOIN web_fulfillment_orders o ON o.id=s.order_id
                WHERE s.state='queued' OR (s.state='polling' AND s.updated<=?)
                ORDER BY s.updated,s.order_id,s.slot LIMIT 1''', (self.store.now()-3,))
            if job:
                state = 'submitting' if job['state'] == 'queued' else 'polling'
                if state == 'submitting':
                    await self._transition(db, job, 'submitting', 'submit')
                await db.execute('UPDATE web_fulfillment_slots SET state=?,updated=? WHERE order_id=? AND slot=?',
                                 (state, self.store.now(), job['order_id'], job['slot']))
            return job

    async def _authorize_submission(self, row, job):
        if not await self.allowed(row):
            return False
        async with connect(self.store.path, 3, readonly=True) as db:
            return await one(db, """SELECT 1 FROM web_fulfillment_slots s
                JOIN entitlement_reservations r ON r.id=s.reservation
                WHERE s.order_id=? AND s.slot=? AND s.attempt=? AND s.reservation=?
                  AND s.state='submitting' AND r.account_id=? AND r.state='submitting'""",
                (row['id'], job['slot'], job['attempt'], job['reservation'], row['owner'])) is not None

    @fenced
    async def tick(self):
        job = await self._claim()
        if job is None:
            return False
        row = await self.read(job['owner'], job['order_id'])
        if not await self.allowed(row):
            await self._hold(job)
            return True
        if job['state'] == 'queued':
            try:
                if self._ded_order(row):
                    provider_job = 'ded-moroz:' + row['id']
                else:
                    provider_job = await self.provider.submit(row, job['slot'], await self._inputs(row, job['slot']),
                        authorize=lambda: self._authorize_submission(row, job), earlier_frame=lambda slot: self._earlier_frame(row, slot))
                if isinstance(provider_job, CompletedMediaJob):
                    await self._publish(row, job, provider_job.data, source='submitting')
                    return True
                if not isinstance(provider_job, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,150}', provider_job):
                    raise ValueError('Invalid task identifier')
            except RejectedMediaJob:
                await self._reject(job, 'submitting')
            except Exception:
                await self._hold(job)
            else:
                async with self.store.write() as db:
                    await db.execute('''UPDATE web_fulfillment_slots SET state='polling',provider_job=?,updated=?
                        WHERE order_id=? AND slot=? AND state='submitting' ''',
                                     (provider_job, self.store.now(), job['order_id'], job['slot']))
            return True
        saved = await self._saved_output(row, job)
        if saved is not None:
            if await self.allowed(row):
                await self._finish(row, job, saved.sha256, saved.size)
            return True
        try:
            result = await self.ded.tick(row, job) if self._ded_order(row) else await self.provider.poll(
                row, job['slot'], job['provider_job'])
        except RejectedMediaJob:
            await self._reject(job, 'polling')
            return True
        if result is not None and await self.allowed(row):
            await self._publish(row, job, result)
        return True

    async def _reject(self, job, source):
        async with self.store.write() as db:
            changed = await db.execute('''UPDATE web_fulfillment_slots SET state='failed',provider_job=NULL
                WHERE order_id=? AND slot=? AND state=? AND attempt=? AND reservation=?''',
                                       (job['order_id'], job['slot'], source, job['attempt'], job['reservation']))
            if changed.rowcount:
                await self._transition(db, job, 'released', 'rejected', VerifiedOutcome('failed', attempt_key(job)))

    async def _saved_output(self, row, job):
        try:
            return await thread_call(self.media._asset, row['owner'], row['id'], {
                'asset_id': job['asset'], 'kind': output_kind(row['product']),
                'operation_id': slot_key(row['id'], job['slot']),
            })
        except (APIError, MediaError, OSError):
            # Only a verified owner/order/slot/digest is evidence of completion.
            # Without it polling the same task remains safe.
            return None

    @fenced
    async def retry(self, owner, identifier, slot):
        row = await self.read(owner, identifier)
        await self._require(row)
        async with self.store.write() as db:
            job = await one(db, 'SELECT * FROM web_fulfillment_slots WHERE order_id=? AND slot=?', (identifier, slot))
            if job is None or job['state'] != 'failed' or job['attempt'] >= 3:
                raise APIError(409, 'reconciliation_required')
            if self._ded_order(row):
                await self.ded.retry_video(db, identifier)
            payment = await self._checkout(db, row)
            order = payment['order_num']
            kind = SERVICE_RIGHTS[row['product']]
            key = attempt_key({**job, 'attempt': job['attempt'] + 1})
            lots = [lot for lot in await self.ledger._lots(db, owner) if lot['package_ref'] == order]
            try:
                reservation = await self.ledger._reserve_in(db, owner, dict(kind=kind, product=row['product'], quantity=1,
                    order_ref=None if kind == 'animation' else order, generation_ref=key), key+':reserve', lots=lots)
            except InsufficientRights:
                raise APIError(409, 'payment_required') from None
            await db.execute('''UPDATE web_fulfillment_slots SET state='queued',reservation=?,updated=?,attempt=attempt+1
                WHERE order_id=? AND slot=?''', (reservation.id,self.store.now(),identifier,slot))

    async def _hold(self, job):
        async with self.store.write() as db:
            changed = await db.execute("""UPDATE web_fulfillment_slots SET state='held'
                WHERE order_id=? AND slot=? AND state IN ('submitting','polling') AND reservation=?""",
                (job['order_id'], job['slot'], job['reservation']))
            if changed.rowcount:
                await self._transition(db, job, 'uncertain', 'hold')

    @fenced
    async def recover(self):
        async with connect(self.store.path, 3, readonly=True) as db:
            cursor = await db.execute('''SELECT s.*,o.owner FROM web_fulfillment_slots s
                JOIN web_fulfillment_orders o ON o.id=s.order_id WHERE s.state='submitting' ''')
            jobs = await cursor.fetchall()
        for job in jobs:
            row = await self.read(job['owner'], job['order_id'])
            saved = await self._saved_output(row, job)
            if saved is not None and await self.allowed(row):
                await self._finish(row, job, saved.sha256, saved.size, source='submitting')
            elif self._ded_order(row) and await self.allowed(row):
                async with self.store.write() as db:
                    await db.execute('''UPDATE web_fulfillment_slots SET state='polling',provider_job=?,updated=?
                        WHERE order_id=? AND slot=? AND state='submitting' AND EXISTS(
                          SELECT 1 FROM web_ded_moroz_takes t WHERE t.order_id=web_fulfillment_slots.order_id)''',
                        ('ded-moroz:' + row['id'], self.store.now(), row['id'], job['slot']))
            else:
                await self._hold(job)

    @fenced
    async def manual_result(self, operator, identifier, slot, data):
        async with connect(self.store.path, 3, readonly=True) as db:
            job = await one(db, '''SELECT s.*,o.owner FROM web_fulfillment_slots s
                JOIN web_fulfillment_orders o ON o.id=s.order_id WHERE s.order_id=? AND s.slot=?
                AND s.state IN ('manual','held','ready')''', (identifier, slot))
        if job is None:
            raise APIError(404, 'not_found')
        row = await self.read(job['owner'], identifier)
        await self._require(row)
        if job['state'] == 'ready':
            if sha256(data).hexdigest() != job['checksum']:
                raise APIError(409, 'draft_locked')
            return
        async with connect(self.store.path, 3, readonly=True) as db:
            await self.studio.allow_publish(db, row, sha256(data).hexdigest())
            if self._ded_order(row) and not await one(db, 'SELECT 1 FROM web_ded_moroz_takes WHERE order_id=? AND approved=1', (identifier,)):
                raise APIError(409, 'ded_approval_unavailable')
        await self._publish(row, job, data, operator=operator)

    async def _publish(self, row, job, data, *, operator=None, source='polling'):
        kind = output_kind(row['product'])
        if not isinstance(data, bytes) or not 0 < len(data) <= (2 if kind == 'image' else 32) * 1024**2:
            raise APIError(422, 'invalid_service_result')
        key = slot_key(row['id'], job['slot'])
        now = self.store.now()
        checksum, size = await thread_call(save_private, self.media, job['asset'], row['owner'], row['id'],
                                           key, data, now, kind=kind, retry=True)
        if not await self.allowed(row):
            raise APIError(409, 'material_unavailable')
        await self._finish(row, job, checksum, size, operator=operator, source=source)

    async def _finish(self, row, job, checksum, size, *, operator=None, source='polling'):
        kind = output_kind(row['product'])
        now = self.store.now()
        async with self.store.write() as db:
            current = await one(db, 'SELECT state,attempt,reservation FROM web_fulfillment_slots WHERE order_id=? AND slot=?',
                                (row['id'], job['slot']))
            states = ('manual','held') if operator else (source,)
            if current['state'] == 'ready':
                return
            if (current['state'] not in states or current['attempt'] != job['attempt']
                    or current['reservation'] != job['reservation']):
                raise APIError(409, 'reconciliation_required')
            await self.studio.allow_publish(db, row, checksum)
            await self._transition(db, job, 'committed', 'commit', VerifiedOutcome('success', checksum))
            await db.execute("""UPDATE web_fulfillment_slots SET state='ready',checksum=?,size=?,ready_at=?,provider_job=NULL
                WHERE order_id=? AND slot=?""", (checksum, size, now, row['id'], job['slot']))
            await db.execute("""INSERT INTO account_data_works VALUES (?,?,?,?,?,?,'ready',?,?,?)""",
                             (job['work'], row['owner'], row['id'], now, category(row['product']),
                              f'Результат {job["slot"]}', kind, timestamp(now), job['asset']))
            finished = await one(db, '''SELECT t.credits,
                (SELECT COUNT(*) FROM web_fulfillment_slots s WHERE s.order_id=c.draft_id AND s.state='ready') AS ready
                FROM web_checkout_drafts c JOIN web_checkout_terms t USING(order_num)
                WHERE c.draft_id=? AND c.owner=?''', (row['id'],row['owner']))
            if finished and finished['ready'] == finished['credits']:
                await db.execute("UPDATE web_fulfillment_orders SET stage='ready',ready_at=?,details='' WHERE id=?", (now, row['id']))
                await db.execute(PUBLISH_NOTICE, notice_values(now, row['id'], row['owner']))
                if row['studio_review']:
                    await self.studio.minimize(db, row['id'])
                if self._ded_order(row):
                    await self.ded.minimize(db, row['id'])
            if operator:
                await self._audit(db, operator, row['id'], 'publish', job['slot'])


class SyntheticFulfillment:
    """Only the isolated cabinet fixture uses these immutable sample results."""

    def __init__(self, fixtures: Path):
        self.fixtures = fixtures

    def manual(self, product):
        return product in QUOTED_PRODUCTS

    def offer_enabled(self, offer):
        return True

    def themes(self, product, *, offer=None):
        return choices(product)

    async def submit(self, row, slot, assets, *, authorize, earlier_frame):
        if not assets:
            raise ValueError('Expected scoped input media')
        for asset in assets:
            with read_checked(asset.path, asset.version):
                pass
        return 'fixture-' + slot_key(row['id'], slot)

    async def poll(self, row, slot, task):
        if task != 'fixture-' + slot_key(row['id'], slot):
            raise ValueError('Unexpected fixture task')
        return await thread_call((self.fixtures / ('winter.webp' if output_kind(row['product']) == 'image' else 'test-motion.mp4')).read_bytes)
