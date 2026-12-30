"""Values to raw content and back: points (Modbus, BACnet) and blocks (weekly schedule, periods)."""
from __future__ import annotations

import math
import re
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .backend import Raw
from .errors import EncodeError

MONTH_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


@dataclass(frozen=True)
class Unknown:
    """Raw content without meaning for the profile. Fulfils no condition."""

    raw: Raw

    def __str__(self) -> str:
        try:
            return f"unknown ({repr(self.raw)[:200]})"
        except ValueError:          # an integer of thousands of digits has no text
            return "unknown"


def is_number(v: Any) -> bool:
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:
        return False


def is_time(v: Any) -> bool:
    return isinstance(v, str) and bool(re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]|24:00", v))


def is_month_day(v: Any) -> bool:
    m = re.fullmatch(r"([0-9]{2})-([0-9]{2})", v) if isinstance(v, str) else None
    return bool(m) and 1 <= int(m[1]) <= 12 and 1 <= int(m[2]) <= MONTH_DAYS[int(m[1]) - 1]


def has_type(point: Mapping[str, Any], v: Any) -> bool:
    """Does the value have the shape required by the type of the point?"""
    t = point["type"]
    if t == "number":
        return is_number(v)
    if t == "boolean":
        return isinstance(v, bool)
    if t == "enum":
        return isinstance(v, str) and v in point["values"]
    if t == "time_of_day":
        return is_time(v)
    if t == "month_day":
        return is_month_day(v)
    return False      # flags: never written


def _f32(v: float) -> float:
    try:
        return struct.unpack(">f", struct.pack(">f", v))[0]
    except OverflowError:
        raise EncodeError(f"{v!r} does not fit in the register") from None


def near(v: Any, values: Sequence[Any]) -> bool:
    """Among these values, or the same once held as a 32-bit float: a sensor at 26.1 reads 26.1000004."""
    if any(type(v) is type(x) and v == x or is_number(v) and is_number(x) and v == x for x in values):
        return True
    try:
        return isinstance(v, float) and is_number(v) and any(is_number(x) and _f32(x) == _f32(v) for x in values)
    except EncodeError:
        return False


def single(channel: str, access: Mapping[str, Any]) -> bool:
    """Does this channel hold the value as a 32-bit float?"""
    return access.get("encoding") == "f32_high_first" or channel == "bacnet" and access["object"].startswith("analog-")


def _pair(text: str) -> int:
    return int(text[:2]) * 100 + int(text[3:])


def _split(word: int, sep: str) -> str:
    return f"{word // 100:02d}{sep}{word % 100:02d}"


def _code(point: Mapping[str, Any], access: Mapping[str, Any], v: Any) -> Any:
    codes = access.get("codes")
    if point["type"] == "enum":
        if not codes or v not in codes:
            raise EncodeError(f"no code for {v!r}")
        return codes[v]
    return codes["true" if v else "false"] if codes else int(v)


def _uncode(point: Mapping[str, Any], access: Mapping[str, Any], raw: Any) -> Any:
    codes = access.get("codes") or ({} if point["type"] == "enum" else {"false": 0, "true": 1})
    for name, code in codes.items():
        if type(code) is type(raw) and code == raw:
            return name if point["type"] == "enum" else name == "true"
    return Unknown(raw)


class ModbusCodec:
    """word = value * words_per_unit + word_offset."""

    def encode(self, point: Mapping[str, Any], access: Mapping[str, Any], value: Any) -> tuple[int, ...]:
        e, t = access["encoding"], point["type"]
        if not has_type(point, value):
            raise EncodeError(f"not a value of type {t}")
        if t in ("time_of_day", "month_day"):
            if e != {"time_of_day": "hhmm", "month_day": "mmdd"}[t]:
                raise EncodeError(f"encoding {e} does not carry a {t}")
            return (_pair(value),)
        if t in ("enum", "boolean"):
            word = _code(point, access, value)
            if not isinstance(word, int):
                raise EncodeError(f"code {word!r} is not a word")
        elif e == "f32_high_first":
            _f32(value)
            return struct.unpack(">HH", struct.pack(">f", value))
        else:
            exact = value * access.get("words_per_unit", 1) + access.get("word_offset", 0)
            if not math.isfinite(exact):
                raise EncodeError(f"{value!r} does not fit in the register")
            word = round(exact)
        low, high = (-32768, 32767) if e == "s16" else (0, 1) if e == "bit" else (0, 65535)
        if not low <= word <= high:
            raise EncodeError(f"{value!r} does not fit in the register")
        if word & 0xFFFF in access.get("absent", ()):
            raise EncodeError(f"{value!r} is the word that means \"no measurement\"")
        return (word & 0xFFFF,)

    def decode(self, point: Mapping[str, Any], access: Mapping[str, Any], raw: Raw) -> Any:
        """Exact value, None when the device says it has none, Unknown when the word means nothing."""
        e, t = access["encoding"], point["type"]
        if not isinstance(raw, (tuple, list)) or len(raw) != words(access) or not all(
                isinstance(w, int) and 0 <= w <= 65535 for w in raw):
            return Unknown(raw)
        word = int(raw[0])
        if e == "f32_high_first":
            v = struct.unpack(">f", struct.pack(">HH", *raw))[0]
            if v == 0 and access.get("zero_may_be_absent") and point.get("optional"):
                return None
            return v if math.isfinite(v) else Unknown(raw)
        if word in access.get("absent", ()) or word == 0 and access.get("zero_may_be_absent") and point.get("optional"):
            return None
        if t in ("enum", "boolean"):
            v = _uncode(point, access, word)
            return Unknown(raw) if isinstance(v, Unknown) else v
        if t == "flags":
            return {n: bool(word & m) for n, m in point["flags"].items()}
        if t in ("time_of_day", "month_day"):
            v, valid = (_split(word, ":"), is_time) if t == "time_of_day" else (_split(word, "-"), is_month_day)
            return v if valid(v) else Unknown(raw)
        signed = word - 65536 if e == "s16" and word > 32767 else word
        return round((signed - access.get("word_offset", 0)) / access.get("words_per_unit", 1), 9)


class BacnetCodec:
    def encode(self, point: Mapping[str, Any], access: Mapping[str, Any], value: Any) -> Any:
        kind, t = access["object"].split(",")[0], point["type"]
        if not has_type(point, value):
            raise EncodeError(f"not a value of type {t}")
        if t in ("enum", "boolean"):
            code = _code(point, access, value)
            if kind.startswith("binary"):
                return {0: "inactive", 1: "active"}.get(code, code)
            if not isinstance(code, int):
                raise EncodeError(f"code {code!r} is not a number")
            return float(code) if kind.startswith("analog") else code
        if t != "number":
            raise EncodeError(f"a {t} has no known BACnet encoding")
        v = value + access.get("value_offset", 0)
        if kind.startswith("analog"):
            return _f32(v)
        if kind == "large-analog-value":
            return float(v)
        if kind in ("integer-value", "positive-integer-value"):
            low, high = (-2 ** 31, 2 ** 31 - 1) if kind == "integer-value" else (0, 2 ** 32 - 1)
            if not low <= round(v) <= high:
                raise EncodeError(f"{value!r} does not fit in the object")
            return round(v)
        raise EncodeError(f"a number is not written to {kind}")

    def decode(self, point: Mapping[str, Any], access: Mapping[str, Any], raw: Raw) -> Any:
        kind, t = access["object"].split(",")[0], point["type"]
        if raw is None:
            return None
        if kind.startswith("binary"):
            raw = {"active": 1, "inactive": 0}.get(raw) if isinstance(raw, str) else raw
            if raw not in (0, 1):
                return Unknown(raw)
            codes = {k: {"active": 1, "inactive": 0}.get(c, c) for k, c in access.get("codes", {}).items()}
            return _uncode(point, {"codes": codes} if codes else {}, int(raw)) if t in ("enum", "boolean") else Unknown(raw)
        if not is_number(raw):
            return Unknown(raw)
        if t in ("enum", "boolean"):
            return _uncode(point, access, int(raw)) if raw == int(raw) else Unknown(raw)
        if t == "flags" and raw == int(raw) and 0 <= raw <= 65535:
            return {n: bool(int(raw) & m) for n, m in point["flags"].items()}
        return raw - access.get("value_offset", 0) if t == "number" else Unknown(raw)


CORE_CODECS: dict[str, Any] = {"modbus": ModbusCodec(), "bacnet": BacnetCodec()}


def words(access: Mapping[str, Any]) -> int:
    return 2 if access["encoding"] == "f32_high_first" else 1


def shown(point: Mapping[str, Any], v: Any) -> Any:
    """What may be displayed or logged."""
    if point.get("secret"):
        return "(secret)"
    if isinstance(v, Unknown):
        return str(v)
    if point["type"] == "number" and is_number(v) and "decimals" in point:
        r = round(v, point["decimals"])
        return int(r) if point["decimals"] == 0 else r
    return v


# --- blocks -----------------------------------------------------------------------------------------------------------

def is_word(v: Any, low: int = 0, high: int = 65535) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and low <= v <= high


def _names(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, str) for x in v) and len(set(v)) == len(v)


class BlockCodec(Protocol):
    """Named, versioned code that owns Modbus words from ``params["base"]`` on. Offsets are relative to the base."""

    name: str
    writable: bool                       # False: the core refuses to write it
    replaces: str                        # "day" or "all": what one write replaces, to be declared alike by the profile
    params: Mapping[str, Any]            # every parameter is required: name -> validity test

    def length(self, params: Mapping[str, Any]) -> int | None: ...

    def encode(self, params: Mapping[str, Any], content: Any) -> dict[int, tuple[int, ...]]: ...

    def decode(self, params: Mapping[str, Any], offset: int, raw: Sequence[int]) -> Any: ...


class WeeklyHhmm:
    """Channels x days x slots x (start, end), each word being HH * 100 + MM; an unused slot is 0, 0."""

    name, writable, replaces = "weekly-hhmm@1", True, "day"
    params = {"base": is_word, "channels": _names, "days": _names, "slots": lambda v: is_word(v, 1, 12)}

    def length(self, q: Mapping[str, Any]) -> int:
        return len(q["channels"]) * len(q["days"]) * q["slots"] * 2

    def encode(self, q: Mapping[str, Any], content: Any) -> dict[int, tuple[int, ...]]:
        """{channel: {day: [[start, end], ...]}}; a cited day is replaced as a whole."""
        out: dict[int, tuple[int, ...]] = {}
        if not isinstance(content, Mapping) or not content or not all(isinstance(d, Mapping) and d for d in content.values()):
            raise EncodeError("expected {channel: {day: [[start, end], ...]}}")
        for channel, days in content.items():
            if channel not in q["channels"]:
                raise EncodeError(f"unknown channel {channel!r}")
            for day, slots in days.items():
                where = f"{channel}, {day}"
                if day not in q["days"]:
                    raise EncodeError(f"unknown day {day!r}")
                if not isinstance(slots, (list, tuple)) or len(slots) > q["slots"]:
                    raise EncodeError(f"{where}: a list of {q['slots']} slots at most")
                flat: list[int] = []
                for s in slots:
                    if not isinstance(s, (list, tuple)) or len(s) != 2 or not all(is_time(x) for x in s):
                        raise EncodeError(f"{where}: a slot is [\"HH:MM\", \"HH:MM\"]")
                    start, end = _pair(s[0]), _pair(s[1])
                    if start >= end:
                        raise EncodeError(f"{where}: {s[1]} is not after {s[0]}")
                    if flat and start < flat[-1]:
                        raise EncodeError(f"{where}: slots overlap or are not in order")
                    flat += [start, end]
                n = q["slots"] * 2
                offset = (q["channels"].index(channel) * len(q["days"]) + q["days"].index(day)) * n
                out[offset] = (*flat, *[0] * (n - len(flat)))
        return out

    def decode(self, q: Mapping[str, Any], offset: int, raw: Sequence[int]) -> Any:
        n = q["slots"] * 2
        if offset % n or len(raw) % n:
            return Unknown(tuple(raw))
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(raw), n):
            channel, day = divmod((offset + i) // n, len(q["days"]))
            texts = [_split(w, ":") for w in raw[i:i + n]]
            if not all(map(is_time, texts)):
                return Unknown(tuple(raw))
            out.setdefault(q["channels"][channel], {})[q["days"][day]] = [
                [a, b] for a, b in zip(texts[::2], texts[1::2]) if (a, b) != ("00:00", "00:00")]
        return out


class PeriodsMmdd:
    """Periods x (from, to), each word being MM * 100 + DD; an unused period holds ``empty`` twice."""

    name, writable, replaces = "periods-mmdd@1", True, "all"
    params = {"base": is_word, "periods": lambda v: is_word(v, 1, 366), "empty": is_word}

    def length(self, q: Mapping[str, Any]) -> int:
        return 2 * q["periods"]

    def encode(self, q: Mapping[str, Any], content: Any) -> dict[int, tuple[int, ...]]:
        """[[from, to], ...] as "MM-DD"; replaces the whole list."""
        if not isinstance(content, (list, tuple)) or len(content) > q["periods"]:
            raise EncodeError(f"a list of {q['periods']} periods at most")
        flat: list[int] = []
        for p in content:
            if not isinstance(p, (list, tuple)) or len(p) != 2 or not all(is_month_day(x) for x in p):
                raise EncodeError("a period is [\"MM-DD\", \"MM-DD\"]")
            pair = [_pair(p[0]), _pair(p[1])]
            if pair == [q["empty"]] * 2:
                raise EncodeError(f"the period {p[0]} to {p[1]} is how this device marks an unused one")
            flat += pair
        return {0: (*flat, *[q["empty"]] * (2 * q["periods"] - len(flat)))}

    def decode(self, q: Mapping[str, Any], offset: int, raw: Sequence[int]) -> Any:
        if offset or len(raw) != self.length(q):
            return Unknown(tuple(raw))
        out = []
        for a, b in zip(raw[::2], raw[1::2]):
            if (a, b) == (q["empty"], q["empty"]):
                continue
            p = [_split(a, "-"), _split(b, "-")]
            if not all(map(is_month_day, p)):
                return Unknown(tuple(raw))
            out.append(p)
        return out


class Clock7Words:
    """Known so that its words stay protected; setting a clock is not implemented (computed at sending, never restored)."""

    name, writable, replaces = "clock-7words@1", False, "all"
    params = {"base": is_word, "timezone": lambda v: isinstance(v, str) and bool(v)}

    def length(self, q: Mapping[str, Any]) -> int:
        return 7

    def encode(self, q: Mapping[str, Any], content: Any) -> dict[int, tuple[int, ...]]:
        raise EncodeError("setting a clock is not supported")

    def decode(self, q: Mapping[str, Any], offset: int, raw: Sequence[int]) -> Any:
        return Unknown(tuple(raw))


BLOCK_CODECS: dict[str, BlockCodec] = {c.name: c for c in (WeeklyHhmm(), PeriodsMmdd(), Clock7Words())}
