"""One-card synthetic MAX flow. Collaborators must be injected explicitly."""

from hmac import digest as hmac_digest
from time import time

import asyncio
from maxapi.types import MessageCreated, PhotoAttachmentPayload

from . import max_ui as ui
from .errors import PrivacyError
from .max_adapter import MaxPrivacyAdapter, PresentationFailed, verified_peer
from .models import Action, Actor, Permission, Product
from .postcard_drafts import PostcardDraftRepository, Step
from .postcard_settlement import SyntheticSettlement
from .postcard_workflow import PostcardWorkflow, Progress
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


class PostcardPilot:
    """Synthetic entry point. No default provider, uploader or financial transport."""

    def __init__(self, repository: PostcardPilotRepository, actor: Actor, *, key: bytes,
                 drafts, policy_for, ingest, correct_text, provider, finance, deliver):
        if (not isinstance(repository, PostcardPilotRepository) or not isinstance(actor, Actor)
                or actor.channel != 'max' or not isinstance(key, bytes) or len(key) < 32
                or not isinstance(drafts, PostcardDraftRepository) or not isinstance(finance, SyntheticSettlement)
                or finance.repository is not drafts):
            raise ValueError('Postcard pilot requires isolated synthetic authorities and a MAX actor.')
        drafts.bind(repository.identity(), key)
        self.repository = repository
        self.drafts = drafts
        self.actor = actor
        self.key = key
        self.policy_for = policy_for
        self.ingest = ingest
        self.deliver = deliver
        self.service = PrivacyService(repository)
        self.workflow = PostcardWorkflow(repository, drafts, finance, correct_text, provider)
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
        inputs = frozenset({Input.USER_TEXT}) if stage is Stage.BEFORE_TEXT_PROVIDER else _SOURCES[draft.choice]
        return ProductContext(draft.peer.actor, Product.POSTCARDS, draft.scope.order_id, draft.scope,
                              inputs, stage, owner_verified=True, material_bound=draft.material is not None)

    async def _owned(self, event, context):
        peer = self._peer(event)
        draft_id = (await context.get_data()).get('privacy_postcard_draft')
        return self.drafts.find(peer, draft_id) if peer and draft_id else None

    @staticmethod
    async def _select(context, draft, waiting_state, text_state):
        await context.clear()
        await context.update_data(mode=MODE, privacy_postcard_draft=draft.scope.order_id)
        await context.set_state(text_state if draft.step in (Step.TEXT, Step.PROCESSING) else waiting_state)

    async def open(self, event, context, *, waiting_state, text_state):
        peer = self._peer(event)
        if peer is None:
            return
        async with self._lock:
            try:
                draft = self.drafts.find(peer)
                if draft is None:
                    draft = self.drafts.create(peer) or self.drafts.find(peer)
                await self._select(context, draft, waiting_state, text_state)
                await self._present(event, draft)
            except (PrivacyError, PresentationFailed, ValueError):
                await self._send(event, peer, _HOLD, (_BACK,))

    async def callback(self, event, context, *, waiting_state, text_state):
        async with self._lock:
            peer = self._peer(event)
            if peer is None:
                return
            await MaxPrivacyAdapter._ack(event)
            try:
                await self._action(event, context, peer, waiting_state, text_state)
            except (PrivacyError, PresentationFailed, ValueError):
                await self._send(event, peer, 'Действие недоступно. Откройте сценарий заново.', (_BACK,))

    async def _action(self, event, context, peer, waiting_state, text_state):
        payload = event.callback.payload
        command, separator, reference = payload[3:].partition(':')
        if separator and command in ('resume', 'new', 'continue', 'result'):
            draft = self.drafts.find(peer, reference)
            if draft is None:
                return
            if command == 'new':
                draft = self.drafts.create(peer, previous=reference) or self.drafts.find(peer)
            await self._select(context, draft, waiting_state, text_state)
            if draft.step is Step.PROCESSING and command in ('continue', 'result'):
                await self._process(event, draft, allow_new=command == 'continue', deliver=True)
            else:
                await self._present(event, draft)
            return

        draft = await self._owned(event, context)
        if draft is None:
            return
        if payload == 'pc:stop':
            if draft.step is not Step.PROCESSING:
                self.drafts.advance(draft, Step.CLOSED)
            await context.clear()
            await self._send(event, peer, 'Тест закрыт. Откройте меню командой /start.')
        elif payload.startswith('pc:kind:') and draft.step is Step.CHOICE and time() < draft.expires:
            choice, _, order_id = payload[8:].partition(':')
            if choice in _SOURCES and order_id == draft.scope.order_id:
                draft = self.drafts.advance(draft, Step.DOCUMENTS, choice=choice)
                await self._next_document(event, draft)
        elif payload.startswith('pc:c:') and len(payload) == 41 and draft.step is Step.DOCUMENTS:
            def permits(permission, scope, action):
                return (permission is draft.expected and scope == draft.scope
                        and time() < draft.expires and action is not Action.REVOKE)
            receipt = await asyncio.to_thread(self.service.consume_challenge_token, peer.actor, payload[5:],
                                              permits=permits)
            if receipt.event.action is Action.DECLINE:
                self.drafts.advance(draft, Step.CLOSED)
                await context.clear()
                await self._send(event, peer, 'Согласие отклонено. Выберите другой сценарий в /start.')
            else:
                await self._next_document(event, draft)
        elif payload == 'pc:deliver' and draft.step is Step.PROCESSING:
            await self._process(event, draft, allow_new=False, deliver=True)

    async def _present(self, event, draft):
        if draft.step is Step.PROCESSING:
            await self._process(event, draft, allow_new=False, deliver=False)
        elif draft.step is Step.CLOSED or time() >= draft.expires:
            await self._send(event, draft.peer, 'Черновик закрыт или истёк.', self._actions(draft))
        elif draft.step is Step.CHOICE:
            order = draft.scope.order_id
            await self._send(event, draft.peer, 'Чья фотография будет использоваться для открытки?', (
                ('Моя', 'pc:kind:own:' + order), ('Другого взрослого', 'pc:kind:adult:' + order),
                ('Ребёнка', 'pc:kind:child:' + order), _BACK,
            ))
        elif draft.step in (Step.DOCUMENTS, Step.PHOTO):
            await self._next_document(event, draft)
        elif await self._allows(self._gate(draft), draft, Stage.BEFORE_INGEST):
            await self._send(event, draft.peer, 'Напишите тестовое поздравление для открытки.', self._actions(draft))
        else:
            await self._send(event, draft.peer, _HOLD, self._actions(draft))

    @staticmethod
    def _actions(draft, *buttons):
        return (*buttons, ('Новый отдельный заказ', 'pc:new:' + draft.scope.order_id), _BACK)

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
            draft = self.drafts.advance(draft, Step.DOCUMENTS, expected=permission)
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
        if await self._allows(gate, draft, Stage.BEFORE_COLLECTION):
            draft = self.drafts.advance(draft, Step.PHOTO)
            await self._send(event, draft.peer, 'Отправьте одну фотографию для тестовой открытки.', (_BACK,))
        else:
            await self._send(event, draft.peer, _HOLD, (_BACK,))

    async def accept_photo(self, event, context, *, text_state):
        async with self._lock:
            peer = self._peer(event)
            if peer is None:
                return
            draft = await self._owned(event, context)
            if (draft is None or draft.step is not Step.PHOTO or time() >= draft.expires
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
            if draft.material is not None and draft.material != tag:
                await self._send(event, peer, 'Для другого фото начните новый сценарий открытки.', self._actions(draft))
                return
            # Bind the first SDK attachment before providing it to the injected fixture adapter.
            try:
                if draft.material is None:
                    draft = self.drafts.bind_material(draft, tag)
                self.drafts.save_photo(draft, await self.ingest(photos[0]))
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
            try:
                draft = await self._owned(event, context)
                if draft and draft.step is Step.PROCESSING:
                    await self._process(event, draft, allow_new=False, deliver=True)
                    return
                if not draft or draft.step is not Step.TEXT or time() >= draft.expires:
                    await self._send(event, peer, _HOLD, (_BACK,))
                    return
                if not await self._allows(self._gate(draft), draft, Stage.BEFORE_INGEST):
                    await self._send(event, peer, _HOLD, self._actions(draft))
                    return
                body = event.message.body
                text = (body.text or '').strip() if body else ''
                if not isinstance(event, MessageCreated) or not 1 <= len(text) <= 300 or body.attachments:
                    await self._send(event, peer, 'Введите тестовое поздравление до 300 символов.', (_BACK,))
                    return
                draft = self.drafts.freeze_text(draft, text)
                await self._process(event, draft, allow_new=True, deliver=True)
            except (PrivacyError, ValueError, RuntimeError):
                await self._send(event, peer, _HOLD, (_BACK,))

    async def _process(self, event, draft, *, allow_new, deliver):
        progress = await self.workflow.run(draft, self._gate(draft), self._context, allow_new=allow_new)
        order = draft.scope.order_id
        buttons = ()
        if progress is Progress.DELIVERABLE:
            if deliver:
                try:
                    await self.deliver(draft.peer.actor, self.drafts.artifact(draft, 'result')[0])
                except Exception:
                    await self._send(event, draft.peer, 'Открытка сохранена. Повторите выдачу.',
                                     self._actions(draft, ('Выдать открытку', 'pc:result:' + order)))
                    return
            text = 'Открытка сохранена.'
            buttons = (('Выдать открытку', 'pc:result:' + order),)
        elif progress in (Progress.READY, Progress.NO_ENTITLEMENT):
            text = ('Черновик сохранён.' if progress is Progress.READY else 'Нет доступного тестового права.')
            buttons = (('Продолжить этот заказ', 'pc:continue:' + order),)
        elif progress is Progress.BLOCKED:
            text = 'Обработка заблокирована разрешениями.'
        else:
            text = 'Исход требует сверки. Новый запрос для этого заказа не отправлен.'
        await self._send(event, draft.peer, text, self._actions(draft, *buttons))

    @staticmethod
    async def _allows(gate, draft, stage):
        return await asyncio.to_thread(gate.allows, PostcardPilot._context(draft, stage))

    @staticmethod
    async def _send(event, peer, text, buttons=()):
        await MaxPrivacyAdapter._safe_send(event, peer, text, buttons)
