"""Protocol failures independent of the payment provider and MAX runtime."""


class RegistryUnavailable(RuntimeError):
    """The configured authority is missing, untrusted, stale or locked."""
