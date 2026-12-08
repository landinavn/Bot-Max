"""Freeze unused Web rights while an operator verifies a Prodamus refund."""

import argparse
import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from accounts.errors import AccountStorageError
from accounts.models import account_id
from accounts.storage import connect, transaction
from entitlements.errors import Conflict, InvalidOperation
from entitlements.models import integer, token
from entitlements.repository import EntitlementRepository, one, rows

from .guard import digest, target_guard

TABLE = """CREATE TABLE IF NOT EXISTS web_verified_refunds (
    id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL REFERENCES accounts(id),
    grant_id TEXT NOT NULL REFERENCES entitlement_grants(id), order_num TEXT NOT NULL,
    units INTEGER NOT NULL CHECK(units>0), amount INTEGER NOT NULL CHECK(amount>0),
    state TEXT NOT NULL CHECK(state IN ('held','confirmed','cancelled')),
    created INTEGER NOT NULL, resolved INTEGER,
    evidence TEXT UNIQUE,
    CHECK((state='held' AND resolved IS NULL AND evidence IS NULL) OR
          (state<>'held' AND resolved IS NOT NULL AND evidence IS NOT NULL))
) STRICT"""
INDEX = """CREATE UNIQUE INDEX IF NOT EXISTS web_verified_refunds_open
    ON web_verified_refunds(order_num) WHERE state='held'"""


@dataclass(frozen=True)
class WebRefunds:
    ledger: EntitlementRepository

    @classmethod
    def at(cls, path):
        return cls(EntitlementRepository(path))

    async def hold(self, owner, order_num, units, refund_id):
        owner, refund_id = account_id(owner), account_id(refund_id)
        if not isinstance(order_num, str) or not order_num.startswith('web-'):
            raise InvalidOperation('Нужен номер заказа Web.')
        account_id(order_num[4:])
        integer(units)
        async with connect(self.ledger.path, 5) as db, transaction(db):
            from entitlements.image_cutover import source_marker

            await db.execute(TABLE)
            await db.execute(INDEX)
            guard = await target_guard(db)
            if not guard or guard[1] != 'web' or not guard[3].startswith('ed25519:'):
                raise InvalidOperation('Нужен платёжный реестр Web с проверяемыми квитанциями.')
            existing = await one(db, 'SELECT * FROM web_verified_refunds WHERE id=?', (refund_id,))
            if await source_marker(db) is not None and await one(db, """SELECT 1 FROM entitlement_grants
                    WHERE account_id=? AND package_ref=? AND kind='image_credit'""", (owner, order_num)):
                raise InvalidOperation('После переноса возвраты изображений проводятся через единый реестр прав.')
            if existing is not None:
                if (existing['owner'], existing['order_num'], existing['units']) != (owner, order_num, units):
                    raise Conflict('Номер возврата уже используется.')
                return existing
            payment = await one(db, '''SELECT o.amount_kopecks,g.id,g.quantity,e.external_id
                FROM web_payment_orders o JOIN entitlement_grants g ON g.account_id=o.owner AND g.package_ref=o.order_num
                JOIN entitlement_events e ON e.id=g.event_id AND e.account_id=g.account_id
                WHERE o.owner=? AND o.order_num=? AND o.currency='RUB'
                  AND g.bucket='paid' AND e.source='payment.prodamus' ''', (owner, order_num))
            if payment is None or not await one(db, 'SELECT 1 FROM payment_target_events WHERE receipt_key=?',
                                                (digest(('web', payment['external_id'])),)):
                raise InvalidOperation('Платёж за этот заказ не подтверждён.')
            previous = await rows(db, "SELECT units,amount,state FROM web_verified_refunds WHERE order_num=? AND state!='cancelled'", (order_num,))
            if any(row['state'] == 'held' for row in previous):
                raise Conflict('Предыдущий возврат ещё не подтверждён.')
            lot = next(item for item in await self.ledger._lots(db, owner) if item['id'] == payment['id'])
            if units > lot['quantity'] - lot['reserved'] - lot['consumed']:
                raise InvalidOperation('Эти права уже использованы или зарезервированы.')
            total_units = units + sum(refund['units'] for refund in previous)
            amount = payment['amount_kopecks'] * total_units // payment['quantity'] - sum(refund['amount'] for refund in previous)
            if amount <= 0:
                raise InvalidOperation('В подтверждённом платеже больше нет суммы для возврата.')
            await db.execute("""INSERT INTO web_verified_refunds (id,owner,grant_id,order_num,units,amount,state,created)
                VALUES(?,?,?,?,?,?,'held',?)""", (refund_id, owner, payment['id'], order_num, units, amount, self.ledger.now()))
            return await one(db, 'SELECT * FROM web_verified_refunds WHERE id=?', (refund_id,))

    async def complete(self, refund_id, *, confirmation, evidence, amount):
        refund_id = account_id(refund_id)
        token(evidence)
        integer(amount, minimum=0)
        if type(confirmation) is not bool:
            raise InvalidOperation('Укажите подтверждённый итог возврата.')
        state = 'confirmed' if confirmation else 'cancelled'
        proof = digest(('web-refund', state, evidence))
        async with connect(self.ledger.path, 5) as db, transaction(db):
            from entitlements.image_cutover import source_marker

            record = await one(db, 'SELECT * FROM web_verified_refunds WHERE id=?', (refund_id,))
            if record is not None and await source_marker(db) is not None and await one(
                    db, "SELECT 1 FROM entitlement_grants WHERE id=? AND kind='image_credit'", (record['grant_id'],)):
                raise InvalidOperation('После переноса возвраты изображений проводятся через единый реестр прав.')
            if record is None or amount != (record['amount'] if confirmation else 0):
                raise InvalidOperation('Сумма подтверждения отличается от зарезервированной.')
            if record['state'] != 'held':
                if (record['state'], record['evidence']) != (state, proof):
                    raise Conflict('Результат возврата уже зафиксирован.')
                return record
            if await one(db, 'SELECT 1 FROM web_verified_refunds WHERE evidence=?', (proof,)):
                raise Conflict('Это подтверждение уже использовано.')
            await db.execute('UPDATE web_verified_refunds SET state=?,resolved=?,evidence=? WHERE id=?',
                             (state, self.ledger.now(), proof, refund_id))
            return await one(db, 'SELECT * FROM web_verified_refunds WHERE id=?', (refund_id,))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    subcommands = parser.add_subparsers(dest='operation', required=True)
    hold = subcommands.add_parser('hold')
    hold.add_argument('refund_id', type=lambda value: str(UUID(value)))
    hold.add_argument('owner')
    hold.add_argument('order_num')
    hold.add_argument('units', type=int)
    for mode in ('confirm', 'cancel'):
        finish = subcommands.add_parser(mode)
        finish.add_argument('refund_id')
        finish.add_argument('evidence')
        if mode == 'confirm':
            finish.add_argument('amount', type=int)
    args = parser.parse_args()
    service = WebRefunds.at(args.database)
    try:
        if args.operation == 'hold':
            result = asyncio.run(service.hold(args.owner, args.order_num, args.units, args.refund_id))
        else:
            result = asyncio.run(service.complete(args.refund_id, confirmation=args.operation == 'confirm',
                                                  evidence=args.evidence, amount=getattr(args, 'amount', 0)))
    except (InvalidOperation, Conflict, AccountStorageError, ValueError) as error:
        parser.exit(1, str(error) + '\n')
    print(json.dumps({key:result[key] for key in ('id', 'state', 'units', 'amount')}))


if __name__ == '__main__':
    main()
