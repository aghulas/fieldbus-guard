"""Exceptions. Everything raised here means that nothing was sent to the device, except BackendError."""
from __future__ import annotations


class GuardError(Exception):
    """Base class."""


class InvalidDocument(GuardError, ValueError):
    """A profile or a site declaration that must not be loaded."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__(" ; ".join(problems))
        self.problems = problems


class Refused(GuardError):
    """The write was refused before anything was sent."""

    def __init__(self, reasons: list[str] | str) -> None:
        self.reasons = [reasons] if isinstance(reasons, str) else list(reasons)
        super().__init__(" ; ".join(self.reasons))


class WritesDisabled(Refused):
    """The application did not enable this kind of write on this channel."""


class DeviceBusy(Refused):
    """Another write holds the lock of this device. The token, if any, is still valid."""


class UnknownToken(Refused):
    """Unknown, expired or already used token."""


class EncodeError(GuardError, ValueError):
    """The value cannot be represented on this channel."""


class BackendError(GuardError):
    """Raised by a backend. ``maybe_applied`` is False only when the device certainly did not apply the write."""

    def __init__(self, message: str, *, maybe_applied: bool = True) -> None:
        super().__init__(message)
        self.maybe_applied = maybe_applied
