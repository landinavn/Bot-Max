"""Server-owned classification and a live permission read before each MAX send."""

from dataclasses import dataclass
from hashlib import file_digest
from hmac import digest as hmac_digest
import json
from enum import StrEnum

from maxapi import Bot
from maxapi.methods.types.sended_message import SendedMessage
from maxapi.types import InputMedia, InputMediaBuffer

from .dispatch import DispatchJournal, Operation, State, digest
from .errors import PrivacyAccessDenied, PrivacyError
from .gate_settings import GateMode, GatePolicy
from .models import Actor, Permission, Scope
from .repository import WorkingPrivacyRepository
from .service import PrivacyService
from .working_owner import owner_for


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
        stamp = owner.dispatch_stamp()
        actor = Actor.from_max(user_id)
        service = policy.service_for(actor)
        return stamp, service is not None and service.allows_marketing_messages(actor)

    owner = owner_for(policy.working_registry)
    if owner is None:
        return False
    try:
        stamp, allowed = await owner.run(check)
        return allowed and owner.can_dispatch(stamp)
    except PrivacyError:
        return False


class MarketingStatus(StrEnum):
    SENT = 'sent'
    ALREADY_SENT = 'already_sent'
    BLOCKED = 'blocked'
    HOLD = 'hold'
    IN_PROGRESS = 'in_progress'
    UNKNOWN = 'unknown'
    BINDING_MISMATCH = 'binding_mismatch'
    NOT_RECORDED = 'not_recorded'


@dataclass(frozen=True)
class MarketingResult:
    status: MarketingStatus
    legacy: bool = False

    @property
    def confirmed(self):
        return self.status in (MarketingStatus.SENT, MarketingStatus.ALREADY_SENT)

    @property
    def deferred(self):
        return self.status in (MarketingStatus.BLOCKED, MarketingStatus.HOLD, MarketingStatus.IN_PROGRESS,
                               MarketingStatus.BINDING_MISMATCH, MarketingStatus.NOT_RECORDED)


def fingerprint_media(*paths):
    """Hash public campaign source bytes once, outside the per-recipient loop."""
    if GatePolicy.from_env('MARKETING').mode is not GateMode.PILOT:
        return ()
    values = []
    for path in paths:
        if path is None:
            values.append(None)
            continue
        with path.open('rb') as file:
            values.append(file_digest(file, 'sha256').hexdigest())
    return tuple(values)


def _wire_message(bot, message):
    body = {key: message[key] for key in ('text',) if key in message}
    attachments = message.get('attachments') or ()
    if any(isinstance(item, (InputMedia, InputMediaBuffer)) for item in attachments):
        raise ValueError('Campaign media must already be uploaded.')
    body['attachments'] = [item.model_dump(mode='json', exclude_none=True) for item in attachments]
    params = {}
    if isinstance(bot, Bot):
        format_ = bot.resolve_format(message.get('format'), message.get('parse_mode'))
        notify = bot._resolve_notify(notify=message.get('notify'))
        preview = bot._resolve_disable_link_preview(disable_link_preview=message.get('disable_link_preview'))
    else:
        format_ = message.get('format') or message.get('parse_mode')
        notify = message.get('notify')
        preview = message.get('disable_link_preview')
    if format_ is not None:
        body['format'] = format_
    if notify is not None:
        body['notify'] = notify
    if preview is not None:
        params['disable_link_preview'] = 'true' if preview else 'false'
    if set(message) - {'text', 'attachments', 'format', 'parse_mode', 'notify', 'disable_link_preview'}:
        raise ValueError('Unsupported campaign message parameter.')
    return body, params


def _content_binding(identity, version, wire, media_sources):
    if type(version) is not int or version < 1:
        raise ValueError('Expected an immutable campaign version.')
    body, params = wire
    canonical = json.loads(json.dumps(body))
    attachments = canonical['attachments']
    for index, source in enumerate(media_sources):
        attachment = attachments[index]
        if source is not None:
            if attachment.get('type') not in ('image', 'video') or 'token' not in attachment.get('payload', {}):
                raise ValueError('Campaign media does not match its source.')
            attachment['payload']['token'] = {'source_sha256': source}
    payload = json.dumps(['campaign-content-v1', version, canonical, params], sort_keys=True,
                         ensure_ascii=True, separators=(',', ':')).encode('ascii')
    return hmac_digest(identity.encode('ascii'), payload, 'sha256').hex()


async def _send_once(bot, user_id, wire, message):
    if not isinstance(bot, Bot):
        return await bot.send_message(user_id=user_id, **message)
    body, options = wire
    session = await bot.ensure_session()
    # maxapi's send_message retries server/connection errors and attachment.not.ready.
    # aiohttp does not retry POST, and redirects are disabled for this request.
    async with session.post(bot.api_url + '/messages', params={**options, 'user_id': user_id},
                            json=body, allow_redirects=False) as response:
        if not 200 <= response.status < 300:
            return None
        sent = SendedMessage.model_validate(await response.json())
        return sent if sent.message.body and sent.message.body.mid else None


async def send_marketing(bot, *, user_id: int, campaign: str, part: int = 0, version: int = 1,
                         media_sources=(), allow_send=True, **message) -> MarketingResult:
    """Recover a confirmed part or claim exactly this bound campaign content."""
    from max_subject_requests import permits

    if not await permits(user_id):
        return MarketingResult(MarketingStatus.BLOCKED)
    policy = GatePolicy.from_env('MARKETING')
    if policy.mode is GateMode.OFF:
        if not allow_send:
            return MarketingResult(MarketingStatus.NOT_RECORDED, legacy=True)
        sent = await bot.send_message(user_id=user_id, **message)
        return MarketingResult(MarketingStatus.SENT if sent is not None else MarketingStatus.UNKNOWN, legacy=True)
    if policy.mode is GateMode.HOLD:
        return MarketingResult(MarketingStatus.HOLD)

    def disposition(state):
        if state is State.SENT:
            return MarketingStatus.ALREADY_SENT
        if state in (State.STARTED, State.UNCERTAIN):
            return MarketingStatus.UNKNOWN
        if state in (State.BLOCKED, State.CANCELLED):
            return MarketingStatus.BLOCKED
        return MarketingStatus.NOT_RECORDED if state is None else MarketingStatus.IN_PROGRESS

    def prepare():
        try:
            stamp = owner.dispatch_stamp()
            actor = Actor.from_max(user_id)
            if actor != policy.pilot:
                return MarketingStatus.BLOCKED
            repository = policy.repository_for(actor)
            if repository is None:
                return MarketingStatus.HOLD
            wire = _wire_message(bot, message)
            content = _content_binding(policy.registry_identity, version, wire, media_sources)
            operation = Operation.create('marketing', digest(campaign, user_id, part),
                                         actor.subject.namespace, actor.subject.identifier, campaign, part,
                                         version, content)
            template = Operation.create('marketing', digest('campaign-template', campaign, part),
                                        campaign, part, version, content)
            journal = DispatchJournal(repository)
            service = PrivacyService(repository)
            if not allow_send:
                return disposition(journal.state(operation, campaign_template=template))

            def permits(db):
                return (GatePolicy.from_env('MARKETING') == policy
                        and service.allows_in_transaction(db, actor, Permission.MARKETING, Scope()))

            claim, state = journal.prepare_marketing(operation, template, permits)
            if claim:
                return journal, claim, wire, stamp
            if GatePolicy.from_env('MARKETING') != policy:
                return MarketingStatus.HOLD
            return disposition(state)
        except (PrivacyAccessDenied, AttributeError, IndexError, TypeError, ValueError):
            return MarketingStatus.BINDING_MISMATCH

    owner = owner_for(policy.working_registry)
    if owner is None:
        return MarketingResult(MarketingStatus.HOLD)
    try:
        ready = await owner.run(prepare)
    except PrivacyError:
        return MarketingResult(MarketingStatus.HOLD)
    if isinstance(ready, MarketingStatus):
        return MarketingResult(ready)
    journal, claim, wire, stamp = ready
    if not owner.can_dispatch(stamp):
        # Preserve the committed marker. The next attempt must reconcile it.
        return MarketingResult(MarketingStatus.UNKNOWN)
    try:
        result = await _send_once(bot, user_id, wire, message)
    except Exception:
        result = None
    try:
        if result is not None and await owner.run(journal.finish, claim, State.SENT):
            return MarketingResult(MarketingStatus.SENT)
        if result is None:
            await owner.run(journal.finish, claim, State.UNCERTAIN)
    except PrivacyError:
        pass  # The durable dispatch_started marker already fences retries.
    return MarketingResult(MarketingStatus.UNKNOWN)
