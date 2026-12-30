from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fieldbus_guard import Equipment, Executor, Guard, Journal
from fieldbus_guard.testing import SimulatedDevice

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class Bench:
    """The demo extractor, its device and its guard. ``edit(profile, site)`` changes the documents."""

    def __init__(self, tmp: Path, **executor) -> None:
        self.tmp, self.device = tmp, SimulatedDevice(identity="DEMO-0001")
        self.profile = json.loads((EXAMPLES / "demo-extractor.json").read_text())
        self.site = json.loads((EXAMPLES / "demo-site.json").read_text())
        w = self.device.words
        w["holding", 10], w["holding", 20], w["holding", 21], w["input", 0] = 200, 2, 2, 180
        for a in (12, 14):                      # 1500.0 as a 32-bit float
            w["holding", a], w["holding", a + 1] = 0x44BB, 0x8000
        self.device.objects |= {"analog-value,10": 20.0, "multi-state-value,20": 3}
        self.enabled = True
        self.journal = Journal(tmp / "journal.jsonl")
        self.executor = Executor(self.journal, tmp / "locks", enabled=lambda c, k: self.enabled, **executor)
        self.guard = Guard(self.executor, self.resolve)

    def resolve(self, name: str) -> Equipment:
        data = json.dumps(self.profile).encode()
        d = self.site["equipment"]["demo"]
        d["profile"]["sha256"] = hashlib.sha256(data).hexdigest()
        return Equipment.load(name, data, json.dumps(self.site).encode(), self.device.backend)

    @property
    def demo(self) -> dict:
        return self.site["equipment"]["demo"]

    def over_bacnet(self) -> None:
        self.demo["channels"]["bacnet"] = {"host": "extractor.example.invalid", "device_instance": 7}
        self.demo["write"] = "bacnet"


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)
