"""Isolated MAX pilot. SDK events determine identity and routing."""

import asyncio
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
from secrets import token_urlsafe
from time import monotonic
from uuid import uuid4

from maxapi.types import MessageCallback, MessageCreated, User

from .registry_executor import run_synthetic
from . import max_ui as ui
from .errors import (
    ChallengeLimit, ChallengeUnavailable, DocumentUnavailable, InvalidPrivacyInput,
    PrivacyAccessDenied, RegistryUnavailable,
)
from .models import Action, Actor, Permission, Product, Purpose, Scope, ScopeKind
from .pilot_repository import PilotRepository
from .repository import WorkingPrivacyRepository
from .requirements import Input, Stage
from .service import PrivacyService
from .settings import PrivacySettings


logger = logging.getLogger(__name__)
_GLOBAL = Scope()
_OFFLINE = Scope(purpose=Purpose.OFFLINE_CONVERSIONS)
_TOKEN_ROUTE = re.compile(r'pv:c:([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})')
_POSITIVE = {
    Permission.TERMS: Action.ACCEPT,
    Permission.CHILD_REPRESENTATIVE: Action.ATTEST,
    Permission.THIRD_PARTY_PHOTO: Action.ATTEST,
}
_INPUTS = {
    'own': {Input.OWN_PHOTO},
    'adult': {Input.THIRD_PARTY_PHOTO},
    'child': {Input.CHILD_PHOTO},
    'adults': {Input.MULTIPLE_PEOPLE, Input.THIRD_PARTY_PHOTO},
    'mixed': {Input.MULTIPLE_PEOPLE, Input.THIRD_PARTY_PHOTO, Input.CHILD_PHOTO},
    'children': {Input.CHILD_PHOTO},
}
_PHOTO_ORDER = (Permission.PERSONAL_DATA, Permission.PHOTO,
                Permission.THIRD_PARTY_PHOTO, Permission.CHILD_REPRESENTATIVE)


@dataclass(frozen=True)
class Peer:
    actor: Actor
    chat_id: int = field(repr=False)


def verified_peer(event) -> Peer | None:
    if not isinstance(event, (MessageCreated, MessageCallback)) or event.bot is None or event.message is None:
        return None
    recipient = event.message.recipient
    if recipient.chat_type != 'dialog' or recipient.post_id is not None:
        return None
    me = getattr(event.bot, 'me', None)
    if not isinstance(me, User) or not me.is_bot:
        return None
    sender = event.message.sender
    if isinstance(event, MessageCallback):
        user = event.callback.user
        if (sender is None or not sender.is_bot or sender.user_id != me.user_id
                or recipient.user_id != user.user_id):
            return None
    else:
        user = sender
        if user is None or recipient.user_id not in (None, me.user_id, user.user_id):
            return None
    if (user.is_bot or type(recipient.chat_id) is not int or not recipient.chat_id
            or event.get_ids() != (recipient.chat_id, user.user_id)):
        return None
    try:
        return Peer(Actor.from_max(user.user_id), recipient.chat_id)
    except InvalidPrivacyInput:
        return None


@dataclass
class PhotoDraft:
    peer: Peer
    scope: Scope
    expires: float
    permissions: tuple[Permission, ...] = ()

    @classmethod
    def start(cls, peer):
        return cls(peer, Scope(ScopeKind.ORDER, Product.CUSTOM_ORDER, str(uuid4())), monotonic() + 900)

    def permits(self, peer, permission, scope):
        return (peer == self.peer and monotonic() < self.expires
                and scope == self.scope and permission in self.permissions)


class PresentationFailed(Exception):
    pass


class MaxPrivacyAdapter:
    def __init__(self, settings: PrivacySettings, *, web_roots: tuple[Path, ...] = ()):
        self.settings = settings
        self._web_roots = web_roots
        self._photo: PhotoDraft | None = None
        self._presentation_lock = asyncio.Lock()
        self._history_pages: dict[str, tuple[Peer, int]] = {}

    def peer(self, event) -> Peer | None:
        peer = verified_peer(event)
        if (peer and not self.settings.enforcement and self.settings.pilot_subject is not None
                and self.settings.observes(peer.actor)):
            return peer
        return None

    def intercepts_attachment(self, event) -> bool:
        peer = self.peer(event)
        body = event.message.body if peer and isinstance(event, MessageCreated) else None
        return bool(peer and self._draft(peer) and body and body.attachments
                    and not (body.text or '').lstrip().startswith('/'))

    def reconcile_photo(self, event, *, idle: bool):
        peer = self.peer(event)
        if peer is None or self._draft(peer) is None:
            return
        if isinstance(event, MessageCallback):
            outside = not (event.callback.payload or '').startswith('pv:')
        else:
            body = event.message.body
            outside = bool(body and ((body.text or '').lstrip().startswith('/') or not body.attachments))
        if not idle or outside:
            self._photo = None

    async def discard_attachment(self, event):
        peer = self.peer(event)
        if peer:
            await self._safe_send(
                event, peer, 'В тестовом потоке вложения не принимаются. Файл не скачивался.',
                (ui.CANCEL_PHOTO,),
            )

    async def open(self, event):
        peer = self.peer(event)
        if peer:
            async with self._presentation_lock:
                self._photo = None
                await self._safe_send(event, peer, ui.TITLE, ui.HOME)

    async def callback(self, event, *, photo_start_allowed: bool):
        async with self._presentation_lock:
            await self._callback(event, photo_start_allowed=photo_start_allowed)

    async def _callback(self, event, *, photo_start_allowed: bool):
        peer = self.peer(event)
        if not peer:
            return
        payload = event.callback.payload
        if not isinstance(payload, str) or not payload.isascii() or len(payload) > ui.CALLBACK_LIMIT:
            await self._ack(event)
            return
        try:
            match = _TOKEN_ROUTE.fullmatch(payload)
            if match:
                await self._consume(event, peer, match[1])
                return
            await self._ack(event)
            if payload != 'pv:photo' and not payload.startswith('pv:photo:'):
                self._photo = None
            await self._route(event, peer, payload, photo_start_allowed)
        except RegistryUnavailable:
            await self._safe_send(event, peer, ui.UNAVAILABLE, (ui.BACK,))
        except DocumentUnavailable:
            await self._safe_send(
                event, peer, 'Версия изменилась или документ недоступен. Откройте документ заново.',
                (('Документы сервиса', 'pv:docs:0'), ui.BACK),
            )
        except ChallengeLimit:
            await self._safe_send(event, peer, 'Слишком много открытых подтверждений. Завершите одно или подождите.',
                                  (ui.BACK,))
        except (ChallengeUnavailable, PrivacyAccessDenied, InvalidPrivacyInput, ValueError):
            await self._safe_send(event, peer, 'Это действие недоступно. Откройте нужный раздел заново.', (ui.BACK,))
        except PresentationFailed:
            await self._safe_send(event, peer, 'Не удалось показать экран полностью. Откройте раздел заново.',
                                  (ui.BACK,))
        except Exception:
            # SDK and repository exceptions can contain message content. Never log their arguments or traceback.
            logger.warning('MAX privacy screen could not be processed.')
            await self._safe_send(event, peer, 'Не удалось обновить экран конфиденциальности.', (ui.BACK,))

    def _service(self):
        path = self.settings.registry
        if path is None:
            raise RegistryUnavailable('MAX pilot registry is unavailable.')
        return PrivacyService(PilotRepository(path, web_roots=self._web_roots))

    async def _route(self, event, peer, payload, photo_start_allowed):
        if payload in ('pv:menu', 'pv:stop'):
            self._photo = None
            await self._send(event, peer, ui.TITLE, ui.HOME)
        elif payload == 'pv:other':
            self._photo = None
            await self._send(event, peer, 'Другие настройки', (
                ('Запрос на удаление данных', 'pv:delete'), ('Тест запроса для фото', 'pv:photo'), ui.BACK,
            ))
        elif payload == 'pv:delete':
            await self._send(
                event, peer,
                'Запрос на удаление данных\n\nЗдесь будет маршрут к поддержке. Заявка не отправлена, данные не удалены.',
                (ui.BACK,),
            )
        elif payload in ('pv:docs:0', 'pv:docs:1'):
            page = int(payload[-1])
            buttons = tuple(map(ui.document_button, ui.DOCUMENTS[page * 4:page * 4 + 4]))
            navigation = ('Далее' if page == 0 else 'Предыдущая страница', f'pv:docs:{1-page}')
            await self._send(event, peer, 'Документы сервиса', (*buttons, navigation, ui.BACK))
        elif payload == 'pv:withdraw':
            buttons = tuple((ui.LABELS[item], f'pv:withdraw:{ui.DOCUMENTS.index(item)}') for item in ui.WITHDRAWALS)
            await self._send(event, peer, 'Какое согласие вы хотите отозвать?', (*buttons, ui.BACK))
        elif payload == 'pv:photo':
            if not photo_start_allowed:
                await self._send(event, peer, 'Завершите или отмените текущий сценарий перед тестом фото.', (ui.BACK,))
                return
            self._photo = PhotoDraft.start(peer)
            await self._send(
                event, peer, 'Чья фотография будет использоваться?\nТестовый режим. Пока не присылайте файлы.',
                ui.PHOTO_CHOICES,
            )
        elif payload == 'pv:photo:group' and self._draft(peer):
            await self._send(event, peer, 'Кто есть на общей фотографии?', ui.GROUP_CHOICES)
        elif payload in {f'pv:photo:{option}' for option in _INPUTS}:
            await self._select_photo(event, peer, payload.rsplit(':', 1)[1])
        elif (payload in ('pv:history', 'pv:ads', 'pv:analytics', 'pv:analytics:off') or payload.startswith('pv:h:')
              or re.fullmatch(r'pv:(?:doc|withdraw):[0-7]', payload)):
            await self._registry_screen(event, peer, payload)

    async def _registry_screen(self, event, peer, payload):
        service = await run_synthetic(self._service)
        if payload == 'pv:history' or payload.startswith('pv:h:'):
            before = None
            if payload != 'pv:history':
                stored = self._history_pages.get(payload.removeprefix('pv:h:'))
                if stored is None or stored[0] != peer:
                    raise ChallengeUnavailable('History page is unavailable.')
                before = stored[1]
            text, next_cursor = await run_synthetic(self._history, service, peer, before)
            buttons = (ui.BACK,)
            if next_cursor is not None:
                token = token_urlsafe(12)
                if len(self._history_pages) >= 8:
                    del self._history_pages[next(iter(self._history_pages))]
                self._history_pages[token] = (peer, next_cursor)
                buttons = (('Более ранние события', 'pv:h:' + token), ui.BACK)
            await self._send(event, peer, text, buttons)
        elif payload == 'pv:ads':
            text = await run_synthetic(_status, service, peer.actor, Permission.MARKETING, _GLOBAL)
            await self._send(
                event, peer,
                'Рекламные уведомления\n' + text
                + '\n\nЭто пилот. Выбор сохраняется в реестре. Фильтр рассылок подключается отдельно.'
                ' Сообщения о заказах и платежах остаются доступны.',
                (('Выбрать, получать ли рекламу', f'pv:doc:{ui.DOCUMENTS.index(Permission.MARKETING)}'),
                 ('Отписаться от рекламы', f'pv:withdraw:{ui.DOCUMENTS.index(Permission.MARKETING)}'), ui.BACK),
            )
        elif payload == 'pv:analytics':
            status = await run_synthetic(_status, service, peer.actor, Permission.ANALYTICS, _OFFLINE)
            await self._send(
                event, peer,
                'Аналитика\nОфлайн-конверсии в MAX — ' + status
                + '\nБраузерная аналитика — отдельный выбор в веб-кабинете.\nЭто настройки тестового реестра.',
                ((ui.LABELS[Permission.ANALYTICS], f'pv:doc:{ui.DOCUMENTS.index(Permission.ANALYTICS)}'),
                 ('Отозвать разрешение на офлайн-конверсии', 'pv:analytics:off'), ui.BACK),
            )
        elif payload == 'pv:analytics:off':
            await self._withdraw(event, peer, service, Permission.ANALYTICS, _OFFLINE)
        else:
            permission = ui.DOCUMENTS[int(payload[-1])]
            if payload.startswith('pv:withdraw:') and permission in ui.WITHDRAWALS:
                await self._withdraw(event, peer, service, permission)
            elif payload.startswith('pv:doc:'):
                scope = _OFFLINE if permission is Permission.ANALYTICS else _GLOBAL
                await self._document(event, peer, service, permission, scope,
                                     interactive=permission in ui.GLOBAL_CHOICES)

    @staticmethod
    def _history(service, peer, before):
        events = service.history(peer.actor, limit=9, before_event_id=before)
        lines = ['Мои согласия', '']
        if before is None:
            for permission in sorted(ui.GLOBAL_CHOICES, key=ui.DOCUMENTS.index):
                scope = _OFFLINE if permission is Permission.ANALYTICS else _GLOBAL
                lines.append(f'{ui.LABELS[permission]} — {_status(service, peer.actor, permission, scope)}')
            lines.extend(('', 'Последние события'))
        if not events:
            lines.append('Согласие не предоставлялось.')
        lines.extend(ui.summary_line(event) for event in events[:8])
        return '\n'.join(lines), events[7].event_id if len(events) > 8 else None

    async def _document(self, event, peer, service, permission, scope, *, interactive=True):
        document = await run_synthetic(service.current_document, permission)
        back = ui.BACK if scope.kind is ScopeKind.GLOBAL else ui.CANCEL_PHOTO
        if document is None:
            await self._send(event, peer, ui.NO_DOCUMENT, (back,))
            return
        revision = None
        if interactive:
            await run_synthetic(service.check_challenge_budget, peer.actor)
            revision = await run_synthetic(service.presentation_revision, peer.actor, permission, scope)
        await self._send(event, peer, ui.version_caption(document))
        for part in ui.document_parts(document.text):
            await self._send(event, peer, part, exact=True)
        if not interactive:
            await self._send(event, peer, 'Документ показан полностью.', (back,))
            return
        action = _POSITIVE.get(permission, Action.GRANT)
        buttons = await self._challenges(
            service, peer, document, scope,
            (({Action.ACCEPT: 'Принять оферту', Action.ATTEST: 'Подтверждаю'}.get(action, 'Предоставить согласие'),
              action), ('Отказаться', Action.DECLINE)),
            revision=revision,
        )
        prompt = ui.ATTESTATIONS.get(permission, 'Выберите действие для показанной версии.')
        await self._send(event, peer, prompt, (*buttons, back))

    async def _withdraw(self, event, peer, service, permission, scope=_GLOBAL):
        document = await run_synthetic(service.withdrawal_document, peer.actor, permission, scope)
        if document is None:
            await self._send(event, peer, 'Согласие не предоставлялось.', (ui.BACK,))
            return
        buttons = await self._challenges(service, peer, document, scope, (('Отозвать', Action.REVOKE),))
        await self._send(
            event, peer, f'{ui.LABELS[permission]}\nПодтвердите отзыв. Принимать новый документ для отзыва не нужно.',
            (*buttons, ui.BACK),
        )

    @staticmethod
    async def _challenges(service, peer, document, scope, choices, *, revision=None):
        buttons = []
        for label, action in choices:
            challenge = await run_synthetic(
                service.issue_challenge, peer.actor, document.kind, scope, document.reference, action,
                ttl_seconds=180, enforce_budget=True, presentation_revision=revision,
            )
            buttons.append((label, 'pv:c:' + challenge.token))
        return tuple(buttons)

    async def _consume(self, event, peer, token):
        service = await run_synthetic(self._service)
        draft = self._draft(peer)

        def permits(permission, scope, action):
            if scope == _OFFLINE:
                return permission is Permission.ANALYTICS
            if scope == _GLOBAL:
                choices = ui.WITHDRAWALS if action is Action.REVOKE else ui.GLOBAL_CHOICES
                return permission in choices
            return bool(draft and draft.permits(peer, permission, scope) and action is not Action.REVOKE)

        result = await run_synthetic(service.consume_challenge_token, peer.actor, token,
                                     permits=permits, priority=True)
        decision = result.event
        status = await run_synthetic(_status, service, peer.actor, decision.permission, decision.scope)
        heading = 'Текущее состояние' if result.replayed else 'Решение записано'
        await self._update(event, peer, f'{heading}\n{ui.LABELS[decision.permission]}\n{status}')
        if draft and decision.scope == draft.scope:
            if decision.action is Action.DECLINE:
                self._photo = None
                await self._safe_send(event, peer, 'Тест фото отменён. Присылать файл не нужно.', (ui.BACK,))
            elif not result.replayed:
                await self._next_photo_document(event, peer, service, draft)

    def _draft(self, peer):
        draft = self._photo
        return draft if draft and draft.peer == peer and monotonic() < draft.expires else None

    async def _select_photo(self, event, peer, selected):
        if not self._draft(peer):
            raise ChallengeUnavailable('Photo draft is unavailable.')
        # Rotate the virtual order when the answer changes. Old buttons lose ownership of the current step.
        draft = PhotoDraft.start(peer)
        requirements = PrivacyService.requirements(Product.CUSTOM_ORDER, frozenset(_INPUTS[selected]),
                                                   Stage.BEFORE_COLLECTION)
        draft.permissions = tuple(item for item in _PHOTO_ORDER if item in requirements.proposed)
        self._photo = draft
        await self._next_photo_document(event, peer, await run_synthetic(self._service), draft)

    async def _next_photo_document(self, event, peer, service, draft):
        for permission in draft.permissions:
            if not await run_synthetic(service.has_permission, peer.actor, permission, draft.scope):
                await self._document(event, peer, service, permission, draft.scope)
                return
        self._photo = None
        await self._send(event, peer, 'Тест завершён. Фото для теста не требуется.', (ui.BACK,))

    @staticmethod
    async def _send(event, peer, text, buttons=(), *, exact=False):
        if ui.units(text) > ui.MESSAGE_LIMIT or getattr(event.bot, 'parse_mode', None) is not None:
            raise PresentationFailed
        try:
            result = await event.bot.send_message(
                user_id=int(peer.actor.subject.identifier), text=text, attachments=ui.keyboard(buttons),
                format=None, disable_link_preview=True,
            )
        except Exception:
            raise PresentationFailed from None
        if not result:
            raise PresentationFailed
        if exact:
            body = getattr(getattr(result, 'message', None), 'body', None)
            if getattr(body, 'text', None) != text:
                raise PresentationFailed

    @classmethod
    async def _safe_send(cls, event, peer, text, buttons=()):
        try:
            await cls._send(event, peer, text, buttons)
        except PresentationFailed:
            logger.warning('MAX privacy message was not delivered.')

    @staticmethod
    async def _ack(event):
        try:
            await event.ack(notification='Запрос получен')
        except Exception:
            logger.warning('MAX privacy callback acknowledgment failed.')

    @classmethod
    async def _update(cls, event, peer, text):
        try:
            result = await event.edit(text=text, attachments=ui.keyboard((ui.BACK,)),
                                      disable_link_preview=True, notify=False)
            if result and getattr(result, 'success', True):
                return
        except Exception:
            pass
        await cls._safe_send(event, peer, text, (ui.BACK,))


class WorkingMaxPrivacyAdapter(MaxPrivacyAdapter):
    """Present exact working documents in verified private MAX dialogs."""

    _permissions = frozenset({Permission.TERMS, Permission.PERSONAL_DATA})
    _home = (
        ('Документы сервиса', 'pv:docs:0'), ('Мои согласия', 'pv:history'),
        ('Отозвать согласие на обработку данных', 'pv:withdraw:0'),
    )

    def __init__(self, path, *, web_roots=()):
        super().__init__(PrivacySettings(enabled=True, registry=path), web_roots=web_roots)

    def peer(self, event):
        return verified_peer(event)

    def _service(self):
        return PrivacyService(WorkingPrivacyRepository(self.settings.registry, web_roots=self._web_roots))

    async def open(self, event):
        if peer := self.peer(event):
            await self._safe_send(event, peer, ui.TITLE, self._home)

    async def _route(self, event, peer, payload, photo_start_allowed):
        if payload == 'pv:menu':
            await self._send(event, peer, ui.TITLE, self._home)
        elif payload in ('pv:docs:0', 'pv:docs:1', 'pv:history') or payload.startswith('pv:h:'):
            await super()._route(event, peer, payload, False)
        elif re.fullmatch(r'pv:doc:[0-7]', payload):
            permission = ui.DOCUMENTS[int(payload[-1])]
            service = await run_synthetic(self._service)
            await self._document(event, peer, service, permission, _GLOBAL,
                                 interactive=permission in self._permissions)
        elif payload == 'pv:withdraw:0':
            service = await run_synthetic(self._service)
            await self._withdraw(event, peer, service, Permission.PERSONAL_DATA)

    async def _consume(self, event, peer, token):
        service = await run_synthetic(self._service)
        await self._ack(event)
        result = await run_synthetic(
            service.consume_challenge_token, peer.actor, token, priority=True,
            permits=lambda permission, scope, action: permission in self._permissions and scope == _GLOBAL
            and (permission is not Permission.TERMS or action in (Action.ACCEPT, Action.DECLINE)),
        )
        decision = result.event
        status = await run_synthetic(_status, service, peer.actor, decision.permission, decision.scope)
        await self._update(event, peer, f'{ui.LABELS[decision.permission]}\n{status}')


def _status(service, actor, permission, scope):
    last, current, allowed = service.consent_status(actor, permission, scope)
    if last is None:
        status = 'Согласие не предоставлялось.'
    elif last.action in (Action.REVOKE, Action.DECLINE):
        status = ui.DECISIONS[last.action] + '.'
    elif allowed:
        status = ui.DECISIONS[last.action] + '.'
    elif not current:
        status = ui.NO_DOCUMENT
    else:
        status = 'Требуется повторное подтверждение.'
    if not current and status != ui.NO_DOCUMENT:
        status += ' ' + ui.NO_DOCUMENT
    if last is not None:
        date = last.occurred_at.strftime('%d.%m.%Y %H:%M UTC')
        status += f' Последняя запись · {date} · версия {last.document.version}.'
    return status
