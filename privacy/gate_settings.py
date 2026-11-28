"""Fail-closed, independently configured preview gates."""

from dataclasses import dataclass
from enum import StrEnum
import os
from pathlib import Path

from .activation_fence import FenceStatus, read_fence
from .errors import InvalidPrivacyInput
from .models import Actor
from .repository import WorkingPrivacyRepository
from .service import PrivacyService
from .settings import PrivacySettings
from .working_owner import lost_online_fence, owner_for


class GateMode(StrEnum):
    OFF = 'off'
    PILOT = 'pilot'
    HOLD = 'hold'


@dataclass(frozen=True)
class GatePolicy:
    mode: GateMode
    pilot: Actor | None = None
    working_registry: Path | None = None
    registry_identity: str | None = None

    @classmethod
    def from_env(cls, channel: str) -> 'GatePolicy':
        fence, identity = read_fence(channel.lower())
        if fence is FenceStatus.NEVER and lost_online_fence(channel.lower()):
            return cls(GateMode.HOLD)
        env = os.environ
        gate_mode = env.get('PRIVACY_GATE_MODE', 'off').strip().lower()
        requested = env.get(f'PRIVACY_{channel}_ENFORCEMENT', 'false').strip().lower()
        configured_channels = env.get('PRIVACY_GATE_CHANNELS', '').strip().lower()
        channels = {value.strip() for value in configured_channels.split(',')} if configured_channels else set()
        if (gate_mode not in {mode.value for mode in GateMode} or requested not in {'true', 'false'}
                or not channels <= {'marketing', 'analytics'}):
            return cls(GateMode.HOLD)
        if gate_mode == GateMode.HOLD or fence is FenceStatus.HOLD:
            return cls(GateMode.HOLD)
        selected = channel.lower() in channels
        if requested == 'false':
            return cls(GateMode.HOLD if selected or fence is FenceStatus.ARMED else GateMode.OFF)
        try:
            privacy = PrivacySettings.from_env(env)
            configured = env.get('PRIVACY_WORKING_REGISTRY', '').strip()
            if (fence is FenceStatus.ARMED and selected and gate_mode == GateMode.PILOT and privacy.enabled and not privacy.enforcement
                    and privacy.pilot_subject is not None and configured):
                registry = Path(configured)
                if registry.is_absolute() and (privacy.registry is None
                        or registry.resolve() != privacy.registry.resolve()):
                    return cls(GateMode.PILOT, Actor.from_max(int(privacy.pilot_subject.identifier)), registry, identity)
        except (InvalidPrivacyInput, OSError, RuntimeError):
            pass
        return cls(GateMode.HOLD)

    def repository_for(self, actor: Actor) -> WorkingPrivacyRepository | None:
        if self.mode is GateMode.PILOT and self.working_registry is not None and actor == self.pilot:
            owner = owner_for(self.working_registry)
            if owner is not None and owner.identity == self.registry_identity and owner.available():
                return owner.repository
        return None

    def service_for(self, actor: Actor) -> PrivacyService | None:
        repository = self.repository_for(actor)
        return PrivacyService(repository) if repository is not None else None
