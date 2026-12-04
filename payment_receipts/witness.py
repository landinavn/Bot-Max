"""Independent, authenticated checkpoint for the mandatory synthetic profile."""

import asyncio
from contextlib import contextmanager, closing
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .guard import PaymentAuthorizationError, checked_key, digest, mac
from .registry import ReceiptRegistry, RegistryUnavailable, _open, new_private_file, verify_private_file


class IndependentWitness:
    def __init__(self, path: Path, key_pin: str):
        self.path = path.absolute()
        self.key_path = self.path / 'witness.key'
        self.database = self.path / 'witness.sqlite3'
        self.seal = self.path / 'witness-seal.json'
        self.lock = self.path / 'publication.lock'
        self.key_pin = key_pin

    @classmethod
    def provision(cls, path, operators):
        root = path.absolute()
        root.mkdir(mode=0o700, exist_ok=False)
        secret = os.urandom(32)
        witness = cls(root, hashlib.sha256(secret).hexdigest())
        new_private_file(witness.key_path)
        with witness.key_path.open('wb') as key:
            key.write(secret)
            key.flush()
            os.fsync(key.fileno())
        new_private_file(witness.lock)
        new_private_file(witness.database)
        with closing(_open(witness.database)) as db, db:
            db.execute('CREATE TABLE checkpoint(id INTEGER PRIMARY KEY, payload TEXT, tag TEXT) STRICT')
            db.execute('CREATE TABLE operators(actor TEXT PRIMARY KEY, proof TEXT, tag TEXT) STRICT')
            for actor, token in operators.items():
                if not isinstance(actor, str) or not actor.isascii() or not actor.isalnum() or len(actor) > 40:
                    raise ValueError('Invalid synthetic operator identity')
                if not isinstance(token, str) or len(token) < 16:
                    raise ValueError('Synthetic operator tokens must be independent credentials')
                proof = mac(secret, 'operator-token', (actor, token))
                db.execute('INSERT INTO operators VALUES (?,?,?)',
                           (actor, proof, mac(secret, 'operator-directory', (actor, proof))))
        return witness

    def secret(self):
        try:
            if self.path.is_symlink() or self.path.stat().st_mode & 0o077:
                raise RegistryUnavailable('Invalid independent witness directory')
            return checked_key(self.key_path, self.key_pin)
        except (OSError, PaymentAuthorizationError) as exc:
            raise RegistryUnavailable('Independent witness cannot be authenticated') from exc

    def bind(self, root, identity, registry_hash):
        if self.path.is_relative_to(root) or root.is_relative_to(self.path):
            raise RegistryUnavailable('Witness must be outside the snapshot root')
        secret = self.secret()
        payload = {'identity': identity, 'root': str(root), 'registry': [0, registry_hash],
                   'targets': {'max': [0, ''], 'web': [0, '']}}
        with self._publication():
            with closing(_open(self.database)) as db, db:
                db.execute('INSERT INTO checkpoint VALUES (1,?,?)',
                           (json.dumps(payload), mac(secret, 'checkpoint', payload)))
            self._seal(secret, payload)

    @contextmanager
    def _publication(self):
        verify_private_file(self.lock)
        descriptor = os.open(self.lock, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise RegistryUnavailable('Witness publication is busy') from exc
                    time.sleep(.02)
            yield
        finally:
            os.close(descriptor)

    def _seal(self, secret, state):
        temporary = self.path / f'.seal-{uuid4().hex}'
        try:
            new_private_file(temporary)
            with temporary.open('w') as stream:
                json.dump((state, mac(secret, 'publication-seal', state)), stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.seal)
            descriptor = os.open(self.path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)

    def _check_seal(self, secret, state):
        verify_private_file(self.seal)
        sealed, tag = json.loads(self.seal.read_text())
        if (not hmac.compare_digest(mac(secret, 'publication-seal', sealed), tag)
                or sealed['identity'] != state['identity'] or sealed['root'] != state['root']):
            raise RegistryUnavailable('Invalid publication seal')
        for actual, expected in ((state['registry'], sealed['registry']), *(
            (state['targets'][audience], sealed['targets'][audience]) for audience in ('max', 'web')
        )):
            if actual[0] < expected[0] or actual[0] == expected[0] and actual[1] != expected[1]:
                raise RegistryUnavailable('Independent checkpoint was rolled back')
        return sealed

    @contextmanager
    def transaction(self, root):
        secret = self.secret()
        try:
            with self._publication():
                with closing(_open(self.database)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    row = db.execute('SELECT payload,tag FROM checkpoint WHERE id=1').fetchone()
                    if not row:
                        raise RegistryUnavailable('The independent checkpoint is missing')
                    state = json.loads(row[0])
                    if not isinstance(state, dict) or not hmac.compare_digest(mac(secret, 'checkpoint', state), row[1]):
                        raise RegistryUnavailable('The checkpoint signature is invalid')
                    if state['root'] != str(root):
                        raise RegistryUnavailable('Wrong snapshot root for this witness')
                    sealed = self._check_seal(secret, state)
                    previous = row[1]
                    yield state
                    tag = mac(secret, 'checkpoint', state)
                    if tag != previous:
                        db.execute('UPDATE checkpoint SET payload=?,tag=? WHERE id=1', (json.dumps(state), tag))
                if state != sealed:
                    self._seal(secret, state)
        except PaymentAuthorizationError:
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise RegistryUnavailable('Independent checkpoint unavailable') from exc

    def authorize_operator(self, actor, token):
        if not isinstance(actor, str) or not isinstance(token, str):
            raise PermissionError('Operator authorization required')
        secret = self.secret()
        try:
            with closing(_open(self.database)) as db:
                row = db.execute('SELECT proof,tag FROM operators WHERE actor=?', (actor,)).fetchone()
        except (OSError, sqlite3.Error) as exc:
            raise RegistryUnavailable('Operator directory unavailable') from exc
        if not row or not hmac.compare_digest(mac(secret, 'operator-directory', (actor, row[0])), row[1]):
            raise PermissionError('Operator authorization required')
        if not hmac.compare_digest(mac(secret, 'operator-token', (actor, token)), row[0]):
            raise PermissionError('Operator authorization required')

    def check_targets(self, root, targets, historical, *, publish=None, split=None):
        with self.transaction(root) as state:
            for audience, path in targets.items():
                if split is None:
                    verify_private_file(path)
                    public, pin = self.key_path, self.key_pin
                else:
                    split.verify_target(audience)
                    public, pin = split.public_key, split.public_pin
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db, db:
                    db.execute('BEGIN')
                    marker = db.execute('SELECT identity,audience,key_path,key_pin FROM payment_write_guard').fetchone()
                    if marker != (state['identity'], audience, str(public), pin):
                        raise RegistryUnavailable('Wrong mandatory target authority')
                    sequence, chain = 0, ''
                    floor, expected = state['targets'][audience]
                    for current, receipt, binding, current_chain in db.execute(
                        'SELECT sequence,receipt_key,binding,chain FROM payment_target_events ORDER BY sequence',
                    ):
                        if (current != sequence + 1 or current_chain != digest((chain, current, receipt, binding))
                                or (current == floor and current_chain != expected)):
                            raise RegistryUnavailable('Target payment journal is inconsistent')
                        sequence, chain = current, current_chain
                    if sequence < floor:
                        raise RegistryUnavailable('A target payment database was rolled back')
                    if audience == 'max':
                        self._check_history(db, historical)
                    if publish == audience:
                        state['targets'][audience] = [sequence, chain]

    @staticmethod
    def _check_history(db, historical):
        from payment_identity_store import MAX_TABLES, _legacy_identity

        tables = {product: table for table, product in MAX_TABLES.items()}
        db.row_factory = sqlite3.Row
        for product, order_num, receipt, snapshot in historical:
            table = tables.get(product)
            if table is None:
                raise RegistryUnavailable('Invalid historical payment class')
            row = db.execute(f'SELECT * FROM {table} WHERE order_id=?', (order_num,)).fetchone()
            if (not row or row['status'] not in ('paid', 'manual', 'completed')
                    or row['provider_payment_id'] != receipt or not row['paid_at']
                    or _legacy_identity(product, row).identity.snapshot != snapshot):
                raise RegistryUnavailable('Target database lost an attested historical payment')


def _registry_hash(db):
    protected = ('receipts', 'order_claims', 'reconciliation_required', 'operator_decisions', 'manual_recoveries')
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='live_link_requests'").fetchone():
        protected += ('live_link_requests',)
    return digest([sorted([tuple(row) for row in db.execute(f'SELECT * FROM {table}')], key=repr)
                   for table in protected])


class MandatoryRegistry(ReceiptRegistry):
    def __init__(self, root, witness, *, clock, checkout_path, split=None, grant_source="synthetic"):
        super().__init__(root, clock=clock)
        self.root = root
        self.witness = witness
        self.checkout_path = checkout_path
        self.split = split
        self.grant_source = grant_source

    def provision(self):
        identity = super().provision()
        with closing(_open(self.path)) as db, db:
            db.execute('CREATE TABLE witnessed_registry(sequence INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL) STRICT')
            if self.grant_source == 'payment.prodamus':
                db.execute("""CREATE TABLE live_link_requests(
                    order_num TEXT PRIMARY KEY NOT NULL, binding TEXT NOT NULL, link TEXT
                ) STRICT""")
            snapshot = _registry_hash(db)
            db.execute('INSERT INTO witnessed_registry VALUES (0,?)', (snapshot,))
        self.witness.bind(self.root, identity, snapshot)
        return identity

    def _transaction(self, action):
        # The independent lock covers commit of the registry and publication of its witness.
        with self.witness.transaction(self.root) as state:
            def observe(db, identity):
                floor, anchor = state['registry']
                sequence = db.execute('SELECT sequence FROM authority').fetchone()[0]
                known = db.execute('SELECT fingerprint FROM witnessed_registry WHERE sequence=?', (floor,)).fetchone()
                current = db.execute('SELECT fingerprint FROM witnessed_registry WHERE sequence=?', (sequence,)).fetchone()
                if (state['identity'] != identity or sequence < floor or not known or known[0] != anchor
                        or not current or current[0] != _registry_hash(db)):
                    raise RegistryUnavailable('Registry rollback or inconsistent state')
                result = action(db, identity)
                snapshot = current[0]
                if db.total_changes:
                    sequence += 1
                    snapshot = _registry_hash(db)
                    db.execute('INSERT INTO witnessed_registry VALUES (?,?)', (sequence, snapshot))
                state['registry'] = [sequence, snapshot]
                return result
            return super()._transaction(observe)

    async def verify_targets(self, targets, *, publish=None):
        historical = await self._run(lambda db, _: [tuple(row) for row in db.execute(
            """SELECT product,order_num,receipt,snapshot FROM receipts
                WHERE historical=1 AND state='settled'""",
        )])
        return await asyncio.to_thread(self.witness.check_targets, self.root, targets, historical, publish=publish, split=self.split)

    async def qualify_target(self, reference, audience, operation, receipt, order_num, binding):
        def qualify(db, identity):
            job = self._execution(db, reference)
            if (job is None or job['state'] != 'settlement_pending' or job['reason'] or job['order_num'] != order_num
                    or job['channel'] != audience):
                raise PaymentAuthorizationError('No matching registry authorization for this target')
            if audience == 'max' and (job['product'] != operation or job['snapshot'] != binding
                                      or receipt != reference.provider_payment_id):
                raise PaymentAuthorizationError('Native write does not match the registry')
            if audience == 'web':
                from web_payment_checkout import CHECKOUT_QUERY, _intent
                from .guard import grant_binding
                from .settlement import web_grant_event

                path = self.checkout_path
                if self.split is not None and path == self.split.web.database:
                    self.split.verify_target('web')
                else:
                    verify_private_file(path)
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as checkout:
                    checkout.row_factory = sqlite3.Row
                    row = checkout.execute(CHECKOUT_QUERY + ' WHERE o.order_num=?', (order_num,)).fetchone()
                if not row:
                    raise PaymentAuthorizationError('Authoritative Web attempt is missing')
                intent = _intent(row)
                event, command = web_grant_event(intent.order, intent, job, reference, source=self.grant_source)
                if (operation != 'entitlement' or receipt != event.external_id
                        or row['binding'] != job['entitlement'] or intent.binding != job['entitlement']
                        or intent.order.snapshot != job['snapshot'] or grant_binding(event, command) != binding):
                    raise PaymentAuthorizationError('Web grant does not match the registry')
            return identity

        identity = await self._run(qualify)
        return identity, audience, operation, receipt, order_num, binding

    async def authorize_target(self, reference, audience, operation, receipt, order_num, binding):
        arguments = (audience, operation, receipt, order_num, binding)
        if self.split is not None:
            return await self.split.sign(reference, *arguments)
        claims = await self.qualify_target(reference, *arguments)
        return mac(self.witness.secret(), 'target-write', claims)
