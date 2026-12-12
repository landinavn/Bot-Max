"""Bounded local messages with Unix peer identity checks."""

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import signal
import socket
import struct

import aiosqlite

from accounts.errors import AccountStorageError, AccountStoreBusy
from entitlements.errors import EntitlementError
from .errors import RegistryUnavailable
from .guard import PaymentAuthorizationError

LIMIT = 8192
TIMEOUT = 8


@dataclass(frozen=True)
class Endpoint:
    path: Path
    uid: int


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


async def wait_for_stop():
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await stop.wait()
