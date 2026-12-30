"""Journal of the batches: the intent before sending, the result after. One JSON object per line.

An intent without a result means the process died in between: its writes are undetermined.
"""
from __future__ import annotations

import fcntl
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UNDETERMINED = "undetermined"


@dataclass(frozen=True)
class Entry:
    id: str
    intent: dict[str, Any]
    status: str
    states: dict[int, str] = field(default_factory=dict)      # index of the change -> written | undetermined | not_written
    errors: tuple[str, ...] = ()

    def state(self, i: int) -> str:
        return self.states.get(i, UNDETERMINED)


def _sync(fd: int) -> None:
    """To the disk itself: on macOS, fsync alone leaves the data in the cache of the drive."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError:             # not every file system knows it
            pass
    os.fsync(fd)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Journal:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._listed = False            # is the file itself known to survive a power cut?

    def _append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, allow_nan=False).encode() + b"\n"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":       # a previous process died in the middle of a line
                line = b"\n" + line
            try:
                while line:
                    line = line[os.write(fd, line):]
                _sync(fd)
                if not self._listed:
                    self._sync_directory()
                    self._listed = True
            except BaseException:
                os.ftruncate(fd, size)      # what could not be made durable must not be found later
                raise
        finally:
            os.close(fd)

    def _sync_directory(self) -> None:
        d = os.open(self.path.parent, os.O_RDONLY)
        try:
            _sync(d)
        finally:
            os.close(d)

    def intent(self, record: dict[str, Any]) -> None:
        self._append({"record": "intent", "at": _now(), **record})

    def result(self, batch_id: str, status: str, states: dict[int, str], errors: list[str]) -> None:
        self._append({"record": "result", "at": _now(), "id": batch_id, "status": status,
                      "states": {str(i): s for i, s in states.items()}, "errors": errors})

    def read(self) -> tuple[list[Entry], int]:
        """Batches in order, and the number of unreadable lines, to be reported and not hidden."""
        try:
            lines = self.path.read_bytes().split(b"\n")
        except FileNotFoundError:
            return [], 0
        intents: dict[str, dict[str, Any]] = {}
        results: dict[str, dict[str, Any]] = {}
        bad = 0
        for line in filter(None, lines):
            try:
                r = json.loads(line)
                {"intent": intents, "result": results}[r["record"]].setdefault(r["id"], r)
            except (ValueError, KeyError, TypeError, RecursionError):
                bad += 1
        out = []
        for i, intent in intents.items():
            r = results.get(i)
            try:
                out.append(Entry(i, intent, r["status"], {int(k): str(v) for k, v in r["states"].items()}, tuple(r["errors"]))
                           if r else Entry(i, intent, UNDETERMINED))
            except (ValueError, KeyError, TypeError, AttributeError):
                bad += 1
                out.append(Entry(i, intent, UNDETERMINED))
        return out, bad

    def get(self, batch_id: str) -> Entry | None:
        return next((e for e in self.read()[0] if e.id == batch_id), None)
