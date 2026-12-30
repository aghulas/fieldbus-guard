"""Planning a batch, and executing it. No token here: see ``guard`` for the two-step confirmation.

Planning reads and never writes. Executing checks everything again under the lock of the device, on fresh values:

1. fingerprints, activation, lock;
2. identity, version and table of the device;
3. the whole batch and its conditions are read again; at the slightest difference nothing is written;
4. the intent is on disk before the first write; if it cannot be, nothing is written;
5. one attempt per write, stop at the first transport error, no automatic rollback;
6. everything sent is read back, and the result is logged.
"""
from __future__ import annotations

import asyncio
import json
import math
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .backend import DeviceInfo, Reading, Target
from .codecs import CORE_CODECS, Unknown, has_type, is_number, is_word, near, shown
from .equipment import Equipment
from .errors import BackendError, DeviceBusy, Refused, WritesDisabled
from .journal import Journal
from .lock import DeviceLock
from .profile import is_declared, why_refused

def _why(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}" if not isinstance(e, BackendError) and str(e) else str(e) or type(e).__name__


@contextmanager
def _nothing_written(what: str) -> Iterator[None]:
    """Before the first write, whatever goes wrong is a refusal: the caller must know that nothing was sent."""
    try:
        yield
    except Refused:
        raise
    except Exception as e:  # noqa: BLE001
        raise Refused(f"{what}, nothing was written: {_why(e)}") from e


State = Mapping[Target, Reading | None]
_WATCH = object()       # content to be left as it is, whatever it is


def _norm(raw: Any) -> Any:
    return tuple(raw) if isinstance(raw, list) else raw


def _same(a: Any, b: Any) -> bool:
    a, b = _norm(a), _norm(b)
    return type(a) is type(b) and a == b or is_number(a) and is_number(b) and a == b


@dataclass(frozen=True)
class Change:
    item: str                      # point or block
    target: Target
    after: Any                     # raw content to send; None releases a BACnet priority
    requested: Any = None          # displayable
    value: Any = None              # what the device will hold
    block: bool = False
    impulse: bool = False
    noop: bool = False             # already in place: watched like the others, not written
    before: Any = None             # raw content that restores the current state
    present: Any = None            # raw content in use
    before_value: Any = None
    overridden: bool = False       # a stronger BACnet priority commands the object: the write will have no effect yet

    @property
    def release(self) -> bool:
        return self.after is None


@dataclass(frozen=True)
class Batch:
    id: str
    kind: str
    equipment: str
    identity: str
    profile_id: str
    profile_version: str
    profile_sha256: str
    site_sha256: str
    summary: str
    changes: tuple[Change, ...]
    warnings: tuple[str, ...] = ()
    consequences: tuple[str, ...] = ()
    restores: str | None = None

    @property
    def writes(self) -> tuple[Change, ...]:
        return tuple(c for c in self.changes if not c.noop)


@dataclass(frozen=True)
class Outcome:
    item: str
    target: str
    state: str                     # written | undetermined | not_written
    verified: bool | None          # None: not verifiable, or not read back
    note: str = ""


@dataclass(frozen=True)
class Result:
    """``status``:

    written: everything accepted, and read back when it can be; unverified: accepted, but the read back failed;
    contradicted: at least one was accepted, but the device shows something else; partial: only the first writes were made;
    failed: nothing was applied; undetermined: at least one write may have been applied. Read the device again before
    any other write.
    """

    batch_id: str
    status: str
    outcomes: tuple[Outcome, ...]
    errors: tuple[str, ...] = ()
    logged: bool = True


@dataclass
class _Check:
    refusals: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _never(_channel: str, _kind: str) -> bool:
    return False


class Executor:
    """``enabled(channel, kind)`` opens writing, kind being write, command, block, release or restore; closed by
    default. The library reads no environment variable.

    ``backup_age_h`` and ``in_agreed_window`` answer the conditions of the same name; without them, those conditions
    are not fulfilled. ``lock_dir`` must be shared by every application that writes to the same devices.
    """

    def __init__(self, journal: Journal, lock_dir: Path, *, enabled: Callable[[str, str], bool] = _never,
                 backup_age_h: Callable[[Equipment], float | None] | None = None,
                 in_agreed_window: Callable[[Equipment], bool] | None = None, language: str = "en") -> None:
        self.journal, self.lock_dir, self.language = journal, Path(lock_dir), language
        self._enabled, self._backup_age, self._window = enabled, backup_age_h, in_agreed_window
        self._running: set[asyncio.Task[Any]] = set()

    # --- planning -----------------------------------------------------------------------------------------------------

    async def plan_write(self, eq: Equipment, values: Mapping[str, Any], *, kind: str = "write", summary: str = "") -> Batch:
        refusals, wanted = [], []
        for pid, v in values.items():
            if why := self._closed(eq, pid):
                refusals.append(f"{pid}: {why}")
                continue
            try:
                wanted.append(self._point_change(eq, pid, v))
            except Refused as e:
                refusals += e.reasons
        if refusals:
            raise Refused(refusals)
        return await self._plan(eq, kind, wanted, summary or f"write {', '.join(values)}")

    async def plan_command(self, eq: Equipment, name: str) -> Batch:
        commands = eq.profile.get("commands", {})
        if name not in commands:
            raise Refused(f"unknown command {name!r}")
        c = commands[name]
        b = await self.plan_write(eq, c["set"], kind="command", summary=self._text(c["label"]))
        return replace(b, consequences=(*b.consequences, c["consequence"])) if "consequence" in c else b

    async def plan_block(self, eq: Equipment, block: str, content: Any) -> Batch:
        """Weekly schedule or periods, in the form documented by the codec."""
        if block not in eq.rights.blocks:
            raise Refused(f"{block}: {eq.rights.closed.get(block, 'not a writable block')}")
        b = eq.profile["blocks"][block]
        codec, q = eq.codecs[b["codec"]], b["params"]
        try:
            wanted = [Change(block, Target("modbus", "holding", q["base"] + o, len(run)), run, block=True)
                      for o, run in sorted(codec.encode(q, content).items())]
        except Exception as e:  # noqa: BLE001 - the codec may come from elsewhere
            raise Refused(f"{block}: {e or type(e).__name__}") from None
        wanted = [replace(c, value=v, requested=v) for c in wanted for v in [self._value(eq, c, c.after)]]
        return await self._plan(eq, "block", wanted, f"replace {self._text(b['label'])}")

    async def plan_release(self, eq: Equipment, ids: Iterable[str]) -> Batch:
        """Give the hand back: empties the BACnet priority slot used by this profile."""
        wanted = []
        for pid in dict.fromkeys(ids):
            if why := self._closed(eq, pid) or self._not_releasable(eq, pid):
                raise Refused(f"{pid}: {why}")
            wanted.append(Change(pid, eq.target(pid, "bacnet", for_write=True), None))
        return await self._plan(eq, "release", wanted, f"release {', '.join(c.item for c in wanted)}")

    async def plan_restore(self, eq: Equipment, batch_id: str) -> Batch:
        """The whole batch or nothing, through the same rights, bounds and conditions as any write."""
        entry = self.journal.get(batch_id)
        if entry is None:
            raise Refused(f"batch {batch_id!r} is not in the journal")
        refusals: list[str] = []
        wanted: list[Change] = []
        expected: dict[Target, Any] = {}
        watched: list[str] = []         # part of the batch, never written: linked points are judged with them
        try:
            if entry.intent["identity"].casefold() != (eq.identity or "").casefold():
                raise Refused("this batch was written to another device")
            for i, c in enumerate(entry.intent["changes"]):
                if entry.state(i) == "not_written":
                    watched += [] if c["block"] or c["impulse"] else [c["item"]]
                    continue
                try:
                    change = self._restoring(eq, c)
                except Refused as e:
                    refusals += e.reasons
                else:
                    wanted.append(change)
                    expected[change.target] = _norm(c["after"])
            watched += entry.intent["unchanged"]
            linked = [set(k["points"]) for k in eq.profile.get("linked", []) if {c.item for c in wanted} & set(k["points"])]
            watched = [pid for pid in watched if any(pid in points for points in linked)]
            if wanted:
                wanted += [Change(pid, eq.target(pid, eq.rights.writes[pid]["channel"], for_write=True), _WATCH)
                           for pid in dict.fromkeys(watched) if pid in eq.rights.writes]
        except (KeyError, TypeError, AttributeError, ValueError):
            raise Refused(f"the journal entry of batch {batch_id!r} is damaged") from None
        if refusals:
            raise Refused(["the batch is restored as a whole or not at all", *refusals])
        batch = await self._plan(eq, "restore", wanted, f"restore batch {batch_id}", restores=batch_id)
        moved = [f"{c.item} was changed again since that batch" for c in batch.writes
                 if not _same(c.before, expected[c.target]) and not self._rounded(eq, c, expected[c.target])]
        return replace(batch, warnings=(*moved, *batch.warnings))

    def _rounded(self, eq: Equipment, c: Change, sent: Any) -> bool:
        """Is what we find what we sent, as rounded by the device within the tolerance of the profile?"""
        if c.block or c.before is None or sent is None:
            return False
        a, b = self._value(eq, c, c.before), self._value(eq, c, sent)
        tolerance = eq.rights.writes[c.item].get("verify", {}).get("tolerance", 0)
        return is_number(a) and is_number(b) and abs(a - b) <= tolerance

    def _restoring(self, eq: Equipment, c: Mapping[str, Any]) -> Change:
        item, raw = c["item"], _norm(c["before"])
        if c["block"]:
            b = eq.profile.get("blocks", {}).get(item, {})
            if item not in eq.rights.blocks or not b.get("restorable"):
                raise Refused(f"{item}: {eq.rights.closed.get(item, 'not restorable')}")
            if not isinstance(raw, tuple) or not all(map(is_word, raw)):
                raise Refused(f"{item}: the previous content has no meaning for the profile")
            codec, q = eq.codecs[b["codec"]], b["params"]
            t, offset = Target(**c["target"]), c["target"]["address"] - q["base"]
            if t != Target("modbus", "holding", q["base"] + offset, len(raw)) or not 0 <= offset <= codec.length(q) - len(raw):
                raise Refused(f"{item}: the logged address is not in the zone of the block")
            change = Change(item, t, raw, block=True)
            value = self._value(eq, change, raw)
            if why := self._bad_block(eq, change):
                raise Refused(f"{item}: the previous content cannot be written: {why}")
            return replace(change, requested=value, value=value)
        if why := self._closed(eq, item):
            raise Refused(f"{item}: {why}")
        right = eq.rights.writes[item]
        t = eq.target(item, right["channel"], for_write=True)
        if not right["restorable"]:
            raise Refused(f"{item}: not restorable")
        if t != Target(**c["target"]):
            raise Refused(f"{item}: the batch was written elsewhere ({Target(**c['target'])}, now {t})")
        if raw is None:
            if why := self._not_releasable(eq, item):
                raise Refused(f"{item}: {why}")
            return Change(item, t, None)
        value = eq.decode(item, right["channel"], raw)
        if value is None or isinstance(value, Unknown):
            raise Refused(f"{item}: the previous content has no meaning for the profile")
        change = self._point_change(eq, item, value)
        if not _same(change.after, raw):
            raise Refused(f"{item}: the previous content cannot be written back exactly")
        return change

    def _closed(self, eq: Equipment, pid: str) -> str | None:
        if pid in eq.rights.writes:
            return None
        f = eq.profile["forbidden"].get(pid, {})
        return eq.rights.closed.get(pid) or (f"forbidden: {f['reason']}" if f and "values" not in f else "not on the whitelist")

    def _not_releasable(self, eq: Equipment, pid: str) -> str | None:
        w = eq.rights.writes[pid]
        if w["channel"] != "bacnet" or not w.get("releasable"):
            return "releasing is not allowed"
        return None if eq.target(pid, "bacnet", for_write=True).priority else "the profile sets no BACnet priority"

    def _point_change(self, eq: Equipment, pid: str, v: Any) -> Change:
        p, right = eq.profile["points"][pid], eq.rights.writes[pid]
        channel = right["channel"]
        codec = eq.codec(channel)
        try:
            if why := why_refused(p, right, eq.profile["forbidden"].get(pid), v, channel, codec):
                raise Refused(f"{pid}: {why}")
            raw = _norm(codec.encode(p, p["access"][channel], v))
            value = codec.decode(p, p["access"][channel], raw)
        except Refused:
            raise
        except Exception as e:  # noqa: BLE001 - the codec may come from elsewhere
            raise Refused(f"{pid}: cannot be encoded ({e})") from None
        if raw is None:
            raise Refused(f"{pid}: the codec produced nothing to write")
        return Change(pid, eq.target(pid, channel, for_write=True), raw, requested=v,
                      value=value, impulse=bool(right.get("impulse")))

    async def _plan(self, eq: Equipment, kind: str, wanted: list[Change], summary: str, restores: str | None = None) -> Batch:
        with _nothing_written("the batch cannot be prepared"):
            return await self._prepare(eq, kind, wanted, summary, restores)

    async def _prepare(self, eq: Equipment, kind: str, wanted: list[Change], summary: str, restores: str | None) -> Batch:
        if not wanted:
            raise Refused("nothing to write")
        if eq.identity is None:
            raise Refused("the site declares no identity for this device")
        self._require_enabled(kind, wanted)
        with _nothing_written("the device cannot be read"):
            notes = await self._identify(eq, wanted)
            state = await self._look(eq, wanted)
        changes = []
        for c in wanted:
            if c.impulse:
                changes.append(c)
                continue
            r = state.get(c.target)
            if r is None:
                raise Refused(f"{c.item}: the value in place cannot be read ({c.target})")
            if c.after is _WATCH:
                v = self._value(eq, c, r.restore)
                changes.append(replace(c, after=_norm(r.restore), value=None if isinstance(v, Unknown) else v, before=_norm(r.restore),
                                       present=_norm(r.value), before_value=self._value(eq, c, r.value), noop=True,
                                       overridden=self._overridden(c, r)))
                continue
            noop = _same(r.restore, c.after) if not c.release else r.restore is None
            if noop:
                in_use = self._value(eq, c, r.value)
                notes.append(f"{c.item}: nothing to release" if c.release else
                             f"{c.item} already holds this value, it is not written" if _same(r.value, c.after) else
                             f"{c.item}: already commanded, but "
                             f"{'overridden by a higher priority' if self._overridden(c, r) else 'the device shows another value'}; in use: "
                             f"{shown(eq.profile['points'][c.item], in_use)}")
            overridden = self._overridden(c, r)
            if overridden and not noop:
                notes.append(f"{c.item}: overridden by a higher priority, this will have no effect until that one is released")
            changes.append(replace(c, before=_norm(r.restore), present=_norm(r.value), noop=noop, overridden=overridden,
                                   before_value=self._value(eq, c, r.value)))
        if all(c.noop for c in changes):
            raise Refused(["nothing to change", *notes])
        check = self._evaluate(eq, changes, state)
        if check.refusals:
            raise Refused(check.refusals)
        notes += self._no_way_back(eq, changes, state)
        texts = eq.profile.get("consequences", {})
        families = dict.fromkeys(c.item if c.block else eq.rights.writes[c.item]["family"] for c in changes if not c.noop)
        batch = Batch(uuid.uuid4().hex, kind, eq.name, eq.identity, eq.profile["id"], eq.profile["version"], eq.sha256,
                      eq.site_sha256, summary, tuple(self._ordered(eq, changes, state)), (*notes, *check.warnings),
                      tuple(texts[f] for f in families if f in texts), restores)
        self._require_sound(eq, batch)          # nobody is asked to agree to what could not be confirmed
        try:
            json.dumps(self._record(batch), allow_nan=False)
        except (TypeError, ValueError, RecursionError) as e:
            raise Refused(f"this batch could not be logged: {e}") from None
        return batch

    @staticmethod
    def _overridden(c: Change, r: Reading) -> bool:
        return c.target.priority is not None and (
            r.overridden is True or r.overridden is None and r.restore is not None and not _same(r.restore, r.value))

    def _no_way_back(self, eq: Equipment, changes: list[Change], state: State) -> list[str]:
        """Would the reverse batch be refused, whatever happens next? Better known before agreeing."""
        back, reasons = [], []
        for c in (c for c in changes if not c.noop):
            if c.impulse:
                reasons.append(f"{c.item}: an impulse is not restored")
                continue
            try:
                back.append(replace(self._restoring(eq, self._entry(c)), overridden=c.overridden, present=c.present))
            except Refused as e:
                reasons += e.reasons
        check = _Check()
        if not reasons:
            self._links(eq, [*back, *(c for c in changes if c.noop)], state, check)
        return [f"this batch cannot be restored afterwards: {x}" for x in [*reasons, *check.refusals]]

    # --- checks shared by planning and execution ----------------------------------------------------------------------

    def _text(self, localized: Mapping[str, str]) -> str:
        return localized.get(self.language) or localized.get("en") or next(iter(localized.values()))

    def _value(self, eq: Equipment, c: Change, raw: Any) -> Any:
        if c.block:
            b = eq.profile["blocks"][c.item]
            if not isinstance(raw, (tuple, list)) or len(raw) != c.target.count or not all(map(is_word, raw)):
                return Unknown(raw)
            try:
                return eq.codecs[b["codec"]].decode(b["params"], c.target.address - b["params"]["base"], raw)
            except Exception:  # noqa: BLE001 - the codec may come from elsewhere
                return Unknown(raw)
        return eq.decode(c.item, c.target.channel, raw)

    def _bad_block(self, eq: Equipment, c: Change) -> str | None:
        """Content the codec would refuse to write is not written either when it comes from the journal."""
        b, value = eq.profile["blocks"][c.item], self._value(eq, c, c.after)
        if isinstance(value, Unknown):
            return "it has no meaning for the profile"
        try:
            eq.codecs[b["codec"]].encode(b["params"], value)
        except Exception as e:  # noqa: BLE001 - the codec may come from elsewhere
            return str(e) or type(e).__name__
        return None

    def _require_enabled(self, kind: str, changes: Iterable[Change]) -> None:
        for channel in dict.fromkeys(c.target.channel for c in changes):
            if self._enabled(channel, kind) is not True:
                raise WritesDisabled(f"writing ({kind}) over {channel} is not enabled in this application")

    async def _identify(self, eq: Equipment, changes: Iterable[Change]) -> list[str]:
        """Refuses another device, another software version or another private table, on every channel used, the ones
        that only serve to read a condition included. Returns what stays unproven."""
        changes = list(changes)
        channels = sorted({c.target.channel for c in changes} | {t.channel for t in self._targets(eq, changes)})
        infos: dict[str, DeviceInfo] = {c: await eq.backend(c).identify() for c in channels}
        pb = [f"{c}: this device is {i.identity!r}, the site declares {eq.identity!r}" for c, i in infos.items()
              if i.identity is not None and i.identity.strip().casefold() != eq.identity.casefold()]
        versions = {i.software for i in infos.values() if i.software is not None}
        if "software" in eq.profile:
            if not versions:
                pb.append("the software version of the device cannot be read")
            pb += [f"software version {v!r} is not covered by the profile" for v in sorted(versions - set(eq.profile["software"]))]
        for c in (c for c in channels if c not in CORE_CODECS):
            if infos[c].table_sha256 is None or infos[c].table_sha256 != eq.declaration["channels"][c].get("table_sha256"):
                pb.append(f"{c}: the private table is not the one the site declares")
            if versions - {eq.profile["channels"][c]["table"]["software"]}:
                pb.append(f"{c}: the private table was made for another software version")
        if pb:
            raise Refused(pb)
        notes = [f"{c}: the device does not say who it is, its identity is the one declared by the site"
                 for c, i in infos.items() if i.identity is None]
        return notes + [f"{c}: the device does not say its software version" for c, i in infos.items()
                        if i.software is None and "software" in eq.profile]

    def _conditions(self, eq: Equipment, changes: Iterable[Change]) -> set[str]:
        """Points to look at besides the ones being written."""
        items = {c.item for c in changes if not c.block}
        out: set[str] = set()
        for pid in items:
            w = eq.rights.writes[pid]
            out |= {q["point"] for q in [*w.get("requires", []), *(x["when"] for x in w.get("warns", []) if "when" in x)] if "point" in q}
        for link in eq.profile.get("linked", []):
            if items & set(link["points"]):
                out |= set(link["points"])
        return out

    def _targets(self, eq: Equipment, changes: Iterable[Change]) -> set[Target]:
        changes = list(changes)
        targets = {c.target for c in changes if not c.impulse}
        for pid in self._conditions(eq, changes):
            if channel := eq.observed_on(pid):
                targets.add(eq.target(pid, channel))
        return targets

    async def _look(self, eq: Equipment, changes: list[Change]) -> dict[Target, Reading | None]:
        targets = self._targets(eq, changes)
        state: dict[Target, Reading | None] = {}
        for channel in sorted({t.channel for t in targets}):
            wanted = sorted((t for t in targets if t.channel == channel), key=str)
            got = await eq.backend(channel).read(wanted)
            state |= {t: got.get(t) for t in wanted}
        return state

    @staticmethod
    def _after(eq: Equipment, changes: Iterable[Change], judged: Change | None = None, *, freed: bool = False) -> dict[str, Any]:
        """Values once the batch is written; None for what cannot be foreseen (release, block, name on another channel).

        An overridden point keeps the value in use; ``freed``: what it becomes when the stronger priority is released.
        ``judged`` and its other names are left out: a condition of a point on itself is about its current value.
        """
        out: dict[str, Any] = {}
        for c in changes:
            if c.noop and not (freed and c.overridden and not c.release):
                continue
            if judged is None or c.item != judged.item:
                out |= dict.fromkeys(eq.touches[c.item])
                if c.block or c.release:
                    continue
                channel = c.target.channel
                for pid in eq.touches[c.item]:
                    if channel in eq.profile["points"][pid]["access"] and eq.target(pid, channel, for_write=True) == c.target:
                        v = eq.decode(pid, channel, c.present if c.overridden and not freed else c.after)
                        out[pid] = None if isinstance(v, Unknown) else v
        return out

    def _outcomes(self, eq: Equipment, changes: list[Change], judged: Change | None = None) -> list[dict[str, Any]]:
        """Every state the batch leads to: now, and once stronger priorities are released if there are any."""
        return [self._after(eq, changes, judged, freed=f) for f in ((False, True) if any(c.overridden for c in changes) else (False,))]

    @staticmethod
    def _near(eq: Equipment, pid: str, v: Any, declared: Any) -> bool:
        """Is this the declared value, as a 32-bit float or as one of the channels of the point holds it?"""
        if near(v, [declared]):
            return True
        channels = {eq.observed_on(pid), eq.rights.writes.get(pid, {}).get("channel")} - {None}
        return any(is_declared(eq.profile["points"][pid], c, eq.codec(c), v, declared) for c in channels)

    def _increasing(self, eq: Equipment, points: list[str], values: list[Any]) -> bool:
        return all(a <= b or self._near(eq, p, a, b) or self._near(eq, q, b, a)
                   for p, q, a, b in zip(points, points[1:], values, values[1:]))

    def _observed(self, eq: Equipment, pid: str, state: State, after: Mapping[str, Any] | None = None) -> Any:
        """Value of a point, now or once the batch is written; None when unreadable or absent."""
        if after and pid in after:
            return after[pid]
        channel = eq.observed_on(pid)
        r = state.get(eq.target(pid, channel)) if channel else None
        v = eq.decode(pid, channel, r.value) if r is not None else None
        return None if isinstance(v, Unknown) else v

    def _holds(self, eq: Equipment, q: Mapping[str, Any], state: State, after: Mapping[str, Any] | None = None) -> bool:
        if "wiring" in q:
            return eq.declaration.get("wiring", {}).get(q["wiring"]) == q["is"]
        if "backup_max_age_h" in q:
            age = self._backup_age(eq) if self._backup_age else None
            return is_number(age) and 0 <= age <= q["backup_max_age_h"]
        if "agreed_window" in q:
            return self._window is not None and self._window(eq) is True
        v = self._observed(eq, q["point"], state, after)
        if v is None:
            return False
        if "flags_off" in q:
            return isinstance(v, dict) and all(v.get(f) is False for f in q["flags_off"])
        if "in" in q:
            return any(self._near(eq, q["point"], v, x) for x in q["in"])
        if "min" in q or "max" in q:
            return is_number(v) and (q.get("min", -math.inf) <= v <= q.get("max", math.inf)
                                     or any(self._near(eq, q["point"], v, q[k]) for k in ("min", "max") if k in q))
        return False            # a condition this version does not know is not fulfilled

    @staticmethod
    def _condition_text(q: Mapping[str, Any]) -> str:
        what = q.get("point") or next(iter(q))
        return f"condition not fulfilled or not readable: {what} " + ", ".join(f"{k} {v}" for k, v in q.items() if v is not what)

    def _evaluate(self, eq: Equipment, changes: Iterable[Change], state: State) -> _Check:
        out, changes = _Check(), list(changes)
        for c in changes:
            if c.block or c.noop:
                continue
            p, w = eq.profile["points"][c.item], eq.rights.writes[c.item]
            outcomes = [None, *self._outcomes(eq, changes, c)]
            if c.release:
                out.warnings.append(f"{c.item}: once released, its value is no longer known nor bounded")
            if not c.release and (why := why_refused(p, w, eq.profile["forbidden"].get(c.item), c.value, c.target.channel,
                                                     eq.codec(c.target.channel))):
                out.refusals.append(f"{c.item}: {why}")
            out.refusals += [f"{c.item}: {self._condition_text(q)}" for q in w.get("requires", [])
                             if not all(self._holds(eq, q, state, after) for after in outcomes)]
            if w.get("check_current") and not c.impulse and (
                    not has_type(p, c.before_value) or why_refused(
                        {**p, "secret": False}, w, None, c.before_value, c.target.channel, eq.codec(c.target.channel))):
                out.refusals.append(f"{c.item}: the value in place is unreadable or out of bounds, the address may be wrong")
            for x in w.get("warns", []):
                if "value" in x and (c.release or not any(self._near(eq, c.item, v, x["value"]) for v in (c.value, c.requested))):
                    continue
                text = f"{c.item}: {self._text(x['message'])}"
                if "when" not in x or any(self._holds(eq, x["when"], state, after) for after in outcomes):
                    out.warnings.append(text)
                elif "point" in x["when"] and None in [
                        self._observed(eq, x["when"]["point"], state, after) for after in outcomes]:
                    out.warnings.append(f"{text} (condition not readable)")
        self._links(eq, changes, state, out)
        return out

    def _links(self, eq: Equipment, changes: list[Change], state: State, out: _Check) -> None:
        outcomes = self._outcomes(eq, changes)
        for link in eq.profile.get("linked", []):
            cited = [p for p in link["points"] if any(c.item == p and not c.noop for c in changes)]
            if not cited:
                continue
            into = out.refusals if link["effect"] == "refuse" else out.warnings
            names = ", ".join(link["points"])
            if link["rule"] == "together":
                left = [p for p in link["points"] if not any(c.item == p for c in changes)]
                if left:
                    into.append(f"{names} are to be changed together: {', '.join(left)} left out")
            else:
                for after in outcomes:
                    values = [self._observed(eq, p, state, after) for p in link["points"]]
                    if any(v is None for v in values):
                        into.append(f"{names} must be in increasing order: one of them is not known")
                    elif not self._increasing(eq, link["points"], values):
                        into.append(f"{names} must be in increasing order")
                    else:
                        continue
                    break

    def _ordered(self, eq: Equipment, changes: list[Change], state: State) -> list[Change]:
        """Order of the writes such that ordered points stay in order at every step, when that is possible."""
        chains = [link["points"] for link in eq.profile.get("linked", []) if link["rule"] == "ordered"]
        now = {p: self._observed(eq, p, state) for ch in chains for p in ch}

        def keeps(c: Change) -> bool:
            after = {**now, c.item: c.value}
            for ch in (ch for ch in chains if c.item in ch):
                known = [p for p in ch if after[p] is not None]
                if not self._increasing(eq, known, [after[p] for p in known]):
                    return False
            return True

        left, out = list(changes), []
        while left:
            c = next((c for c in left if c.block or c.release or keeps(c)), left[0])
            left.remove(c)
            out.append(c)
            if c.item in now and not c.release:
                now[c.item] = c.value
        return out

    # --- execution ----------------------------------------------------------------------------------------------------

    async def execute(self, eq: Equipment, batch: Batch, *, claim: Callable[[], None] = lambda: None) -> Result:
        """``claim`` runs once the lock is held, before anything else: that is where a token is consumed.

        If the caller is cancelled, no further write starts, the one in progress is waited for in the background, the
        result is logged, and only then is the lock released.
        """
        if (batch.equipment, batch.profile_sha256, batch.site_sha256) != (eq.name, eq.sha256, eq.site_sha256) \
                or batch.identity != eq.identity:
            raise Refused("the profile, the site declaration or the device changed since the preparation")
        self._require_enabled(batch.kind, batch.writes)
        lock = DeviceLock(self.lock_dir, batch.identity)
        with _nothing_written("the lock of the device cannot be taken"):
            acquired = lock.acquire()
        if not acquired:
            raise DeviceBusy("another write is in progress on this device; try again later")
        stop = asyncio.Event()
        try:
            claim()
            task = asyncio.get_running_loop().create_task(self._locked(eq, batch, stop, lock))
        except BaseException:
            lock.release()
            raise
        self._running.add(task)
        task.add_done_callback(lambda t: (self._running.discard(t), lock.release(), t.cancelled() or t.exception()))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            raise

    async def _locked(self, eq: Equipment, batch: Batch, stop: asyncio.Event, lock: DeviceLock) -> Result:
        try:
            with _nothing_written("the batch cannot be checked"):
                await self._check_again(eq, batch, stop)
            return await self._send(eq, batch, stop)
        finally:
            lock.release()

    async def _check_again(self, eq: Equipment, batch: Batch, stop: asyncio.Event) -> None:
        """Everything that must be true for the first write to start; ends with the intent on disk."""
        self._require_sound(eq, batch)
        with _nothing_written("the device cannot be read"):
            notes = await self._identify(eq, batch.changes)
            state = await self._look(eq, list(batch.changes))
        moved = []
        for c in batch.changes:
            r = None if c.impulse else state.get(c.target)
            if not c.impulse and (r is None or not _same(r.restore, c.before) or not _same(r.value, c.present)
                                  or self._overridden(c, r) != c.overridden):
                moved.append(f"{c.item} changed since the preparation, or cannot be read any more")
        check = self._evaluate(eq, batch.changes, state)
        if moved or check.refusals:
            raise Refused(["nothing was written", *moved, *check.refusals])
        if new := [w for w in (*notes, *check.warnings) if w not in batch.warnings]:
            raise Refused(["nothing was written, the preview did not say this", *new])
        self._require_enabled(batch.kind, batch.writes)
        if stop.is_set():
            raise Refused("cancelled, nothing was written")
        with _nothing_written("the journal cannot be written"):
            if self.journal.get(batch.id) is not None:
                raise Refused("this batch was already executed")
            self.journal.intent(self._record(batch))

    def _require_sound(self, eq: Equipment, batch: Batch) -> None:
        if unsound := [c.item for c in batch.writes if not self._sound(eq, c)]:
            raise Refused(f"not a write this equipment allows: {', '.join(unsound)}")

    def _sound(self, eq: Equipment, c: Change) -> bool:
        """Is this change one that planning could have produced? A batch may come from the caller's own code."""
        if c.block:
            b = eq.profile.get("blocks", {}).get(c.item)
            if b is None or c.item not in eq.rights.blocks or not isinstance(c.after, tuple):
                return False
            base, size, n = b["params"]["base"], eq.codecs[b["codec"]].length(b["params"]), len(c.after)
            return c.target == Target("modbus", "holding", c.target.address, n) and base <= c.target.address <= base + size - n \
                and self._bad_block(eq, c) is None
        right = eq.rights.writes.get(c.item)
        if right is None or c.target != eq.target(c.item, right["channel"], for_write=True) or c.impulse != bool(right.get("impulse")):
            return False
        if c.release:
            return self._not_releasable(eq, c.item) is None
        return _same(eq.decode(c.item, right["channel"], c.after), c.value)

    @staticmethod
    def _record(batch: Batch) -> dict[str, Any]:
        return {"id": batch.id, "kind": batch.kind, "equipment": batch.equipment, "identity": batch.identity,
                "profile": {"id": batch.profile_id, "version": batch.profile_version, "sha256": batch.profile_sha256},
                "summary": batch.summary, "warnings": list(batch.warnings), "restores": batch.restores,
                "unchanged": [c.item for c in batch.changes if c.noop and not c.block],
                "changes": [Executor._entry(c) for c in batch.writes]}

    @staticmethod
    def _entry(c: Change) -> dict[str, Any]:
        return {"item": c.item, "target": c.target.as_json(), "block": c.block, "impulse": c.impulse,
                "before": c.before, "after": c.after,
                "before_value": str(c.before_value) if isinstance(c.before_value, Unknown) else c.before_value,
                "after_value": c.value}

    async def _send(self, eq: Equipment, batch: Batch, stop: asyncio.Event) -> Result:
        changes = batch.writes
        states = {i: "not_written" for i in range(len(changes))}
        verified: dict[int, bool | None] = {}
        notes: dict[int, str] = {}
        unverifiable = {i for i, c in enumerate(changes) if c.impulse or not c.block and
                        "impossible" in eq.rights.writes[c.item].get("verify", {})}
        errors: list[str] = []
        logged = False

        def log() -> None:
            nonlocal logged
            try:
                self.journal.result(batch.id, self._status(states, verified, unverifiable), states, errors)
                logged = True
            except Exception as e:  # noqa: BLE001
                errors.append(f"the result could not be logged ({e}); the batch will show as undetermined")

        try:
            for i, c in enumerate(changes):
                if stop.is_set():
                    errors.append("interrupted by the caller")
                    break
                states[i] = "undetermined"
                try:
                    await eq.backend(c.target.channel).write(c.target, c.after)
                    states[i] = "written"
                except Exception as e:  # noqa: BLE001 - whatever a transport raises, the write may have been applied
                    if isinstance(e, BackendError) and not e.maybe_applied:
                        states[i] = "not_written"
                    errors.append(f"{c.item}: {_why(e)}")
                    break
            await self._read_back(eq, changes, states, verified, notes, errors)
        except BaseException:
            errors.append("the process was stopped during the batch")
            log()
            raise
        log()
        return Result(batch.id, self._status(states, verified, unverifiable), tuple(
            Outcome(c.item, str(c.target), states[i], verified.get(i), notes.get(i, "")) for i, c in enumerate(changes)),
            tuple(errors), logged)

    async def _read_back(self, eq: Equipment, changes: tuple[Change, ...], states: dict[int, str], verified: dict[int, bool | None],
                         notes: dict[int, str], errors: list[str]) -> None:
        todo: dict[int, Mapping[str, Any]] = {}
        for i, c in enumerate(changes):
            rule = {} if c.block else eq.rights.writes[c.item].get("verify", {})
            if states[i] == "not_written":
                continue
            if c.impulse or "impossible" in rule:
                verified[i], notes[i] = None, f"not verifiable: {rule.get('impossible', 'impulse')}"
            else:
                todo[i] = rule
        if not todo:
            return
        if delay := max(r.get("delay_s", 0) for r in todo.values()):
            await asyncio.sleep(delay)
        for channel in dict.fromkeys(changes[i].target.channel for i in todo):
            mine = {i: r for i, r in todo.items() if changes[i].target.channel == channel}
            try:
                got = await eq.backend(channel).read([changes[i].target for i in mine])
                got = {t: v for t, v in got.items() if isinstance(v, Reading)}
            except Exception as e:  # noqa: BLE001
                errors.append(f"read back impossible over {channel}: {_why(e)}")
                got = {}
            for i, rule in mine.items():
                c, r = changes[i], got.get(changes[i].target)
                if r is None:
                    verified[i] = None
                    continue
                verified[i] = self._confirmed(eq, c, r, rule)
                if verified[i] is None:
                    notes[i] = "the previous value was already within the tolerance and did not move: this proves nothing"
                if states[i] == "undetermined":
                    # Seeing the value proves the write was applied (it was not there before); not seeing it proves nothing.
                    if verified[i]:
                        states[i], notes[i] = "written", "the answer was lost, the value was read back"
                    else:
                        verified[i] = None
                elif verified[i] is False:
                    held = _same(r.restore, c.after) and self._overridden(c, r)
                    notes[i] = "overridden by a higher priority" if held else "the device shows another value"
                    errors.append(f"{c.item}: {notes[i]}")

    def _confirmed(self, eq: Equipment, c: Change, r: Reading, rule: Mapping[str, Any]) -> bool | None:
        """None when what is read proves nothing."""
        if c.release:
            return r.restore is None
        if _same(r.restore, c.after) and _same(r.value, c.after):
            return True
        tolerance = rule.get("tolerance", 0)

        def close(raw: Any) -> bool:
            v = self._value(eq, c, raw)
            return is_number(v) and is_number(c.value) and abs(v - c.value) <= tolerance

        if not tolerance or not close(r.value) or not close(r.restore):
            return False
        return None if _same(r.restore, c.before) else True

    @staticmethod
    def _status(states: dict[int, str], verified: dict[int, bool | None], unverifiable: set[int]) -> str:
        values = set(states.values())
        if "undetermined" in values:
            return "undetermined"
        if values == {"not_written"}:
            return "failed"
        if False in verified.values():
            return "contradicted"
        if "not_written" in values:
            return "partial"
        return "unverified" if any(verified.get(i) is None and i not in unverifiable for i in states) else "written"


def _readable(eq: Equipment, c: Change) -> Any:
    """26.1 rather than 26.100000381469727, as long as it is the same thing for the device."""
    if not isinstance(c.value, float) or c.block:
        return c.value
    p, short = eq.profile["points"][c.item], float(f"{c.value:.7g}")
    try:
        same = _same(eq.codec(c.target.channel).encode(p, p["access"][c.target.channel], short), c.after)
    except Exception:  # noqa: BLE001 - only the display is at stake
        same = False
    return short if same else c.value


def preview_lines(eq: Equipment, batch: Batch) -> list[dict[str, Any]]:
    """What a person has to see before agreeing."""
    out = []
    for c in batch.writes:
        spec = eq.profile["blocks" if c.block else "points"][c.item]
        right = spec if c.block else eq.rights.writes[c.item]
        show = (lambda v: str(v) if isinstance(v, Unknown) else v) if c.block else (lambda v, p=spec: shown(p, v))
        line = {"item": c.item, "label": spec["label"], "address": str(c.target), "before": show(c.before_value),
                "after": "(released)" if c.release else _readable(eq, c),
                "level": right["level"], "risk": right["risk"]}
        if c.impulse:
            line["before"] = "(impulse)"
        if spec.get("unit"):
            line["unit"] = spec["unit"]
        if not c.block and is_number(c.requested) and not math.isclose(c.requested, c.value, rel_tol=2 ** -23):
            line["requested"] = c.requested
        out.append(line)
    return out
