"""Separate analytics purposes and a typed, minimal offline conversion payload."""

from dataclasses import dataclass
import re

from .errors import PrivacyError
from .gate_settings import GateMode, GatePolicy
from .models import Actor, Purpose
from .repository import WorkingPrivacyRepository
from .service import PrivacyService
from .working_owner import owner_for


def permitted(repository: WorkingPrivacyRepository, actor: Actor, purpose: Purpose) -> bool:
    if not isinstance(repository, WorkingPrivacyRepository):
        return False
    try:
        return _permitted(PrivacyService(repository), actor, purpose)
    except PrivacyError:
        return False


def _permitted(service, actor, purpose):
    if purpose is Purpose.BROWSER_ANALYTICS:
        return service.allows_browser_analytics(actor)
    if purpose is Purpose.OFFLINE_CONVERSIONS:
        return service.allows_offline_conversions(actor)
    return False


async def allows_offline(policy: GatePolicy, user_id: int) -> bool:
    if policy.mode is GateMode.OFF:
        return True

    def check():
        stamp = owner.dispatch_stamp()
        actor = Actor.from_max(user_id)
        service = policy.service_for(actor)
        return stamp, service is not None and _permitted(service, actor, Purpose.OFFLINE_CONVERSIONS)

    owner = owner_for(policy.working_registry)
    if owner is None:
        return False
    try:
        stamp, allowed = await owner.run(check)
        return allowed and owner.can_dispatch(stamp)
    except PrivacyError:
        return False


@dataclass(frozen=True)
class OfflineConversion:
    """The only approved shape for the technical offline adapter."""

    user_id: int
    date_time: int
    yclid: str | None

    @classmethod
    def build(cls, *, user_id, stored_user_id, goal, date_time, yclid):
        if (type(user_id) is not int or not 0 < user_id < 2**63 or type(stored_user_id) is not int
                or user_id != stored_user_id or goal != 'bot_generation'
                or type(date_time) is not int or date_time <= 0):
            return None
        click_id = yclid if isinstance(yclid, str) and re.fullmatch(r'[0-9]{1,32}', yclid) else None
        return cls(user_id, date_time, click_id)

    def csv_rows(self):
        columns = ['Target', 'DateTime', 'UserId']
        values = ['bot_generation', self.date_time, str(self.user_id)]
        if self.yclid is not None:
            columns.append('Yclid')
            values.append(self.yclid)
        return columns, values
