"""Register only the private, opt-in MAX pilot router."""

import logging
from pathlib import Path

from maxapi import Router
from maxapi.context import MemoryContext
from maxapi.filters.filter import BaseFilter
from maxapi.types import MessageCallback

from .errors import InvalidPrivacyInput
from .max_adapter import MaxPrivacyAdapter, WorkingMaxPrivacyAdapter
from .models import Namespace
from .settings import PrivacySettings


logger = logging.getLogger(__name__)


class PilotInput(BaseFilter):
    def __init__(self, adapter, predicate):
        self.adapter = adapter
        self.predicate = predicate

    async def __call__(self, event):
        return bool(self.adapter.peer(event) and self.predicate(event))


async def _idle_context(context, idle_state):
    return ((await context.get_state()) in (None, idle_state)
            and not await context.get_data())


class PhotoLifecycle:
    """Observe normal navigation ahead of the product router without changing its FSM."""

    def __init__(self, adapter, idle_state):
        self.adapter = adapter
        self.idle_state = idle_state

    async def __call__(self, handler, event, data):
        if self.adapter.peer(event):
            self.adapter.reconcile_photo(event, idle=await _idle_context(data['context'], self.idle_state))
        return await handler(event, data)


class PilotAttachment(BaseFilter):
    def __init__(self, adapter, idle_state):
        self.adapter = adapter
        self.idle_state = idle_state

    async def __call__(self, event, context):
        return (self.adapter.intercepts_attachment(event)
                and await _idle_context(context, self.idle_state))


def create_max_router(adapter: MaxPrivacyAdapter, *, idle_state=None) -> Router:
    router = Router()

    @router.message_created(PilotInput(
        adapter, lambda event: event.message.body is not None and event.message.body.text == '/privacy',
    ))
    async def open_privacy(event):
        await adapter.open(event)

    @router.message_created(PilotAttachment(adapter, idle_state))
    async def ignore_prototype_attachment(event):
        await adapter.discard_attachment(event)

    @router.message_callback(PilotInput(
        adapter, lambda event: isinstance(event, MessageCallback)
        and isinstance(event.callback.payload, str) and event.callback.payload.startswith('pv:'),
    ))
    async def privacy_callback(event, context: MemoryContext):
        allowed = await _idle_context(context, idle_state)
        adapter.reconcile_photo(event, idle=allowed)
        await adapter.callback(event, photo_start_allowed=allowed)

    return router


def register_max_privacy(dispatcher, *, settings=None, web_roots: tuple[Path, ...] = ()) -> bool:
    """Opt-in registration. No registry access until a verified pilot interacts."""
    try:
        settings = PrivacySettings.from_env() if settings is None else settings
    except InvalidPrivacyInput:
        logger.warning('MAX privacy pilot configuration is invalid.')
        return False
    if not settings.enabled:
        return False
    if (settings.enforcement or settings.pilot_subject is None
            or settings.pilot_subject.namespace is not Namespace.MAX
            or settings.registry is None or not settings.registry.is_absolute()):
        logger.warning('MAX privacy pilot configuration is incompatible.')
        return False
    from handlers import PosterStates

    adapter = MaxPrivacyAdapter(settings, web_roots=web_roots)
    dispatcher.register_outer_middleware(PhotoLifecycle(adapter, PosterStates.waiting_for_mode))
    dispatcher.include_routers(create_max_router(adapter, idle_state=PosterStates.waiting_for_mode))
    return True


def register_working_max_privacy(dispatcher, path: Path) -> None:
    if not path.is_absolute() or path != path.resolve():
        logger.warning('Working MAX consent configuration is incompatible.')
        return
    dispatcher.include_routers(create_max_router(WorkingMaxPrivacyAdapter(path)))
