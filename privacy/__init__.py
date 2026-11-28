"""Independent consent core for authenticated MAX and Web adapters."""

from .documents import DocumentRegistry
from .repository import PrivacyRepository
from .service import PrivacyService
from .settings import PrivacySettings

__all__ = ('DocumentRegistry', 'PrivacyRepository', 'PrivacyService', 'PrivacySettings')
