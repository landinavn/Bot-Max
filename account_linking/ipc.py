"""Private bridge for the MAX side of the existing two-sided linking workflow."""

import argparse
import asyncio
from dataclasses import asdict, dataclass
import os
from pathlib import Path

from accounts.models import max_subject
from entitlements.image_ipc import ImageClient, socket_endpoint
from payment_receipts.guard import PaymentAuthorizationError
from payment_receipts.errors import RegistryUnavailable
from payment_receipts.local_ipc import Endpoint, listen, request, wait_for_stop

from .errors import InvalidLink, LinkingError, LinkingUnavailable
from .models import MaxClaim, Operation
from .service import LinkingService
from .settings import LinkingSettings


@dataclass(frozen=True)
class MaxLinkClient:
    endpoint: Endpoint

    async def _call(self, actor, action, value=None):
        try:
            return await request(self.endpoint, {'actor': actor, 'action': action, 'value': value})
        except PaymentAuthorizationError:
            raise InvalidLink() from None
        except RegistryUnavailable:
            raise LinkingUnavailable() from None

    async def registered_max(self, actor):
        return await self._call(actor, 'registered')

    async def claim_from_max(self, actor, code):
        return MaxClaim(**await self._call(actor, 'claim', code))

    async def confirm_from_max(self, actor, operation_id):
        return Operation(**await self._call(actor, 'confirm', operation_id))

    async def cancel_from_max(self, actor, operation_id):
        return Operation(**await self._call(actor, 'cancel', operation_id))


def link_action(service):
    async def handle(params):
        if set(params) != {'actor', 'action', 'value'}:
            raise ValueError('Invalid MAX link request')
        actor, action, value = params['actor'], params['action'], params['value']
        max_subject(actor)
        if action == 'registered' and value is None:
            return await service.registered_max(actor)
        operations = {'claim': service.claim_from_max, 'confirm': service.confirm_from_max,
                      'cancel': service.cancel_from_max}
        if action not in operations or not isinstance(value, str) or not 1 <= len(value) <= 64:
            raise ValueError('Invalid MAX link operation')
        try:
            return asdict(await operations[action](actor, value))
        except LinkingUnavailable:
            raise RegistryUnavailable('Linking unavailable') from None
        except LinkingError:
            raise ValueError('MAX link rejected') from None

    return handle


def registration_lookup(endpoint, *, cohort=None):
    remote = ImageClient(endpoint, cohort)

    async def verify(actor):
        try:
            return await remote.call(actor, 'registered_max') is True
        except (PaymentAuthorizationError, RegistryUnavailable):
            raise LinkingUnavailable() from None

    return verify


def configured_image_wallet(*, cohort=None):
    path = os.getenv('WEB_IMAGE_AUTHORITY_SOCKET')
    uid = os.getenv('WEB_IMAGE_AUTHORITY_UID')
    if path is None and uid is None:
        return None
    if not path or not uid or not uid.isascii() or not uid.isdecimal():
        raise ValueError('Explicit image authority endpoint required for split account linking')
    return ImageClient(socket_endpoint(path, int(uid)), cohort)

def configured_lookup(*, cohort=None):
    wallet = configured_image_wallet(cohort=cohort)
    return registration_lookup(wallet.endpoint, cohort=wallet.cohort) if wallet is not None else None


async def serve(database, path, max_uid):
    if not database.is_absolute() or database.resolve() != database:
        raise ValueError('Explicit Web accounts SQLite path required')
    from entitlements.models import token

    verifier = configured_lookup(cohort=token(os.environ.get('WEB_IMAGE_AUTHORITY_COHORT')))
    if verifier is None:
        raise ValueError('MAX registration authority is required for split linking')
    service = LinkingService(database, LinkingSettings(secret=os.environ['ACCOUNT_LINKING_SECRET'].encode()),
                             verify_max=verifier)
    endpoint = socket_endpoint(path, max_uid)
    server = await listen(endpoint.path, endpoint.uid, link_action(service))
    try:
        async with server:
            await wait_for_stop()
    finally:
        endpoint.path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('socket', type=Path)
    parser.add_argument('max_uid', type=int)
    args = parser.parse_args()
    try:
        asyncio.run(serve(args.database, args.socket, args.max_uid))
    except (OSError, KeyError, ValueError):
        parser.exit(1, 'Split account linking service did not start.\n')


if __name__ == '__main__':
    main()
