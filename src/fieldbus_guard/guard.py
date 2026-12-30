"""Prepare, show, confirm. Nothing is written without a token, and a token is used once."""
from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from .equipment import Equipment
from .errors import UnknownToken
from .executor import Batch, Executor, Result, preview_lines


@dataclass(frozen=True)
class Preview:
    """To be shown to the person who decides. ``token`` goes to ``confirm`` only after their explicit agreement."""

    token: str
    expires_in_s: int
    batch_id: str
    kind: str
    equipment: str
    identity: str
    summary: str
    changes: list[dict[str, Any]]
    warnings: list[str]
    consequences: list[str]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class _Pending:
    batch: Batch
    wall: float
    steady: float


class Guard:
    """``resolve(name)`` returns the equipment as currently declared: it is called again at confirmation, so that a
    profile or a site changed in between is noticed."""

    def __init__(self, executor: Executor, resolve: Callable[[str], Equipment], *, ttl_s: int = 600) -> None:
        self.executor, self.ttl_s = executor, ttl_s
        self._resolve = resolve
        self._pending: dict[str, _Pending] = {}

    # Two clocks: the steady one may stop while the machine sleeps, the wall clock may be set back.
    def _left(self, p: _Pending) -> float:
        return self.ttl_s - max(time.time() - p.wall, time.monotonic() - p.steady)

    def _peek(self, token: str) -> _Pending:
        p = self._pending.get(token)
        if p is None or self._left(p) <= 0:
            self._pending.pop(token, None)
            raise UnknownToken("unknown, expired or already used token: prepare again")
        return p

    def _take(self, token: str) -> None:
        self._peek(token)
        del self._pending[token]

    def _offer(self, eq: Equipment, batch: Batch) -> Preview:
        for t in [t for t, p in self._pending.items() if self._left(p) <= 0]:
            del self._pending[t]
        token = secrets.token_urlsafe(16)
        self._pending[token] = _Pending(batch, time.time(), time.monotonic())
        return Preview(token, self.ttl_s, batch.id, batch.kind, batch.equipment, batch.identity, batch.summary,
                       preview_lines(eq, batch), list(batch.warnings), list(batch.consequences))

    async def prepare_write(self, name: str, values: Mapping[str, Any]) -> Preview:
        eq = self._resolve(name)
        return self._offer(eq, await self.executor.plan_write(eq, values))

    async def prepare_command(self, name: str, command: str) -> Preview:
        eq = self._resolve(name)
        return self._offer(eq, await self.executor.plan_command(eq, command))

    async def prepare_block(self, name: str, block: str, content: Any) -> Preview:
        eq = self._resolve(name)
        return self._offer(eq, await self.executor.plan_block(eq, block, content))

    async def prepare_release(self, name: str, points: Iterable[str]) -> Preview:
        eq = self._resolve(name)
        return self._offer(eq, await self.executor.plan_release(eq, points))

    async def prepare_restore(self, name: str, batch_id: str) -> Preview:
        eq = self._resolve(name)
        return self._offer(eq, await self.executor.plan_restore(eq, batch_id))

    def pending(self) -> list[dict[str, Any]]:
        return [{"token": t, "kind": p.batch.kind, "equipment": p.batch.equipment, "summary": p.batch.summary,
                 "expires_in_s": int(self._left(p))} for t, p in self._pending.items() if self._left(p) > 0]

    def cancel(self, token: str) -> bool:
        """Always allowed, even when writing is disabled."""
        return self._pending.pop(token, None) is not None

    async def confirm(self, token: str) -> Result:
        """Executes the batch. The token survives a device that is busy; it does not survive any other refusal made
        once the lock is held."""
        batch = self._peek(token).batch
        return await self.executor.execute(self._resolve(batch.equipment), batch, claim=lambda: self._take(token))
