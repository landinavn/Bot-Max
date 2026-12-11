"""Authenticated local image-wallet clients and role-specific operations."""

from dataclasses import asdict, dataclass
import os
from pathlib import Path

from accounts import AccountRepository
from accounts.errors import InvalidIdentity, LegacyMaxUserNotFound
from accounts.storage import connect
from entitlements.errors import InsufficientRights, InvalidOperation, NotFound
from entitlements.image_authority import member
from entitlements.models import Reservation, VerifiedOutcome, token
from entitlements.repository import one
from payment_receipts.errors import RegistryUnavailable
from payment_receipts.local_ipc import Endpoint, request
from shared_image_wallet import CONFIRMED_MAX


def socket_endpoint(path, uid):
    path = Path(path)
    if not path.is_absolute() or path != path.resolve() or type(uid) is not int or not 0 < uid < 2**32-1:
        raise ValueError('Invalid rights service endpoint')
    return Endpoint(path, uid)


def max_client():
    path = os.getenv('BOTMAX_IMAGE_AUTHORITY_SOCKET')
    uid = os.getenv('BOTMAX_IMAGE_AUTHORITY_UID')
    if path is None and uid is None:
        return None
    if not path or not uid or not uid.isascii() or not uid.isdecimal():
        raise ValueError('Both MAX image rights socket and UID are required')
    return ImageClient(socket_endpoint(path, int(uid)))


async def sync_identity(authority, web_path, channel, owner):
    # The authenticated practice of linking accounts belongs to the existing link
    # workflow. Neither IPC caller may supply a different owner or link proof.
    if channel == 'web':
        where, subject = 'i.account_id=?', owner
    else:
        where, subject = 'i.provider_subject=?', str(owner)
    async with connect(web_path, 10, readonly=True) as db:
        row = await one(db, CONFIRMED_MAX + ' AND ' + where, (subject,))
    if row:
        await authority.link(row['account_id'], int(row['subject']),
                             'confirmed-operation:' + row['operation_id'])


async def eligible_web_owner(path, owner):
    async with connect(path, 5, readonly=True) as db:
        return bool(await one(db, """SELECT 1 FROM account_identities i
            WHERE i.account_id=? AND i.provider='email' AND i.verified_at IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM account_link_restrictions r WHERE r.account_id=i.account_id)""", (owner,)))


async def check_image_call(authority, path, owner, op, args):
    import re

    if op in ('reserve', 'trial') or op == 'move' and args.get('target') == 'submitting':
        if not await eligible_web_owner(path, owner):
            raise InvalidOperation('Web account is unavailable for new image operations')
    if op == 'reserve':
        generation = args.get('generation')
        pattern = r'web-postcard:([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}):generation'
        match = re.fullmatch(pattern, generation) if isinstance(generation, str) else None
        if not match:
            raise InvalidOperation('Expected a Web image editor reservation')
        async with connect(path, 5, readonly=True) as db:
            draft = await one(db, """SELECT p.product FROM web_postcards p JOIN web_postcard_jobs j
                ON j.draft_id=p.id AND j.owner=p.owner WHERE p.owner=? AND p.id=?
                AND p.editor=1 AND p.cancelled=0 AND j.state='running'""", (owner, match[1]))
        if not draft or draft['product'] != args.get('product'):
            raise InvalidOperation('Expected a running Web image draft')
    if op == 'move':
        reservation = await authority.find('web', owner, identifier=args.get('identifier'))
        if not reservation or not reservation.generation_ref.startswith('web-postcard:'):
            raise InvalidOperation('Expected a Web image editor reservation')


def wallet_action(authority, web_path, channel, *, max_path=None, read_only=False, images_only=False):
    async def handle(params):
        if not isinstance(params, dict) or set(params) != {'owner', 'op', 'args'} or not isinstance(params['args'], dict):
            raise InvalidOperation('Invalid image wallet request')
        op, owner, args = params['op'], params['owner'], params['args']
        if channel == 'web' and op == 'image_profile' and owner is None and not args:
            return images_only and not read_only
        if read_only and op not in ('provisioned', 'registered_max', 'available'):
            raise InvalidOperation('This wallet endpoint only allows balance reads')
        if op == 'provisioned' and owner is None and set(args) == {'cohort'}:
            return await authority.provisioned(args['cohort'])
        if channel == 'web' and op == 'registered_max' and not args and max_path is not None:
            async with connect(max_path, 10, readonly=True) as db:
                try:
                    from accounts.models import max_subject

                    from max_subject_requests import permits

                    if not await permits(owner, path=max_path):
                        return False
                    await AccountRepository.require_registered_max(db, max_subject(owner))
                except LegacyMaxUserNotFound:
                    return False
                return True
        try:
            member(channel, owner)
        except InvalidIdentity as error:
            raise InvalidOperation('Invalid image owner') from error
        if channel == 'web' and images_only:
            await check_image_call(authority, web_path, owner, op, args)
        await sync_identity(authority, web_path, channel, owner)
        if op == 'available' and set(args) == {'product'}:
            return await authority.available(channel, owner, **args)
        if op == 'max_view' and channel == 'max' and not args:
            return await authority.max_view(owner)
        if op == 'trial' and set(args) == {'claim'} and type(args['claim']) is bool:
            return await authority.trial(channel, owner, **args)
        if op == 'reserve' and set(args) == {'product', 'generation', 'key'}:
            try:
                return asdict(await authority.reserve(channel, owner, **args))
            except InsufficientRights:
                return None
        if op == 'find' and set(args) <= {'identifier', 'generation'}:
            result = await authority.find(channel, owner, **args)
            return asdict(result) if result else None
        if channel == 'max' and max_path is not None and set(args) == {'request_id'}:
            if op == 'builder_approval':
                approval = await authority.builder_approval(owner, args['request_id'])
                return approval['evidence'] if approval is not None else None
            if op == 'resume_builder_compensation':
                return await authority.resume_builder_compensation(max_path, owner, args['request_id'])
        if op == 'committed_trial' and channel == 'max' and set(args) == {'identifier'}:
            return await authority.committed_trial(owner, **args)
        if op == 'dispatch' and channel == 'max' and set(args) == {'identifier', 'key'}:
            return await authority.move(channel, owner, target='submitting', dispatch=True, **args)
        if op == 'move' and set(args) <= {'identifier', 'target', 'key', 'verification'}:
            if 'verification' in args:
                args = {**args, 'verification': VerifiedOutcome(**args['verification'])}
            return asdict(await authority.move(channel, owner, **args))
        raise InvalidOperation('Image wallet operation refused')

    return handle


@dataclass(frozen=True)
class ImageClient:
    endpoint: Endpoint
    cohort: str | None = None

    async def call(self, owner, op, **args):
        if self.cohort is not None and op != 'provisioned':
            await self.require_cohort(self.cohort)
        return await request(self.endpoint, {'owner': owner, 'op': op, 'args': args})

    async def require_cohort(self, cohort):
        if await self.call(None, 'provisioned', cohort=cohort) is not True:
            raise RegistryUnavailable('Image rights service belongs to another cutover')

    async def reserve(self, owner, kind, product, quantity, *, generation_ref, idempotency_key, order_ref=None):
        self._scope(kind, order_ref)
        if type(quantity) is not int or quantity != 1:
            raise InvalidOperation('One image reservation required')
        outcome = await self.call(owner, 'reserve', product=product, generation=generation_ref, key=idempotency_key)
        if outcome is None:
            raise InsufficientRights('Недостаточно доступных прав.')
        return Reservation(**outcome)

    async def get_available(self, owner, kind, product, *, order_ref=None):
        self._scope(kind, order_ref)
        return await self.call(owner, 'available', product=product)

    @staticmethod
    def _scope(kind, order_ref):
        if kind != 'image_credit' or order_ref is not None:
            raise InvalidOperation('Image right required')

    async def find(self, owner, generation_ref):
        found = await self.call(owner, 'find', generation=generation_ref)
        return found['id'] if found else None

    async def get_reservation(self, owner, identifier):
        found = await self.call(owner, 'find', identifier=identifier)
        if found is None:
            raise NotFound('Reservation missing')
        return Reservation(**found)

    async def _move(self, owner, identifier, target, key, verification=None):
        args = {} if verification is None else {'verification': asdict(verification)}
        return Reservation(**await self.call(owner, 'move', identifier=identifier, target=target, key=key, **args))

    async def mark_submitting(self, owner, identifier, *, idempotency_key):
        return await self._move(owner, identifier, 'submitting', idempotency_key)

    async def mark_uncertain(self, owner, identifier, *, idempotency_key):
        return await self._move(owner, identifier, 'uncertain', idempotency_key)

    async def commit(self, owner, identifier, *, idempotency_key, verification):
        return await self._move(owner, identifier, 'committed', idempotency_key, verification)

    async def release(self, owner, identifier, *, idempotency_key, verification):
        return await self._move(owner, identifier, 'released', idempotency_key, verification)


async def max_reserve(client, owner, product, operation):
    token(operation)
    return await client.reserve(owner, 'image_credit', product, 1, generation_ref=operation,
                                idempotency_key='max:' + operation + ':reserve')


async def max_submit(client, owner, operation):
    identifier = await client.find(owner, operation)
    if identifier is None:
        raise RegistryUnavailable('The MAX image reservation is missing')
    # A lost reply is insufficient evidence to submit again.
    return await client.call(owner, 'dispatch', identifier=identifier,
                             key='max:' + operation + ':submit')


async def max_commit(client, owner, operation, evidence):
    identifier = await client.find(owner, operation)
    if identifier is None:
        raise RegistryUnavailable('The MAX image reservation is missing')
    return await client.commit(owner, identifier, idempotency_key='max:' + operation + ':commit',
                               verification=VerifiedOutcome('success', evidence))


async def max_failure(client, owner, operation, *, definitive=False, before_dispatch=False):
    identifier = await client.find(owner, operation)
    if identifier is None:
        return
    reservation = await client.get_reservation(owner, identifier)
    if reservation.state in ('committed', 'released'):
        return
    key = 'max:' + operation + ':failure'
    if definitive or before_dispatch:
        return await client.release(owner, identifier, idempotency_key=key,
                                    verification=VerifiedOutcome('not_submitted' if before_dispatch else 'failed', operation))
    if reservation.state == 'submitting':
        return await client.mark_uncertain(owner, identifier, idempotency_key=key)
