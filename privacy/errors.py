class PrivacyError(Exception):
    """Errors have fixed messages suitable for an adapter's error mapping."""


class InvalidPrivacyInput(PrivacyError, ValueError):
    pass


class PrivacyAccessDenied(PrivacyError):
    pass


class RegistryUnavailable(PrivacyError):
    pass


class RegistryVersionError(RegistryUnavailable):
    pass


class DocumentConflict(PrivacyError):
    pass


class DocumentUnavailable(PrivacyError):
    pass


class IdempotencyConflict(PrivacyError):
    pass


class ChallengeUnavailable(PrivacyError):
    pass


class ChallengeExpired(ChallengeUnavailable):
    pass


class ChallengeLimit(PrivacyError):
    pass
