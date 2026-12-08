"""Unix-socket payment roles for the isolated pilot."""

import argparse
import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import time

import aiosqlite

from accounts.errors import AccountStorageError, AccountStoreBusy

from entitlements import EntitlementService, GrantSpec, VerifiedGrantEvent
from entitlements.errors import EntitlementError
from payment_identity import PaymentReference
from payment_identity_store import MAX_TABLES, _legacy_identity

from .ed25519 import SIGNATURE, public_pin, sign
from .guard import PaymentAuthorizationError, one, target_guard
from .registry import RegistryUnavailable, technical

LIMIT = 8192
TIMEOUT = 8


@dataclass(frozen=True)
class Endpoint:
    path: Path
    uid: int


@dataclass(frozen=True)
class Writer:
    database: Path
    endpoint: Endpoint


@dataclass(frozen=True)
class SplitPayment:
    public_key: Path
    public_pin: str
    controller_uid: int
    signer: Endpoint
    max: Writer
    web: Writer

    def writer(self, audience):
        return {'max': self.max, 'web': self.web}[audience]

    def verify_target(self, audience):
        writer = self.writer(audience)
        info = writer.database.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != writer.endpoint.uid
                or info.st_nlink != 1 or info.st_mode & 0o027):
            raise RegistryUnavailable('Unexpected split payment database permissions')

    def check_roles(self):
        if (self.signer.uid != self.controller_uid
                or len({self.controller_uid, self.max.endpoint.uid, self.web.endpoint.uid}) != 3):
            raise ValueError('The authority and both writers require separate OS users')
        paths = {self.public_key, self.max.database, self.web.database,
                 self.signer.path, self.max.endpoint.path, self.web.endpoint.path}
        if len(paths) != 6 or any(not p.is_absolute() or p != p.resolve() for p in paths):
            raise ValueError('Use distinct absolute paths for split payment roles')

    async def sign(self, reference, audience, operation, receipt, order_num, binding):
        response = await request(self.signer, {
            'merchant': reference.merchant_id, 'reference': reference.provider_payment_id,
            'audience': audience, 'operation': operation, 'receipt': receipt, 'order_num': order_num,
            'binding': binding,
        })
        if not isinstance(response, str) or not SIGNATURE.fullmatch(response):
            raise RegistryUnavailable('Invalid signer response')
        return response

    async def apply(self, audience, payload):
        if await request(self.writer(audience).endpoint, payload) != 'committed':
            raise RegistryUnavailable('Writer did not acknowledge a commit')


def load_profile(path):
    def endpoint(value):
        if (set(value) != {'path', 'uid'} or type(value['uid']) is not int or
                not 0 < value['uid'] < 2**32 - 1):
            raise ValueError('Invalid split payment role')
        return Endpoint(Path(value['path']), value['uid'])

    def writer(value):
        if set(value) != {'database', 'socket'}:
            raise ValueError('Invalid split payment writer')
        return Writer(Path(value['database']), endpoint(value['socket']))

    raw = json.loads(path.read_text())
    if set(raw) != {'public_key', 'public_pin', 'controller_uid', 'signer', 'max', 'web'}:
        raise ValueError('Invalid split payment profile')
    profile = SplitPayment(Path(raw['public_key']), raw['public_pin'], raw['controller_uid'],
                           endpoint(raw['signer']), writer(raw['max']), writer(raw['web']))
    profile.check_roles()
    if public_pin(profile.public_key) != profile.public_pin:
        raise ValueError('Wrong split payment public key')
    return profile


def _peer(stream):
    ucred = stream.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack('=iII', ucred)[1]


def _wire(payload, *, limit=LIMIT):
    data = json.dumps(payload, ensure_ascii=True, separators=(',', ':')).encode() + b'\n'
    if len(data) >= limit:
        raise ValueError('Payment request is too large')
    return data


async def request(endpoint, payload, *, timeout=TIMEOUT, reply_limit=LIMIT):
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(endpoint.path, limit=reply_limit)
            try:
                if _peer(writer) != endpoint.uid:
                    raise RegistryUnavailable('Unexpected payment service identity')
                writer.write(_wire(payload))
                await writer.drain()
                reply = json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, ValueError, TimeoutError) as exc:
        raise RegistryUnavailable('Split payment process unavailable') from exc
    if isinstance(reply, dict):
        if reply.keys() == {'ok'}:
            return reply['ok']
        if reply == {'error': 'refused'}:
            raise PaymentAuthorizationError('Split payment operation was refused')
    raise RegistryUnavailable('Split payment operation incomplete')


async def listen(path, allowed_uid, action, *, timeout=TIMEOUT, reply_limit=LIMIT):
    async def handle(reader, writer):
        try:
            if _peer(writer) != allowed_uid:
                return
            async with asyncio.timeout(timeout):
                try:
                    request = json.loads(await reader.readline())
                    if not isinstance(request, dict):
                        raise ValueError('Expected a payment request')
                    reply = {'ok': await action(request)}
                except (ValueError, KeyError, TypeError, EntitlementError):
                    reply = {'error': 'refused'}
                except (AccountStorageError, AccountStoreBusy, RegistryUnavailable, OSError, aiosqlite.Error):
                    reply = {'error': 'unavailable'}
                writer.write(_wire(reply, limit=reply_limit))
                await writer.drain()
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    if path.exists() or path.is_symlink():
        raise FileExistsError('Refusing to replace an existing payment socket')
    server = await asyncio.start_unix_server(handle, path, limit=LIMIT, start_serving=False)
    path.chmod(0o660)
    await server.start_serving()
    return server


def signer_action(registry, private_key, merchant):
    async def authorize(data):
        if (set(data) != {'merchant', 'reference', 'audience', 'operation', 'receipt', 'order_num', 'binding'}
                or data['merchant'] != merchant or not all(technical(value) for value in data.values())):
            raise ValueError('Invalid receipt reference')
        reference = PaymentReference(merchant, data['reference'])
        names = ('audience', 'operation', 'receipt', 'order_num', 'binding')
        claims = await registry.qualify_target(reference, *(data[name] for name in names))
        return await asyncio.to_thread(sign, private_key, claims)
    return authorize


def writer_action(profile, audience, *, live_hostname=None):
    from .settlement import apply_native_payment
    from payment_recovery import fulfill_authorized_recovery
    from web_payment_checkout import FORM_HOST

    path = profile.writer(audience).database
    marker_query = ('SELECT identity FROM live_payment_scope' if live_hostname
                    else 'SELECT identity FROM synthetic_payment_scope')
    source = 'payment.prodamus' if live_hostname else 'synthetic'

    async def apply(data):
        profile.verify_target(audience)
        permit = data.get('permit')
        if not isinstance(permit, str) or not SIGNATURE.fullmatch(permit):
            raise PaymentAuthorizationError('Ed25519 permit required')
        async with aiosqlite.connect(path.as_uri() + '?mode=ro', uri=True) as db:
            guard = await target_guard(db)
            scope = await one(db, marker_query)
            if not scope or guard != (scope[0], audience, str(profile.public_key), profile.public_pin):
                raise RegistryUnavailable('Incorrect writer scope')
            identity = scope[0]
            if audience == 'max' and data.get('type') == 'order':
                if set(data) != {'type', 'product', 'order_num', 'receipt', 'snapshot', 'permit'}:
                    raise ValueError('Invalid native payment')
                tables = {product: table for table, product in MAX_TABLES.items()}
                table = tables[data['product']]
                db.row_factory = aiosqlite.Row
                row = await one(db, f'SELECT * FROM {table} WHERE order_id=?', (data['order_num'],))
                native = _legacy_identity(data['product'], row) if row else None
                if native is None or native.identity.snapshot != data['snapshot']:
                    raise ValueError('Saved order differs from authorization')
        if audience == 'max' and data.get('type') == 'order':
            await apply_native_payment(path, native.identity, native.legacy_max, data['receipt'], identity,
                                       permit, live_hostname or FORM_HOST, live=bool(live_hostname))
        elif audience == 'max' and data.get('type') == 'photo_recovery':
            if set(data) != {'type', 'owner', 'order_num', 'receipt', 'order_number', 'permit'}:
                raise ValueError('Invalid manual recovery')
            if type(data['owner']) is not int or data['owner'] <= 0 or not all(
                technical(data[field]) for field in ('order_num', 'receipt', 'order_number')
            ):
                raise ValueError('Invalid manual recovery identity')
            await fulfill_authorized_recovery(path, user_id=data['owner'], receipt=data['receipt'],
                                              order_number=data['order_number'], photo_order=data['order_num'],
                                              permit=permit)
        elif audience == 'web' and data.get('type') == 'grant':
            if set(data) != {'type', 'event', 'command', 'permit'}:
                raise ValueError('Invalid Web grant')
            event = data['event']
            if event['source'] != source or not event['grants'] or any(
                grant['bucket'] != 'paid' for grant in event['grants']
            ):
                raise PaymentAuthorizationError('Only grants from this payment authority are accepted')
            event['grants'] = tuple(GrantSpec(**{**grant, 'products': tuple(grant['products'])})
                                    for grant in event['grants'])
            event['metadata'] = tuple(tuple(item) for item in event['metadata'])
            await EntitlementService(path).grant(VerifiedGrantEvent(**event), idempotency_key=data['command'],
                                                 payment_permit=permit)
        else:
            raise ValueError('Invalid payment operation for this writer')
        return 'committed'
    return apply


async def controller(args, profile):
    from aiohttp import web
    from datetime import datetime, timezone
    from prodamus import PACKAGES, sign_payload
    from webhook import create_webhook_app
    from uuid import uuid4

    import database
    from .registry import verify_private_file
    from .settlement import SyntheticSettlement

    if not args.secret_file:
        raise ValueError('A protected synthetic webhook key file is required')
    verify_private_file(args.secret_file)
    secret = args.secret_file.read_text().strip()
    if not secret.startswith('fixture-') or len(secret) < 32:
        raise ValueError('Supply a synthetic webhook key beginning with fixture-')
    if args.role == 'init':
        from .witness import IndependentWitness

        # The controller creates empty test targets before an administrator hands them off.
        witness = IndependentWitness.provision(args.witness, {})
        from .registry import new_private_file

        pin_file = args.witness / 'fixture.pin'
        new_private_file(pin_file)
        pin_file.write_text(witness.key_pin)
        scope = await SyntheticSettlement.provision(args.root, secret, witness=witness, split=profile)
        database.DATABASE_PATH = scope.max_path
        amount, title = PACKAGES[3]
        await database.create_payment_order('max-fixture-order', 101, 3, amount, title)
        owner = str(uuid4())
        async with aiosqlite.connect(scope.rights_path) as db:
            await db.execute('INSERT INTO accounts VALUES (?)', (owner,))
            await db.commit()
        checkout = await scope.web.create(owner, package='three', command=str(uuid4()))
        order = checkout.intent.order
        max_order = await database.get_payment_order('max-fixture-order')
        for channel, number, name, kopecks in (
            ('max', max_order['order_id'], max_order['product_name'], max_order['amount_kopecks']),
            ('web', order.order_num, order.product_name, order.amount_kopecks),
        ):
            amount = f'{kopecks // 100}.{kopecks % 100:02d}'
            notice = {'order_num': number, 'order_id': f'fixture-{channel}-receipt', 'payment_status': 'success',
                      'sum': amount, 'products': [{'name': name, 'price': amount, 'quantity': '1'}],
                      'date': datetime.now(timezone.utc).isoformat()}
            event_file = args.root / f'fixture-{channel}.json'
            new_private_file(event_file)
            event_file.write_text(json.dumps({'body': notice, 'sign': sign_payload(notice, secret)}, ensure_ascii=False))
        return
    witness = open_witness(args.witness)
    scope = SyntheticSettlement(args.root, secret, witness=witness, split=profile, web_links=False)
    await scope.recover_pending()
    runner = web.AppRunner(create_webhook_app(None, synthetic_settlement=scope), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', args.port).start()
        await wait_for_stop()
    finally:
        await runner.cleanup()


async def wait_for_stop():
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await stop.wait()


def open_witness(path):
    from .registry import verify_private_file
    from .witness import IndependentWitness

    pin = path / 'fixture.pin'
    verify_private_file(pin)
    return IndependentWitness(path, pin.read_text())


async def main():
    parser = argparse.ArgumentParser(description='Isolated Payment Core pilot roles')
    parser.add_argument('role', choices=('init', 'controller', 'signer', 'max', 'web'))
    parser.add_argument('profile', type=Path)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--witness', type=Path)
    parser.add_argument('--private-key', type=Path)
    parser.add_argument('--secret-file', type=Path)
    parser.add_argument('--port', type=int, default=4287)
    args = parser.parse_args()
    profile = load_profile(args.profile)
    endpoint = profile.writer(args.role).endpoint if args.role in {'max', 'web'} else profile.signer
    if os.geteuid() != endpoint.uid:
        parser.error('Launch this role as its assigned OS user')
    if args.role in {'signer', 'init', 'controller'}:
        if not (args.root and args.witness):
            parser.error('Select dedicated synthetic state and witness directories')
        args.root, args.witness = args.root.resolve(), args.witness.resolve()
    if args.role in {'init', 'controller'}:
        await controller(args, profile)
        return
    if args.role == 'signer':
        from .ed25519 import verify
        from .settlement import MERCHANT
        from .witness import MandatoryRegistry

        if not args.private_key:
            parser.error('Signer needs the private permit key')
        root = args.root
        witness = open_witness(args.witness)
        registry = MandatoryRegistry(root, witness, clock=time.time,
                                     checkout_path=root / 'web-orders-synthetic.sqlite3', split=profile)
        await registry.identity()
        probe = ('pilot-key-check',)
        if not verify(profile.public_key, profile.public_pin, probe, sign(args.private_key, probe)):
            raise ValueError('The signing key does not match the pinned public key')
        action = signer_action(registry, args.private_key, MERCHANT)
    else:
        action = writer_action(profile, args.role)
    server = await listen(endpoint.path, profile.controller_uid, action)
    try:
        async with server:
            await wait_for_stop()
    finally:
        endpoint.path.unlink(missing_ok=True)


if __name__ == '__main__':
    asyncio.run(main())
