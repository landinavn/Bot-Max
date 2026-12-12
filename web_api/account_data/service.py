"""Authorized projections over an explicitly provided synthetic snapshot."""
from contextlib import asynccontextmanager
import time
from uuid import UUID

from accounts.models import account_id
from media_retention_policy import RESULT_WINDOW
from entitlements.errors import LegacySchemaError, UnverifiedLink
from entitlements.legacy_reader import LegacyReader
from entitlements.service import EntitlementService
from web_api.security import APIError
from .media import SyntheticMedia
from .models import EntitlementView, MaxReference, OrderView, Overview, RightView, WorkView
from .repository import Snapshot, one, order_status, rows

PRODUCTS = {
    'postcard': 'postcards', 'vision_board': 'vision-board', 'photosession': 'photosessions',
    'animation': 'animation', 'song_short': 'songs', 'song_full': 'songs',
    'musical_direct': 'musical-postcards', 'musical_upsell': 'musical-postcards',
    'mother': 'cartoons', 'mother_bday': 'cartoons', 'cartoon_short': 'cartoons', 'cartoon_long': 'cartoons',
    'ded_single': 'ded-moroz', 'ded_family': 'ded-moroz',
    'multstudio': 'multstudio', 'custom_order': 'custom-order',
}


class AccountData:
    def __init__(self, path, secret, media, *, working):
        self.snapshot = Snapshot(path, secret, working=working)
        self.media = media
        self.private_postcards = None
        self.payment = None
        self.service_orders = None
        self.image_wallet = None
        self.owner_image_receipt = None
        self.fulfillment = None
        self.media_clock = time.time
        self.image_window_seconds = RESULT_WINDOW
        self.ledger = EntitlementService(path)
        self.legacy = LegacyReader(path)

    async def orders(self, owner, limit, cursor):
        async with self.snapshot.read(account_id(owner)) as (db, native):
            items, next_cursor = await self.snapshot.page(db, owner, 'orders', limit, cursor)
            return [await self._order(db, item, native) for item in items], next_cursor

    async def order(self, owner, ref):
        async with self.snapshot.read(account_id(owner)) as (db, native):
            item = await self.snapshot.item(db, owner, 'orders', ref)
            return await self._order(db, item, native, strict=True)

    async def _order(self, db, item, native, *, strict=False):
        if item['source'] == 'web_payment_orders':
            if self.payment is None:
                state, verified = 'needs_review', False
            else:
                checkout = await self.payment.read(item['account_id'], item['public_id'])
                state = await self.payment.display(checkout)
                state = {'pending': 'awaiting_payment', 'paid': 'paid', 'expired': 'cancelled'}.get(state, 'needs_review')
                verified = True
        else:
            state, verified = await order_status(db, item, native)
        if strict and not verified:
            raise APIError(409, 'ownership_unverified')
        is_service = bool(verified and item['source'] == 'web_service_drafts' and self.service_orders is not None)
        is_fulfillment = bool(verified and item['source'] == 'web_fulfillment_orders' and self.fulfillment is not None)
        resume_image = False
        if item['source'] == 'web_postcards' and verified and self.payment is not None:
            draft = await one(db, '''SELECT d.state,d.cancelled,d.expires,c.order_num FROM web_postcards d
                LEFT JOIN web_checkout_drafts c ON c.owner=d.owner AND c.draft_id=d.id
                WHERE d.id=? AND d.owner=? AND d.editor=1''', (item['public_id'],item['account_id']))
            if draft and not draft['cancelled']:
                resume_image = draft['state'] != 'draft' or draft['expires'] > int(self.media_clock())
                if draft['state'] == 'draft' and draft['order_num'] and state in ('queued', 'cancelled'):
                    checkout = await self.payment.read(item['account_id'], draft['order_num'][4:])
                    payment = await self.payment.display(checkout)
                    if payment == 'paid':
                        state, resume_image = 'paid', True
                    elif resume_image:
                        state = 'awaiting_payment' if payment == 'pending' else 'needs_review'
        if is_fulfillment and state == 'awaiting_payment':
            details = await self.fulfillment.status(item['account_id'], item['public_id'])
            if details['stage'] == 'expired':
                state = 'cancelled'
            elif details['checkout']:
                state = {'paid':'paid','expired':'needs_review','link_unknown':'needs_review',
                         'reconciliation_required':'needs_review'}.get(details['checkout']['state'], state)
        if is_service and state == 'awaiting_payment':
            from media_lifecycle_web import EXPIRED_UNPAID_SERVICE, UNPAID_SERVICE_WINDOW

            binding = await one(db, 'SELECT order_num FROM web_checkout_drafts WHERE owner=? AND draft_id=?',
                                (item['account_id'], item['public_id']))
            if binding is None and await one(db, EXPIRED_UNPAID_SERVICE + ' AND d.owner=? AND d.id=?',
                                            (self.service_orders.store.now() - UNPAID_SERVICE_WINDOW,
                                             item['account_id'], item['public_id'])):
                state = 'cancelled'
            if binding is not None:
                try:
                    checkout = await self.payment.read(item['account_id'], binding['order_num'][4:])
                    state = {'paid': 'paid', 'reconciliation_required': 'needs_review', 'link_unknown': 'needs_review',
                             'expired': 'needs_review'}.get(await self.payment.display(checkout), state)
                except APIError as error:
                    if error.code != 'not_found':
                        raise
                    state = 'needs_review'
        return OrderView(id=UUID(item['public_id']), product=PRODUCTS.get(item['product'], item['product']), title=item['title'],
                         state=state, created_at=item['created_at'], resume_service=is_service,
                         resume_fulfillment=is_fulfillment, resume_image=resume_image)

    async def works(self, owner, limit, cursor, product=None):
        async with self.snapshot.read(account_id(owner)) as (db, native):
            items, next_cursor = await self.snapshot.page(db, owner, 'works', limit, cursor, product=product)
            verified = await self._verified_works(db, owner, native, items)
        return [await self._work(owner, item, owned) for item, owned in verified], next_cursor

    async def _verified_works(self, db, owner, native, items):
        verified = []
        for item in items:
            order = await self.snapshot.item(db, owner, 'orders', item['order_id'])
            state, owned = await order_status(db, order, native)
            if order['product'] != item['product'] or order['source'] == 'web_payment_orders':
                owned = False
            if owned and order['source'] == 'web_postcards':
                binding = await one(db, '''SELECT * FROM web_postcards
                    WHERE owner=? AND id=? AND state='ready' ''', (owner, order['source_ref']))
                owned = bool(binding and (binding['work_id'], binding['asset_id']) ==
                             (item['public_id'], item['asset_id']))
                if owned and binding.get('private_provider'):
                    owner_receipt = (await self.owner_image_receipt(db, binding)
                                     if self.owner_image_receipt is not None else None)
                    if owner_receipt is not None:
                        owned = owner_receipt
                    else:
                        generation = f"web-postcard:{order['public_id']}:generation"
                        if self.image_wallet is not None:
                            observed = await self.image_wallet.call(owner, 'find', generation=generation)
                            payment = {'state': observed['state']} if observed and observed['id'] == binding['reservation_id'] else None
                        else:
                            payment = await one(db, """SELECT state FROM entitlement_reservations
                                WHERE id=? AND account_id=? AND generation_ref=?""",
                                (binding['reservation_id'], owner, generation))
                        if payment is None and self.image_wallet is None:
                            from shared_image_wallet import configured

                            if configured(self.snapshot.path):
                                payment = await one(db, '''SELECT state FROM shared_max_image_reservations
                                    WHERE id=? AND owner=? AND generation_ref=?''',
                                                    (binding['reservation_id'], owner, f"web-postcard:{order['public_id']}:generation"))
                        owned = payment == {'state': 'committed'}
                if owned:
                    item = {**item, 'operation_id': f"web-postcard:{order['public_id']}:image",
                            'result_hash': binding['result_hash'], 'result_size': binding['result_size'],
                            'private_provider': binding.get('private_provider', 0),
                            'input_ref': binding['material_id']}
                    if binding.get('editor') and binding['ready_at'] is not None:
                        item['download_deadline'] = binding['ready_at'] + self.image_window_seconds
            if owned and order['source'] == 'web_service_drafts':
                binding = await one(db, """SELECT d.*,r.state AS credit_state FROM web_service_drafts d
                    JOIN entitlement_reservations r ON r.id=d.reservation AND r.account_id=d.owner
                    WHERE d.owner=? AND d.id=? AND d.stage='ready'""", (owner, order['source_ref']))
                owned = bool(binding and binding['credit_state'] == 'committed'
                             and (binding['work'], binding['asset']) == (item['public_id'], item['asset_id']))
                if owned:
                    item = {**item, 'operation_id': f"web-service:{binding['id']}",
                            'result_hash': binding['result_hash'], 'result_size': binding['result_size'],
                            'download_deadline': binding['ready_at'] + self.service_orders.audio_window,
                            'service_work': True}
            if owned and order['source'] == 'web_fulfillment_orders':
                binding = await one(db, '''SELECT s.slot,s.checksum,s.size,s.ready_at AS slot_ready,f.ready_at,f.product FROM web_fulfillment_slots s
                    JOIN web_fulfillment_orders f ON f.id=s.order_id
                    JOIN entitlement_reservations r ON r.id=s.reservation AND r.account_id=f.owner
                    WHERE f.owner=? AND f.id=? AND s.work=? AND s.asset=? AND s.state='ready'
                      AND (f.stage='ready' OR f.product IN ('animation','photosession')) AND r.state='committed' ''',
                                    (owner, order['source_ref'], item['public_id'], item['asset_id']))
                owned = binding is not None
                if owned:
                    from web_api.commerce.fulfillment import slot_key
                    from media_retention_policy import LEGACY_WEB_AUDIO_WINDOW

                    window = RESULT_WINDOW if item['kind'] == 'image' else LEGACY_WEB_AUDIO_WINDOW
                    item = {**item, 'operation_id': slot_key(order['source_ref'], binding['slot']),
                            'result_hash': binding['checksum'], 'result_size': binding['size'],
                            'download_deadline': (binding['slot_ready'] if binding['product'] == 'animation' else
                                                  binding['ready_at'] or binding['slot_ready']) + window,
                            'fulfillment_work': True}
                    if binding['product'] in ('animation', 'photosession'):
                        state = 'ready'
            if owned and order['source'] in ('web_postcards', 'web_service_drafts', 'web_fulfillment_orders') and self.service_orders is not None:
                notice = await one(db, 'SELECT available_until FROM web_media_delivery WHERE owner=? AND order_id=?',
                                   (owner, order['source_ref']))
                if notice is not None:
                    deadline = notice['available_until'] or 0
                    if item.get('fulfillment_work') and (binding['product'] == 'animation' or
                            (binding['product'] == 'photosession' and not notice['available_until'])):
                        deadline = binding['slot_ready'] + RESULT_WINDOW
                    item = {**item, 'download_deadline': deadline}
            complete = state in ('ready', 'delivered') or (order['source'] == 'payment_orders' and state == 'paid')
            verified.append((item, (owned, complete)))
        return verified

    async def _owned_work(self, owner, ref):
        async with self.snapshot.read(account_id(owner)) as (db, native):
            item = await self.snapshot.item(db, owner, 'works', ref)
            item, proof = (await self._verified_works(db, owner, native, [item]))[0]
        if not proof[0]:
            raise APIError(409, 'ownership_unverified')
        return item, proof

    async def work(self, owner, ref):
        item, proof = await self._owned_work(owner, ref)
        return await self._work(owner, item, proof)

    async def _work(self, owner, item, proof):
        owned, complete = proof
        state = item['state'] if owned else 'unavailable'
        available = state == 'ready' and complete
        if available:
            try:
                await self.media_metadata(owner, item)
            except APIError as error:
                if error.code != 'material_unavailable':
                    raise
                available = False
        if state == 'ready' and not available:
            state = 'unavailable'
        return WorkView(id=UUID(item['public_id']), order_id=UUID(item['order_id']), type=item['product'],
                        title=item['title'], kind=item['kind'], state=state,
                        created_at=item['created_at'], content_available=available, available_until=item.get('download_deadline'))

    async def media_metadata(self, owner, item):
        if self.media is None:
            raise APIError(409, 'material_unavailable')
        if 'download_deadline' in item and self.media_clock() >= item['download_deadline']:
            raise APIError(409, 'material_unavailable')
        if item.get('service_work') and not await self.service_orders.allowed(owner):
            raise APIError(409, 'material_unavailable')
        if item.get('fulfillment_work') and not await self.fulfillment.allowed(await self.fulfillment.read(owner, item['order_id'])):
            raise APIError(409, 'material_unavailable')
        if item.get('private_provider'):
            if self.private_postcards is None:
                raise APIError(409, 'material_unavailable')
            from privacy.models import Actor
            from privacy.errors import PrivacyError
            try:
                if not await self.media.lifecycle.processing_allowed(Actor.from_web(owner), item['input_ref']):
                    raise APIError(409, 'material_unavailable')
            except PrivacyError:
                raise APIError(409, 'material_unavailable') from None
            return await self.private_postcards.metadata(owner, item)
        return await self.media.asset(owner, item)

    async def content(self, owner, ref):
        item, proof = await self._owned_work(owner, ref)
        if not proof[1]:
            raise APIError(409, 'material_unavailable')
        return await self.media_metadata(owner, item)

    @asynccontextmanager
    async def open_content(self, owner, ref, *, retained_dependency=False):
        item, proof = await self._owned_work(owner, ref)
        if not proof[1]:
            raise APIError(409, 'material_unavailable')
        if retained_dependency:
            item.pop('download_deadline', None)
        identity = await self.media_metadata(owner, item)
        if item.get('private_provider'):
            async with self.private_postcards.open_asset(owner, item) as (asset, stored):
                if stored != identity:
                    raise APIError(409, 'material_unavailable')
                yield asset, stored
        else:
            yield identity, identity

    async def entitlements(self, owner):
        async with self.snapshot.read(account_id(owner)) as (db, _):
            return await self._entitlements(db, owner)

    async def _entitlements(self, db, owner):
        packages = self.ledger._views(await self.ledger._lots(db, owner), self.ledger.now())
        uncertain = {row['grant_id'] for row in await rows(db, """
            SELECT DISTINCT a.grant_id FROM entitlement_allocations a
            JOIN entitlement_reservations r ON r.id=a.reservation_id
            WHERE r.account_id=? AND r.state='uncertain'
        """, (owner,))}
        rights = [
            RightView(unit=item.kind, source=item.source, products=sorted({PRODUCTS[p] for p in item.products}),
                      available=None if item.package_id in uncertain else item.available,
                      reserved=item.reserved, state='needs_review' if item.package_id in uncertain else item.status)
            for item in packages
        ]
        if self.image_wallet is not None:
            available = await self.image_wallet.get_available(owner, 'image_credit', 'postcard')
            return EntitlementView(rights=[right for right in rights if right.unit != 'image_credit'],
                                   max_reference=None, shared_images=available)
        # The mirror still verifies the actual MAX identity and original native schema.
        # Bind the explicit policy to the committed linking operation, not merely an identity row.
        allowed = None if self.snapshot.working else await one(db, """
            SELECT p.max_user_id FROM account_data_max_policy p
            JOIN account_identities i ON i.account_id=p.account_id AND i.provider='max'
              AND i.provider_subject=CAST(p.max_user_id AS TEXT) AND i.verified_at IS NOT NULL
            JOIN account_link_operations o ON o.account_id=i.account_id AND o.max_user_id=p.max_user_id
              AND o.state='completed' AND o.max_confirmed_at IS NOT NULL AND o.completed_at IS NOT NULL
            WHERE p.account_id=? AND p.enabled=1
        """, (owner,))
        max_reference = None
        if allowed is not None:
            try:
                if self.payment is None:
                    snapshot = await self.legacy._read(db, owner)
                    trial, legacy_rights = snapshot.trial_granted, snapshot.rights
                elif self.payment.scope is not None:
                    trial, legacy_rights = await LegacyReader(self.payment.scope.max_path).current_wallet(
                        allowed['max_user_id'])
                else:
                    raise UnverifiedLink('The split MAX rights authority is unavailable')
            except (LegacySchemaError, UnverifiedLink):
                pass
            else:
                max_reference = MaxReference(trial_granted=trial, rights=[
                    RightView(unit=right.kind, source=right.bucket, available=right.available,
                              reserved=right.reserved, state='reference_only',
                              products=['postcards', 'vision-board'] if right.kind == 'image_credit' else ['animation'])
                    for right in legacy_rights if right.table == 'users'
                ])
        shared_images = None
        if allowed is not None:
            from shared_image_wallet import configured, legacy_open, max_buckets, web_available

            if configured(self.snapshot.path):
                max_user = allowed['max_user_id']
                legacy_available = sum((await max_buckets(db, max_user)).values())
                web_images = await web_available(self.ledger, db, owner, 'postcard')
                shared_images = max(0, legacy_available + web_images - await legacy_open(db, max_user))
        return EntitlementView(rights=rights, max_reference=max_reference, shared_images=shared_images)

    async def overview(self, owner):
        async with self.snapshot.read(account_id(owner)) as (db, native):
            orders, _ = await self.snapshot.page(db, owner, 'orders', 3, None)
            works, _ = await self.snapshot.page(db, owner, 'works', 3, None)
            order_views = [await self._order(db, item, native) for item in orders]
            owned = await self._verified_works(db, owner, native, works)
            rights = await self._entitlements(db, owner)
        return Overview(orders=order_views, works=[await self._work(owner, item, proof) for item, proof in owned],
                        entitlements=rights)


class SyntheticAccountData(AccountData):
    def __init__(self, path, secret, media):
        if path.name != 'accounts.sqlite3' or type(media) is not SyntheticMedia:
            raise ValueError('Explicit TEST account data sources are required.')
        super().__init__(path, secret, media, working=False)


class WorkingAccountData(AccountData):
    def __init__(self, path, secret, media, *, read_only=False):
        from .media import WorkingMedia

        if (read_only and media is not None) or (not read_only and type(media) is not WorkingMedia):
            raise ValueError('Working media authority required')
        super().__init__(path, secret, media, working=True)
