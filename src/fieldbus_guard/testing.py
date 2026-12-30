"""A simulated device, to test an application without any equipment. It can be told to fail like a real one."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

from .backend import DeviceInfo, Raw, Reading, Target
from .errors import BackendError


class SimulatedDevice:
    """One device, on Modbus and BACnet at once. ``fail[n]`` changes the n-th write (from 1):

    "refused": not applied, and known to be; "lost": applied, the answer is lost; "dropped": not applied, no answer;
    "ignored": accepted, without effect; "crash": applied, then an unexpected exception; "hang": waits for ``release``.
    """

    def __init__(self, *, software: str | None = "1.0", identity: str | None = None) -> None:
        self.words: dict[tuple[str, int], int] = {}
        self.objects: dict[str, Any] = {}                       # relinquish default
        self.slots: dict[tuple[str, int], Any] = {}             # BACnet priority array
        self.info = DeviceInfo(software, identity)
        self.fail: dict[int, str] = {}
        self.writes: list[tuple[Target, Raw]] = []              # what was attempted
        self.unreadable: set[Any] = set()                       # addresses
        self.down = False
        self.release, self.hanging = asyncio.Event(), asyncio.Event()

    def backend(self, channel: str = "modbus", link: Mapping[str, Any] | None = None, profile: Any = None) -> SimulatedDevice:
        """Usable as the ``connect`` argument of an equipment."""
        return self

    async def identify(self) -> DeviceInfo:
        if self.down:
            raise BackendError("no answer", maybe_applied=False)
        return self.info

    def _get(self, t: Target) -> Reading | None:
        if t.address in self.unreadable:
            return None
        if t.channel == "modbus":
            return Reading.of(tuple(self.words.get((t.space, t.address + i), 0) for i in range(t.count)))
        if t.address not in self.objects:
            return None
        active = sorted((p, v) for (o, p), v in self.slots.items() if o == t.address and v is not None)
        present = active[0][1] if active else self.objects[t.address]
        if not t.priority:
            return Reading.of(present)
        return Reading(present, self.slots.get((t.address, t.priority)), bool(active) and active[0][0] < t.priority)

    async def read(self, targets: Sequence[Target]) -> dict[Target, Reading | None]:
        if self.down:
            raise BackendError("no answer", maybe_applied=False)
        return {t: self._get(t) for t in targets}

    def apply(self, t: Target, raw: Raw) -> None:
        if t.channel == "modbus":
            for i, w in enumerate(raw):
                self.words[t.space, t.address + i] = w
        elif t.priority:
            self.slots[t.address, t.priority] = raw
        else:
            self.objects[t.address] = raw

    async def write(self, target: Target, raw: Raw) -> None:
        self.writes.append((target, raw))
        mode = self.fail.get(len(self.writes))
        if mode == "refused":
            raise BackendError("refused by the device", maybe_applied=False)
        if mode == "dropped":
            raise BackendError("no answer")
        if mode == "hang":
            self.hanging.set()
            await self.release.wait()
        if mode != "ignored":
            self.apply(target, raw)
        if mode == "lost":
            raise BackendError("no answer")
        if mode == "crash":
            raise RuntimeError("unexpected")
