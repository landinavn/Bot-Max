"""One-card synthetic MAX flow. Collaborators must be injected explicitly."""

from dataclasses import dataclass, field
from hmac import digest as hmac_digest
from time import monotonic
from uuid import uuid4

import asyncio
from maxapi.types import MessageCreated, PhotoAttachmentPayload

from . import max_ui as ui
from .dispatch import DispatchJournal, Operation, State
from .errors import PrivacyError
from .max_adapter import MaxPrivacyAdapter, PresentationFailed, verified_peer
from .models import Action, Actor, Permission, Product, Scope, ScopeKind
from .product_gate import ApprovedPolicy, ProductContext, ProductGate
from .repository import PostcardPilotRepository
from .requirements import Input, Stage
from .service import PrivacyService


MODE = 'mode_ny'
_HOLD = 'Новая открытка временно недоступна. Текущие заказы и сохранённые результаты доступны.'
_SOURCES = {
    'own': frozenset({Input.OWN_PHOTO, Input.USER_TEXT}),
    'adult': frozenset({Input.THIRD_PARTY_PHOTO, Input.USER_TEXT}),
    'child': frozenset({Input.CHILD_PHOTO, Input.USER_TEXT}),
}
_PERMISSIONS = {
    'own': (Permission.PERSONAL_DATA, Permission.PHOTO),
    'adult': (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.THIRD_PARTY_PHOTO),
    'child': (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.CHILD_REPRESENTATIVE),
}
_BACK = ('Выйти', 'pc:stop')


@dataclass
class Draft:
    peer: object
    scope: Scope
    expires: float
    choice: str | None = None
    expected: Permission | None = None
    material: str | None = field(default=None, repr=False)
    fixture_photo: object = field(default=None, repr=False)
    result: object = field(default=None, repr=False)
    attempted: bool = False


class PostcardPilot:
    """Synthetic entry point. No default provider, uploader or financial transport."""

    def __init__(self, repository: PostcardPilotRepository, actor: Actor, *, key: bytes,
                 policy_for, ingest, provider, finance, deliver):
        if (not isinstance(repository, PostcardPilotRepository) or not isinstance(actor, Actor)
                or actor.channel != 'max' or not isinstance(key, bytes) or len(key) < 32):
            raise ValueError('Postcard pilot requires a synthetic registry, MAX actor and binding key.')
        self.repository = repository
        self.actor = actor
        self.key = key
        self.policy_for = policy_for
        self.ingest = ingest
        self.provider = provider
        self.finance = finance
        self.deliver = deliver
        self.service = PrivacyService(repository)
        self.journal = DispatchJournal(repository)
        self._draft = None
        self._lock = asyncio.Lock()

    def _peer(self, event):
        peer = verified_peer(event)
        return peer if peer and peer.actor == self.actor else None

    def _gate(self, draft):
        approval = self.policy_for(draft.choice)
        if not isinstance(approval, ApprovedPolicy) or not approval.synthetic or approval.product is not Product.POSTCARDS:
            raise ValueError('Synthetic approval is required.')
        return ProductGate(self.repository, approval)

    @staticmethod
    def _context(draft, stage):
        return ProductContext(draft.peer.actor, Product.POSTCARDS, draft.scope.order_id, draft.scope,
                              _SOURCES[draft.choice], stage, owner_verified=True,
                              material_bound=draft.material is not None)

    async def _owned(self, event, context):
        peer = self._peer(event)
        draft = self._draft
        if (peer and draft and peer == draft.peer and monotonic() < draft.expires
                and (await context.get_data()).get('privacy_postcard_draft') == draft.scope.order_id):
            return draft
        return None

    async def open(self, event, context, *, waiting_state):
        peer = self._peer(event)
        if peer is None:
            return
        async with self._lock:
            scope = Scope(ScopeKind.MATERIAL, Product.POSTCARDS, str(uuid4()), str(uuid4()))
            if self._draft and self._draft.peer == peer and self._draft.attempted and self._draft.result is None:
                await self._send(event, peer, 'Предыдущая отправка требует сверки.', (_BACK,))
                return
            self._draft = Draft(peer, scope, monotonic() + 900)
            await context.clear()
            await context.update_data(mode=MODE, privacy_postcard_draft=scope.order_id)
            await context.set_state(waiting_state)
            await self._send(event, peer, 'Чья фотография будет использоваться для открытки?', (
                ('Моя', 'pc:kind:own'), ('Другого взрослого', 'pc:kind:adult'), ('Ребёнка', 'pc:kind:child'), _BACK,
            ))

    async def callback(self, event, context):
        async with self._lock:
            peer = self._peer(event)
            if peer is None:
                return
            await MaxPrivacyAdapter._ack(event)
            try:
                await self._action(event, context, peer)
            except (PrivacyError, PresentationFailed, ValueError):
                await self._send(event, peer, 'Действие недоступно. Откройте сценарий заново.', (_BACK,))

    async def _action(self, event, context, peer):
        draft = await self._owned(event, context)
        if draft is None:
            return
        payload = event.callback.payload
        if payload == 'pc:stop':
            if not draft.attempted or draft.result is not None:
                self._draft = None
            await context.clear()
            await self._send(event, peer, 'Тест закрыт. Откройте меню командой /start.')
        elif payload.startswith('pc:kind:') and payload[8:] in _SOURCES:
            if draft.choice is not None:
                return
            draft.choice = payload[8:]
            await self._next_document(event, draft)
        elif payload.startswith('pc:c:') and len(payload) == 41:
            def permits(permission, scope, action):
                return (permission is draft.expected and scope == draft.scope
                        and monotonic() < draft.expires and action is not Action.REVOKE)
            receipt = await asyncio.to_thread(self.service.consume_challenge_token, peer.actor, payload[5:],
                                              permits=permits)
            if receipt.event.action is Action.DECLINE:
                self._draft = None
                await context.clear()
                await self._send(event, peer, 'Согласие отклонено. Выберите другой сценарий в /start.')
            else:
                await self._next_document(event, draft)
        elif payload == 'pc:deliver' and draft.result is not None:
            await self.deliver(peer.actor, draft.result)

    async def _next_document(self, event, draft):
        gate = self._gate(draft)
        actor = draft.peer.actor
        approved = set().union(*(rules for _, rules in gate.approval.rules))
        permissions = _PERMISSIONS[draft.choice] + ((Permission.TERMS,) if Permission.TERMS in approved else ())
        for permission in permissions:
            if permission not in approved:
                continue
            if await asyncio.to_thread(self.service.has_permission, actor, permission, draft.scope):
                continue
            draft.expected = permission
            document = await asyncio.to_thread(self.service.current_document, permission)
            if document is None:
                await self._send(event, draft.peer, _HOLD, (_BACK,))
                return
            revision = await asyncio.to_thread(self.service.presentation_revision, actor, permission, draft.scope)
            await self._send(event, draft.peer, ui.version_caption(document))
            for part in ui.document_parts(document.text):
                await MaxPrivacyAdapter._send(event, draft.peer, part, exact=True)
            action = {Permission.TERMS: Action.ACCEPT, Permission.THIRD_PARTY_PHOTO: Action.ATTEST,
                      Permission.CHILD_REPRESENTATIVE: Action.ATTEST}.get(permission, Action.GRANT)
            buttons = []
            for label, decision in (('Подтверждаю', action), ('Отказаться', Action.DECLINE)):
                challenge = await asyncio.to_thread(
                    self.service.issue_challenge, actor, permission, draft.scope, document.reference, decision,
                    ttl_seconds=180, enforce_budget=True, presentation_revision=revision,
                )
                buttons.append((label, 'pc:c:' + challenge.token))
            await self._send(event, draft.peer, ui.ATTESTATIONS.get(permission, 'Выберите действие для этой версии.'),
                             (*buttons, _BACK))
            return
        draft.expected = None
        if await self._allows(gate, draft, Stage.BEFORE_COLLECTION):
            await self._send(event, draft.peer, 'Отправьте одну фотографию для тестовой открытки.', (_BACK,))
        else:
            await self._send(event, draft.peer, _HOLD, (_BACK,))

    async def accept_photo(self, event, context, *, text_state):
        async with self._lock:
            peer = self._peer(event)
            if peer is None:
                return
            draft = await self._owned(event, context)
            if (draft is None or draft.choice is None or draft.expected is not None
                    or not await self._allows(self._gate(draft), draft, Stage.BEFORE_INGEST)):
                await self._send(event, peer, 'Вложение в этом сценарии не скачивалось. Сначала завершите выбор.', (_BACK,))
                return
            body = event.message.body
            photos = [item.payload for item in body.attachments or () if item.type == 'image'
                      and isinstance(item.payload, PhotoAttachmentPayload)] if body else []
            if len(photos) != 1 or type(photos[0].photo_id) is not int or photos[0].photo_id <= 0:
                await self._send(event, peer, 'Нужно одно фото.', (_BACK,))
                return
            tag = hmac_digest(self.key, f'{draft.scope.order_id}:{photos[0].photo_id}'.encode('ascii'), 'sha256').hex()
            if draft.material is not None:
                await self._send(event, peer, 'Для другого фото начните новый сценарий открытки.', (_BACK,))
                return
            # Bind the first SDK attachment before providing it to the injected fixture adapter.
            draft.material = tag
            try:
                draft.fixture_photo = await self.ingest(photos[0])
            except Exception:
                await self._send(event, peer, 'Не удалось принять фото. Начните новый сценарий.', (_BACK,))
                return
            await context.set_state(text_state)
            await self._send(event, peer, 'Напишите тестовое поздравление для открытки.', (_BACK,))

    async def generate(self, event, context):
        async with self._lock:
            peer = self._peer(event)
            if peer is None:
                return
            draft = await self._owned(event, context)
            if not draft or draft.fixture_photo is None:
                await self._send(event, peer, _HOLD, (_BACK,))
                return
            if draft.result is not None:
                await self.deliver(peer.actor, draft.result)
                return
            if draft.attempted:
                await self._send(event, peer, 'Отправка требует сверки. Новый запрос не отправлен.', (_BACK,))
                return
            gate = self._gate(draft)
            if not await self._allows(gate, draft, Stage.BEFORE_INGEST):
                await self._send(event, peer, _HOLD, (_BACK,))
                return
            text = (event.message.body.text or '').strip() if event.message.body else ''
            if (not isinstance(event, MessageCreated) or not 1 <= len(text) <= 300
                    or event.message.body.attachments):
                await self._send(event, peer, 'Введите тестовое поздравление до 300 символов.', (_BACK,))
                return
            if not await self._allows(gate, draft, Stage.BEFORE_PAID_OPERATION) or not await self.finance.available(peer.actor):
                await self._send(event, peer, _HOLD, (_BACK,))
                return
            operation = Operation.create(
                'provider', draft.scope.order_id, peer.actor.subject.namespace, peer.actor.subject.identifier,
                Product.POSTCARDS, draft.scope.material_id, draft.material, sorted(_SOURCES[draft.choice]),
                'mock-postcards', 'generate', tuple((stage, sorted(values)) for stage, values in gate.approval.rules),
            )

            def permits(db):
                return (gate.allows_in_transaction(db, self._context(draft, Stage.BEFORE_PROVIDER))
                        and gate.allows_in_transaction(db, self._context(draft, Stage.BEFORE_PAID_OPERATION)))

            try:
                claim = await asyncio.to_thread(self.journal.claim, operation, permits)
                if claim is None or not await asyncio.to_thread(self.journal.begin, claim, permits):
                    await self._send(event, peer, _HOLD, (_BACK,))
                    return
            except PrivacyError:
                await self._send(event, peer, _HOLD, (_BACK,))
                return
            draft.attempted = True
            try:
                result = await self.provider(draft.fixture_photo, text)
                if result is None:
                    raise RuntimeError('No authoritative result.')
            except Exception:
                try:
                    await asyncio.to_thread(self.journal.finish, claim, State.UNCERTAIN)
                except PrivacyError:
                    pass
                await self._send(event, peer, 'Исход тестовой отправки неизвестен. Повтор отключён.', (_BACK,))
                return
            try:
                if not await asyncio.to_thread(self.journal.finish, claim, State.SUBMITTED):
                    return
                if not await self._allows(gate, draft, Stage.BEFORE_PAID_OPERATION):
                    await self._send(event, peer, 'Результат требует сверки. Списание не выполнено.', (_BACK,))
                    return
                # Settlement preserves the existing result-before-debit order.
                if not await self.finance.settle(peer.actor, operation.key):
                    await self._send(event, peer, 'Не удалось подтвердить расчёт. Повтор отключён.', (_BACK,))
                    return
                if not await asyncio.to_thread(self.journal.finish, claim, State.COMPLETED):
                    return
            except (PrivacyError, RuntimeError):
                await self._send(event, peer, 'Состояние тестовой операции требует сверки.', (_BACK,))
                return
            draft.result = result
            await self.deliver(peer.actor, result)

    @staticmethod
    async def _allows(gate, draft, stage):
        return await asyncio.to_thread(gate.allows, PostcardPilot._context(draft, stage))

    @staticmethod
    async def _send(event, peer, text, buttons=()):
        await MaxPrivacyAdapter._safe_send(event, peer, text, buttons)
