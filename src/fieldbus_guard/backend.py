"""What a transport must provide. One backend = one device on one channel."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

# Raw content of an address, JSON-compatible: a tuple of words (Modbus), a present-value (BACnet: number, or "active" /
# "inactive"), or whatever the codec of the backend produces (channels with a private table).
Raw = Any


@dataclass(frozen=True)
class Target:
    """An address. ``space`` is a Modbus table, or "object" (BACnet), or "signal" (private table)."""

    channel: str
    space: str
    address: int | str
    count: int = 1
    priority: int | None = None      # BACnet: priority to read the slot of, and to write at

    def __str__(self) -> str:
        if self.channel != "modbus":
            return f"{self.channel} {self.address}" + (f" @{self.priority}" if self.priority else "")
        return f"modbus {self.space} {self.address}" + (f"-{self.address + self.count - 1}" if self.count > 1 else "")

    def as_json(self) -> dict[str, Any]:
        return {"channel": self.channel, "space": self.space, "address": self.address, "count": self.count,
                "priority": self.priority}


@dataclass(frozen=True)
class Reading:
    """``value``: what the device uses now. ``restore``: what to write to come back to this state.

    They only differ for a commandable BACnet object: ``value`` is the present-value, ``restore`` the content of the
    priority slot of the target, None when that slot is empty. ``overridden`` tells whether a stronger priority commands
    the object; None when the backend does not know, which is only a certainty when a filled slot differs from ``value``.
    """

    value: Raw
    restore: Raw
    overridden: bool | None = None

    @classmethod
    def of(cls, raw: Raw) -> Reading:
        return cls(raw, raw)


@dataclass(frozen=True)
class DeviceInfo:
    """What the device says about itself. None = this channel cannot tell; never guess."""

    software: str | None = None
    identity: str | None = None
    table_sha256: str | None = None      # fingerprint of the private table this backend uses


class Backend(Protocol):
    async def identify(self) -> DeviceInfo: ...

    async def read(self, targets: Sequence[Target]) -> Mapping[Target, Reading | None]:
        """Fresh values, never a cache.

        A target may span more words than one request carries: the backend splits it. A target that cannot be read is
        absent or None; a dead link raises BackendError.
        """

    async def write(self, target: Target, raw: Raw) -> None:
        """One attempt, no retry. ``raw`` None releases the priority (BACnet).

        A target too long for one request is split by the backend; if a part fails after another one was sent, the
        write may have been applied.

        Must not return, raise, or honour a cancellation while the request may still be sent. Raise
        ``BackendError(maybe_applied=False)`` only when the device certainly did not apply the write.
        """


@runtime_checkable
class ValueCodec(Protocol):
    """Provided by a backend whose addresses come from a private table, as attribute ``codec``."""

    def encode(self, point: Mapping[str, Any], access: Mapping[str, Any], value: Any) -> Raw: ...

    def decode(self, point: Mapping[str, Any], access: Mapping[str, Any], raw: Raw) -> Any: ...
