"""Opt-in settings for future runtime adapters. Reading settings has no side effects."""

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path

from .errors import InvalidPrivacyInput, RegistryUnavailable
from .models import Actor, Namespace, Subject
from .repository import PrivacyRepository


@dataclass(frozen=True)
class PrivacySettings:
    enabled: bool = False
    enforcement: bool = False
    registry: Path | None = None
    pilot_subject: Subject | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> 'PrivacySettings':
        env = os.environ if env is None else env
        path = env.get('PRIVACY_REGISTRY', '').strip()
        pilot = env.get('PRIVACY_PILOT_USER_ID', '').strip()
        pilot_subject = Subject(Namespace.MAX, pilot) if pilot else None
        return cls(
            _read_flag(env, 'PRIVACY_ENABLED'),
            _read_flag(env, 'PRIVACY_ENFORCEMENT'),
            Path(path) if path else None,
            pilot_subject,
        )

    def observes(self, actor: Actor) -> bool:
        return self.enabled and (self.pilot_subject is None or self.pilot_subject == actor.subject)

    def enforces(self, actor: Actor) -> bool:
        return self.enforcement and self.observes(actor)

    def open_registry(self, *, web_roots: tuple[Path, ...] = ()) -> PrivacyRepository | None:
        if not self.enabled:
            return None
        if self.registry is None or not self.registry.is_absolute():
            raise RegistryUnavailable('An absolute privacy registry path is required.')
        return PrivacyRepository(self.registry, web_roots=web_roots)


def _read_flag(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name, 'false').strip().lower()
    if value not in {'true', 'false'}:
        raise InvalidPrivacyInput('Invalid privacy feature flag.')
    return value == 'true'
