"""Server-owned classification and a live permission read before each MAX send."""

import asyncio
from enum import StrEnum

from .dispatch import DispatchJournal, Operation, State, digest
from .errors import PrivacyError
from .gate_settings import GateMode, GatePolicy
from .models import Actor, Permission, Scope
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


SKIPPED = object()


async def send_marketing(bot, *, user_id: int, campaign: str, part: int = 0, **message):
    """Send one server-defined part. Claims and outcomes outlive the worker and lease."""
    policy = GatePolicy.from_env('MARKETING')
    if policy.mode is GateMode.OFF:
        return await bot.send_message(user_id=user_id, **message)

    def prepare():
        try:
            actor = Actor.from_max(user_id)
            repository = policy.repository_for(actor)
            if repository is None:
                return None
            operation = Operation.create('marketing', digest(campaign, user_id, part),
                                         actor.subject.namespace, actor.subject.identifier, campaign, part)
            journal = DispatchJournal(repository)
            service = PrivacyService(repository)

            def permits(db):
                return (GatePolicy.from_env('MARKETING') == policy
                        and service.allows_in_transaction(db, actor, Permission.MARKETING, Scope()))

            claim = journal.claim(operation, permits)
            if claim and journal.begin(claim, permits):
                return journal, claim
        except PrivacyError:
            pass
        return None

    ready = await asyncio.to_thread(prepare)
    if ready is None:
        return SKIPPED
    journal, claim = ready
    try:
        result = await bot.send_message(user_id=user_id, **message)
    except Exception:
        try:
            await asyncio.to_thread(journal.finish, claim, State.UNCERTAIN)
        except PrivacyError:
            pass   # dispatch_started already fences all retries.
        raise
    try:
        await asyncio.to_thread(journal.finish, claim, State.SENT if result is not None else State.UNCERTAIN)
    except PrivacyError:
        pass       # No retry even if the result could not be recorded locally.
    return result
