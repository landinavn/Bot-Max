"""Server-owned classification and a live permission read before each MAX send."""

import asyncio
from enum import StrEnum

from .errors import PrivacyError
from .gate_settings import GateMode, GatePolicy
from .models import Actor
from .repository import WorkingPrivacyRepository
from .service import PrivacyService


class MessageKind(StrEnum):
    TRANSACTIONAL = 'transactional'
    SERVICE = 'service'
    MARKETING = 'marketing'
    UNKNOWN = 'unknown'


def permitted(repository: WorkingPrivacyRepository, actor: Actor, kind: MessageKind) -> bool:
    if kind is MessageKind.TRANSACTIONAL or kind is MessageKind.SERVICE:
        return True
    if kind is not MessageKind.MARKETING or not isinstance(repository, WorkingPrivacyRepository):
        return False
    try:
        return PrivacyService(repository).allows_marketing_messages(actor)
    except PrivacyError:
        return False


async def allows_max_message(user_id: int, kind: MessageKind) -> bool:
    if kind is MessageKind.TRANSACTIONAL or kind is MessageKind.SERVICE:
        return True
    policy = GatePolicy.from_env('MARKETING')
    if policy.mode is GateMode.OFF:
        return True
    if kind is not MessageKind.MARKETING:
        return False

    def check():
        try:
            actor = Actor.from_max(user_id)
            service = policy.service_for(actor)
            return service is not None and service.allows_marketing_messages(actor)
        except PrivacyError:
            return False

    return await asyncio.to_thread(check)
