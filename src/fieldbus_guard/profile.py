"""Loading and checking of equipment profiles and site declarations, and the rights that result.

The schemas give the shape. This module checks what a schema cannot express: every reference leads somewhere, a
prohibition wins over a right, a bound fits in the range of the device, a codec owns its addresses, and a site
declaration can only restrict. Whatever this version cannot evaluate closes the right; it is never ignored.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any

import jsonschema
from jsonschema.validators import extend

from .codecs import BLOCK_CODECS, CORE_CODECS, BlockCodec, has_type, is_number, is_word, near, single, words
from .errors import EncodeError, InvalidDocument

Problems = list[str]


# --- strict reading ---------------------------------------------------------------------------------------------------

def _no_duplicate(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    d: dict[str, Any] = {}
    for k, v in pairs:
        if k in d:
            raise InvalidDocument([f"duplicate key in the JSON: {k!r}"])
        d[k] = v
    return d


def _constant(name: str) -> Any:
    raise InvalidDocument([f"non-finite number in the JSON: {name}"])


def _float(text: str) -> float:
    v = float(text)
    return v if math.isfinite(v) else _constant(text)      # 1e400 becomes infinite without going through _constant


def _int(text: str) -> int:
    v = int(text) if len(text) < 20 else 2 ** 63
    if abs(v) > 2 ** 53:
        raise InvalidDocument([f"integer too large in the JSON: {text[:20]}"])
    return v


def read_json(data: bytes) -> Any:
    """Strict JSON: no duplicate key, no NaN, no infinity (a NaN bound would let everything through)."""
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicate, parse_constant=_constant,
                          parse_float=_float, parse_int=_int)
    except InvalidDocument:
        raise
    except (ValueError, RecursionError) as e:
        raise InvalidDocument([f"unreadable JSON: {e}"]) from None


def _pattern(_validator: Any, pattern: str, value: Any, _schema: Any) -> Any:
    # In Python, "$" accepts a final newline and "\d" any Unicode digit.
    if isinstance(value, str) and not re.search(re.sub(r"\$$", r"\\Z", pattern), value, re.ASCII):
        yield jsonschema.ValidationError(f"{value!r} does not match {pattern!r}")


# 20.0 is not an integer: an address, a code or a zone is written without a decimal point.
_Validator = extend(
    jsonschema.Draft202012Validator, {"pattern": _pattern},
    type_checker=jsonschema.Draft202012Validator.TYPE_CHECKER.redefine_many({
        "integer": lambda _, v: isinstance(v, int) and not isinstance(v, bool), "number": lambda _, v: isinstance(v, int) and not isinstance(v, bool) or is_number(v)}))


def schema(name: str) -> dict[str, Any]:
    """The JSON schema of a "profile" or of a "site"."""
    return json.loads(files(__package__).joinpath("schemas", f"{name}.schema.json").read_text(encoding="utf-8"))


_SCHEMAS = {n: _Validator(schema(n)) for n in ("profile", "site")}


def _schema_problems(doc: Any, name: str) -> Problems:
    return [f"schema, {'/'.join(map(str, e.absolute_path)) or 'root'}: {e.message[:200]}"
            for e in _SCHEMAS[name].iter_errors(doc)]


# --- values -----------------------------------------------------------------------------------------------------------

def among(v: Any, values: list[Any]) -> bool:
    """Strict membership: True is not 1."""
    return any(type(v) is type(x) and v == x or is_number(v) and is_number(x) and v == x for x in values)


def carried(point: Mapping[str, Any], channel: str, v: Any, codec: Any = None) -> Any:
    """What the device will really hold: the value once encoded for this channel. Raises EncodeError."""
    codec = codec or CORE_CODECS.get(channel)
    if codec is None:
        raise EncodeError(f"no value codec for channel {channel}")
    a = point["access"][channel]
    try:
        return codec.decode(point, a, codec.encode(point, a, v))
    except EncodeError:
        raise
    except Exception as e:  # noqa: BLE001 - the codec may come from elsewhere
        raise EncodeError(f"{v!r} cannot be carried over {channel} ({e})") from None


def is_declared(point: Mapping[str, Any], channel: str, codec: Any, v: Any, declared: Any) -> bool:
    """Is this the declared value, or what this channel makes of it? 26.1 becomes 26.1000004 in a 32-bit float; but a
    register in tenths does not turn a bound of 19.96 into 20."""
    if among(v, [declared]):
        return True
    if not isinstance(v, float) or not is_number(declared):
        return False
    try:
        held = carried(point, channel, declared, codec)
    except EncodeError:
        return False
    return v == held and (single(channel, point["access"][channel]) or near(held, [declared]))


def why_refused(point: Mapping[str, Any], right: Mapping[str, Any], forbidden: Mapping[str, Any] | None, value: Any,
                channel: str, codec: Any = None) -> str | None:
    """Why the value is refused, or None. Same rule for a write, a command and a restore.

    Prohibitions and bounds apply to the requested value AND to the one the device will hold: 20.04 to the tenth is 20.
    """
    if forbidden is not None and "values" not in forbidden:
        return f"forbidden: {forbidden['reason']}"
    if point.get("secret"):
        return "secret points are not written by this version"
    if not has_type(point, value):
        return f"{value!r} is not a value of type {point['type']}"
    try:
        held = carried(point, channel, value, codec)
        if not has_type(point, held):
            return f"{value!r} would be read back as {held}"
    except EncodeError as e:
        return str(e)
    banned = []
    for z in (forbidden or {}).get("values", []):
        banned.append(z)
        try:
            banned.append(carried(point, channel, z, codec))
        except EncodeError:
            pass        # a value this channel cannot carry is forbidden all the same
    low, high = point.get("device_range") or (None, None)
    for x in (value, held):
        if near(x, banned):
            return f"forbidden: {forbidden['reason']}"
        if is_number(x) and (low is not None and x < low and not is_declared(point, channel, codec, x, low)
                             or high is not None and x > high and not is_declared(point, channel, codec, x, high)):
            return f"{value!r} is outside the range of the device"
        if "unbounded" in right:
            if right["unbounded"]["status"] == "to_decide":
                return "bound to be decided: closed to writing"
        elif "allowed" in right:
            if not any(is_declared(point, channel, codec, x, v) for v in right["allowed"]):
                return f"{value!r} is not an allowed value"
        elif not right["limits"]["min"] <= x <= right["limits"]["max"] and not any(
                is_declared(point, channel, codec, x, v) for v in right["limits"].values()):
            return f"{value!r} is outside {right['limits']['min']} to {right['limits']['max']}"
    return None


# --- addresses --------------------------------------------------------------------------------------------------------

def _registers(a: Mapping[str, Any]) -> range:
    return range(a["address"], a["address"] + words(a))


def _footprint(p: Mapping[str, Any]) -> set[tuple[str, Any]]:
    """Every address of the point, on all its channels, other registers included."""
    keys: set[tuple[str, Any]] = set()
    for c, a in p["access"].items():
        if c == "modbus":
            keys |= {(a["table"], x) for x in [*_registers(a), *a.get("aliases", [])]}
        elif c == "bacnet":
            keys.add(("bacnet", a["object"]))
        else:       # EXOline and EXOsocket lead to the same variable of the controller
            keys.add(("exo", a["signal"].casefold()))
    return keys


def _clusters(points: Mapping[str, Any]) -> tuple[dict[str, int], list[set[tuple[str, Any]]]]:
    """Group the points that share an address, step by step: they designate the same thing."""
    number: dict[str, int] = {}
    keys: list[set[tuple[str, Any]]] = []
    members: list[list[str]] = []
    of_key: dict[tuple[str, Any], int] = {}
    for pid, p in points.items():
        f = _footprint(p)
        touched = sorted({of_key[k] for k in f if k in of_key})
        if touched:
            n = touched[0]
        else:
            n = len(keys)
            keys.append(set())
            members.append([])
        for other in touched[1:]:
            keys[n] |= keys[other]
            members[n] += members[other]
            keys[other], members[other] = set(), []
        keys[n] |= f
        members[n].append(pid)
        for k in keys[n] if len(touched) > 1 else f:
            of_key[k] = n
        for m in members[n] if len(touched) > 1 else [pid]:
            number[m] = n
    return number, keys


def _zone(b: Mapping[str, Any], keys: list[set[tuple[str, Any]]]) -> set[tuple[str, Any]]:
    """What a block owns, and whatever designates the same thing on another channel. Raises re.error."""
    zone: set[tuple[str, Any]] = {("bacnet", o) for o in b["owns"].get("bacnet", [])}
    zone |= {(z["table"], a) for z in b["owns"].get("modbus", []) for a in range(z["from"], z["to"] + 1)}
    for m in b["owns"].get("exoline", []):
        pattern = re.compile(m, re.IGNORECASE)
        zone |= {k for ks in keys for k in ks if k[0] == "exo" and pattern.fullmatch(k[1])}
    return zone.union(*[ks for ks in keys if ks & zone])


def overlaps(doc: Mapping[str, Any]) -> dict[str, set[str]]:
    """For each point and each block, the points a write to it may change: itself and its other names."""
    number, keys = _clusters(doc["points"])
    out = {pid: {o for o, m in number.items() if m == n} for pid, n in number.items() if pid in doc["writes"]}
    for bid, b in doc.get("blocks", {}).items():
        zone = _zone(b, keys)
        out[bid] = {pid for pid, n in number.items() if keys[n] & zone}
    return out


# --- profile ----------------------------------------------------------------------------------------------------------

_ENCODINGS = {"number": {"u16", "s16", "f32_high_first"}, "boolean": {"bit", "u16"}, "enum": {"u16", "bit"},
              "flags": {"u16"}, "time_of_day": {"hhmm"}, "month_day": {"mmdd"}}
_BACNET_READ_ONLY = ("accumulator", "analog-input", "binary-input", "multi-state-input", "schedule", "calendar", "device")
_NETWORK = re.compile(r"(?<![0-9.])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?![0-9.])|\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")


def _check_codec(bid: str, b: Mapping[str, Any], codecs: Mapping[str, BlockCodec]) -> Problems:
    if b["codec"] not in codecs:
        return [f"block {bid}: unknown codec {b['codec']!r}"]
    codec, q = codecs[b["codec"]], b.get("params", {})
    try:
        wrong = sorted(set(q) ^ set(codec.params)) or [k for k, ok in codec.params.items() if not ok(q[k])]
        n = None if wrong else codec.length(q)
    except Exception as e:  # noqa: BLE001 - the codec may come from elsewhere
        return [f"block {bid}: {b['codec']} cannot judge its parameters ({type(e).__name__}: {e})"]
    if wrong:
        return [f"block {bid}: missing, unknown or invalid parameters of {b['codec']}: {wrong}"]
    if set(b.get("channels", [])) - {"modbus"}:
        return [f"block {bid}: {b['codec']} only writes over Modbus"]
    if b["access"] == "write" and getattr(codec, "replaces", None) != b["replaces"]:
        return [f"block {bid}: {b['codec']} does not replace {b['replaces']!r}"]
    if n is None:
        return [f"block {bid}: {b['codec']} is read-only"] if b["access"] == "write" else []
    if not is_word(n, 1, 65536):
        return [f"block {bid}: {b['codec']} claims {n!r} words"]
    zone = {(z["table"], a) for z in b["owns"].get("modbus", []) for a in range(z["from"], z["to"] + 1)}
    if zone != {("holding", q["base"] + i) for i in range(n)}:
        return [f"block {bid}: the words of {b['codec']} are not exactly the ones it claims to own"]
    return []


def _check_codes(where: str, channel: str, p: Mapping[str, Any], a: Mapping[str, Any]) -> Problems:
    codes, pb = a.get("codes"), []
    multi = channel == "bacnet" and a["object"].startswith("multi-state")
    if p["type"] == "enum":
        if codes is None:
            return [f"{where}: enumeration without codes"]
        names = set(p["values"])
    elif p["type"] == "boolean":
        if codes is None:
            return [f"{where}: multi-state object without codes"] if multi else []
        names = {"true", "false"}
        if set(codes) != names:
            pb.append(f"{where}: codes expected for true and false")
    else:
        if codes is not None:
            pb.append(f"{where}: codes on a point of type {p['type']}")
        if multi and "value_offset" not in a:
            pb.append(f"{where}: multi-state object read as a number without value_offset")
        return pb
    if set(codes) - names:
        pb.append(f"{where}: codes without a named value {sorted(set(codes) - names)}")
    binary = channel == "bacnet" and a["object"].startswith("binary")
    seen = [{"active": 1, "inactive": 0}.get(c, c) if binary else c for c in codes.values()]
    if len(set(seen)) != len(seen):
        pb.append(f"{where}: two values have the same code")
    top = 1 if binary or a.get("encoding") == "bit" else 65535
    if not all(is_word(c, 1 if multi else 0, top) for c in seen):
        pb.append(f"{where}: impossible code on this channel")
    return pb


def check_profile(doc: Any, codecs: Mapping[str, BlockCodec] = BLOCK_CODECS) -> Problems:
    """List of problems; empty when the profile may be loaded."""
    pb = _schema_problems(doc, "profile")
    if pb:
        return pb
    points, writes, forbidden, blocks = doc["points"], doc["writes"], doc["forbidden"], doc.get("blocks", {})

    def ref(pid: str, where: str) -> bool:
        if pid not in points:
            pb.append(f"{where}: unknown point {pid!r}")
            return False
        return True

    def source(d: Mapping[str, Any], where: str) -> None:
        if d.get("source") and d["source"] not in doc["sources"]:
            pb.append(f"{where}: unknown source {d['source']!r}")

    pb += [f"{x!r} designates both a point and a block" for x in points if x in blocks]

    # points and access
    for pid, p in points.items():
        if "group" in p and p["group"] not in doc.get("groups", {}):
            pb.append(f"{pid}: unknown group {p['group']!r}")
        if "variant" in p and p["variant"] not in doc.get("variants", {}):
            pb.append(f"{pid}: unknown variant {p['variant']!r}")
        for vc in p.get("vendor_codes", []):
            source(vc, pid)
        r = p.get("device_range")
        if r and None not in r and r[0] > r[1]:
            pb.append(f"{pid}: inverted device range")
        for channel, a in p["access"].items():
            source(a.get("proof", {}), f"{pid} ({channel})")
            if channel not in doc["channels"]:
                pb.append(f"{pid}: channel {channel} not declared")
            pb += _check_codes(f"{pid} ({channel})", channel, p, a)
            if channel == "bacnet" and "value_offset" in a and p["type"] != "number":
                pb.append(f"{pid}: value_offset on a point of type {p['type']}")
            if "signal" in a and not a["signal"].isascii():
                pb.append(f"{pid}: signal {a['signal']!r} is not ASCII")
            if channel == "modbus":
                if a["encoding"] not in _ENCODINGS[p["type"]]:
                    pb.append(f"{pid}: encoding {a['encoding']} incompatible with type {p['type']}")
                if (a["encoding"] == "bit") != (a["table"] in ("coil", "discrete")):
                    pb.append(f"{pid}: encoding {a['encoding']} impossible in table {a['table']}")
                if a["encoding"] not in ("u16", "s16") and ("words_per_unit" in a or "word_offset" in a):
                    pb.append(f"{pid}: scale without effect on encoding {a['encoding']}")
                if a["encoding"] == "f32_high_first" and "absent" in a:
                    pb.append(f"{pid}: absent words have no meaning on encoding {a['encoding']}")
                if _registers(a)[-1] > 65535:
                    pb.append(f"{pid}: address beyond 65535")

    # zones of the codecs: their addresses, and whatever designates the same thing on another channel
    number, keys = _clusters(points)
    zones: dict[str, set[tuple[str, Any]]] = {}
    for bid, b in blocks.items():
        pb += _check_codec(bid, b, codecs)
        if any(z["from"] > z["to"] for z in b["owns"].get("modbus", [])):
            pb.append(f"block {bid}: inverted zone")
        try:
            zones[bid] = _zone(b, keys)
        except (re.error, OverflowError, RecursionError) as e:
            pb.append(f"block {bid}: unreadable pattern ({e})")
            zones[bid] = set()
        for c in b.get("channels", []):
            if c not in doc["channels"]:
                pb.append(f"block {bid}: channel {c} not declared")
            elif ("exoline" if c == "exosocket" else c) not in b["owns"]:
                pb.append(f"block {bid}: written over {c} without saying what it owns there")
        for other in list(zones)[:-1]:
            if zones[other] & zones[bid] and "write" in (b["access"], blocks[other]["access"]):
                pb.append(f"blocks {other} and {bid}: addresses owned twice")
        if b["access"] == "write":
            for pid in forbidden:
                if pid in points and keys[number[pid]] & zones[bid]:
                    pb.append(f"block {bid}: its zone covers the forbidden point {pid}")

    # a secret is a thing, not a name: it stays secret under its other names and inside a block
    secret = {number[pid] for pid, p in points.items() if p.get("secret")}
    pb += [f"{pid}: not secret, but shares the address of a secret point" for pid, p in points.items()
           if number[pid] in secret and not p.get("secret")]
    pb += [f"block {bid}: its zone covers a secret point" for bid, zone in zones.items() if any(keys[n] & zone for n in secret)]

    # writes
    functions = set(doc["channels"].get("modbus", {}).get("functions", range(256)))
    if not functions & {16}:
        pb += [f"block {bid}: function 16 is not available" for bid, b in blocks.items()
               if b["access"] == "write" and "modbus" in b["channels"]]
    writers: dict[int, str] = {}
    for pid, w in writes.items():
        if not ref(pid, "writes"):
            continue
        p, f = points[pid], forbidden.get(pid)
        if p["kind"] != "setting":
            pb.append(f"{pid}: write on a point of kind {p['kind']}")
        if p["type"] == "flags":
            pb.append(f"{pid}: flags are not written")
            continue
        if f is not None and "values" not in f:
            pb.append(f"{pid}: both allowed and forbidden")
        if p["type"] in ("enum", "boolean") and "allowed" not in w:
            pb.append(f"{pid}: allowed values required for type {p['type']}")
        lim, r = w.get("limits"), p.get("device_range") or [None, None]
        for v in [*w.get("allowed", []), *(lim or {}).values()]:
            if not has_type(p, v):
                pb.append(f"{pid}: {v!r} is not a value of type {p['type']}")
            elif f is not None and among(v, f.get("values", [])) and "allowed" in w:
                pb.append(f"{pid}: value {v!r} both allowed and forbidden")
        for v in w.get("allowed", []):
            if is_number(v) and (r[0] is not None and v < r[0] or r[1] is not None and v > r[1]):
                pb.append(f"{pid}: allowed value {v!r} outside the device range")
        for c in w["channels"]:
            if c not in p["access"]:
                pb.append(f"{pid}: written over {c} without an address on this channel")
        if lim and has_type(p, lim["min"]) and has_type(p, lim["max"]):
            if lim["min"] > lim["max"]:
                pb.append(f"{pid}: inverted bounds")
            if is_number(lim["min"]) and (r[0] is not None and lim["min"] < r[0] or r[1] is not None and lim["max"] > r[1]):
                pb.append(f"{pid}: safety bound wider than the device range")
            if "modbus" in p["access"]:
                try:
                    carried(p, "modbus", lim["min"]), carried(p, "modbus", lim["max"])
                except EncodeError as e:
                    pb.append(f"{pid}: bound out of the register: {e}")
        if w.get("impulse") and w["restorable"]:
            pb.append(f"{pid}: an impulse is not restored")
        for c in (c for c in w["channels"] if c in p["access"]):
            a = p["access"][c]
            if c == "modbus" and a["table"] not in ("coil", "holding"):
                pb.append(f"{pid}: table {a['table']} is not writable")
            if c == "modbus" and not functions & ({5, 15} if a["table"] == "coil" else {16} if words(a) > 1 else {6, 16}):
                pb.append(f"{pid}: the channel has no function to write it")
            if c == "bacnet" and a["object"].split(",")[0] in _BACNET_READ_ONLY:
                pb.append(f"{pid}: object {a['object']} is not writable")
            if c == "bacnet" and a["object"].startswith("multi-state") and p["type"] == "number":
                pb.append(f"{pid}: a number is not written to a multi-state object, use an enumeration")
            missing = [v for v in w.get("allowed", []) if p["type"] == "enum" and v not in a.get("codes", {})]
            if missing:
                pb.append(f"{pid} ({c}): allowed values without a code {missing}")
        n = number[pid]
        for bid, zone in zones.items():
            if keys[n] & zone:
                pb.append(f"{pid}: address owned by block {bid}")
        if writers.setdefault(n, pid) != pid:
            pb.append(f"{pid} and {writers[n]} write the same address")
        if w.get("releasable") and "bacnet" not in w["channels"]:
            pb.append(f"{pid}: releasing only makes sense over BACnet")
        if w.get("check_current") and w.get("impulse"):
            pb.append(f"{pid}: an impulse has no value in place to check")
        if w.get("check_current") and not (lim or "allowed" in w):
            pb.append(f"{pid}: check of the value in place without bounds")
        for x in w.get("warns", []):
            if "value" in x and not has_type(p, x["value"]):
                pb.append(f"{pid}: warning on an unknown value {x['value']!r}")
        for q in w.get("requires", []) + [x["when"] for x in w.get("warns", []) if "when" in x]:
            if "wiring" in q:
                if q["is"] not in doc.get("wiring", {}).get(q["wiring"], {}).get("values", []):
                    pb.append(f"{pid}: unknown wiring condition {q}")
            elif "point" in q and ref(q["point"], f"{pid}, condition"):
                qp = points[q["point"]]
                if "flags_off" in q and set(q["flags_off"]) - set(qp.get("flags", {})):
                    pb.append(f"{pid}: condition on an unknown flag {q}")
                if "in" in q and not all(has_type(qp, v) for v in q["in"]):
                    pb.append(f"{pid}: condition on an unknown value {q}")
                if ("min" in q or "max" in q) and qp["type"] != "number":
                    pb.append(f"{pid}: threshold on a point that is not a number {q}")

    for pid, f in forbidden.items():
        if ref(pid, "forbidden"):
            for v in f.get("values", []):
                if not has_type(points[pid], v):
                    pb.append(f"forbidden {pid}: {v!r} is not a value of type {points[pid]['type']}")
            # the same address under another identifier would get around the prohibition
            for other in writes:
                if other != pid and other in points and number[other] == number[pid]:
                    pb.append(f"{other} writes the address of the forbidden point {pid}")
    if pb:
        return pb       # the checks below judge values, which needs sound points

    # the rest cannot write anything more than writes
    def written(pid: str, v: Any, where: str) -> None:
        if not ref(pid, where):
            return
        if pid not in writes:
            pb.append(f"{where}: {pid} is not on the whitelist")
            return
        for c in writes[pid]["channels"]:
            if "unbounded" not in writes[pid] and c in CORE_CODECS \
                    and (m := why_refused(points[pid], writes[pid], forbidden.get(pid), v, c)):
                pb.append(f"{where}: {pid} ({c}): {m}")

    for n, c in doc.get("commands", {}).items():
        for pid, v in c["set"].items():
            written(pid, v, f"command {n}")
    if h := doc.get("hold"):
        written(h["point"], h["value"], "hold")
        if writes.get(h["point"], {}).get("impulse"):
            pb.append("hold: an impulse is not held")
        if h["max_duration_s"] is not None and h["max_duration_s"] < h["period_s"]:
            pb.append("hold: maximum duration shorter than the period")
        for n in h["released_by"]:
            if n not in doc.get("commands", {}):
                pb.append(f"hold: unknown command {n!r}")
        for n, c in doc.get("commands", {}).items():
            if h["point"] in c["set"] and c["set"][h["point"]] != h["value"] and n not in h["released_by"]:
                pb.append(f"hold: command {n} changes {h['point']} without stopping the hold")
    for link in doc.get("linked", []):
        if link["rule"] == "ordered" and link["effect"] == "refuse":
            pb += [f"linked: {pid} cannot be releasable, its order would no longer be known" for pid in link["points"]
                   if writes.get(pid, {}).get("releasable")]
        for pid in link["points"]:
            if ref(pid, "linked") and pid not in writes:
                pb.append(f"linked: {pid} is not on the whitelist")
        if len({points[pid]["type"] for pid in link["points"] if pid in points}) > 1 and link["rule"] == "ordered":
            pb.append("linked: ordered points of different types")
        if link["rule"] == "ordered" and any(points[pid]["type"] in ("enum", "boolean", "flags") for pid in link["points"] if pid in points):
            pb.append("linked: these points have no order")
    for d in doc.get("faults", []):
        if ref(d["point"], "faults"):
            p = points[d["point"]]
            known = set(p.get("flags", {})) | set(p.get("values", {}))
            pb += [f"faults: {k!r} unknown to {d['point']}" for k in d.get("critical", []) + d.get("ignore", []) if k not in known]
    for n, ids in doc.get("views", {}).items():
        for pid in ids:
            if ref(pid, f"view {n}") and points[pid].get("secret"):
                pb.append(f"view {n}: {pid} is secret")
    for n, b in doc.get("loops", {}).items():
        for pid in [b[k] for k in ("setpoint", "setpoint_setting", "measured") if k in b] + [a["point"] for a in b.get("actuators", [])]:
            ref(pid, f"loop {n}")
        pb += [f"loop {n}: unknown block {x!r}" for x in b.get("blocks", []) if x not in blocks]
    for q in doc.get("open_questions", []):
        for pid in q.get("points", []):
            ref(pid, f"question {q['id']}")
    prio = doc["channels"].get("bacnet", {}).get("priority")
    if prio and prio["default"] < prio["highest"]:
        pb.append("default BACnet priority stronger than the strongest allowed")
    text = {**doc, "software": None, "channels": {c: {k: v for k, v in x.items() if k != "table"} for c, x in doc["channels"].items()}}
    if m := _NETWORK.search(json.dumps(text)):      # a version "1.2.3.4" is not an address
        pb.append(f"network address in a profile ({m[0]}): it belongs to the site declaration")
    return pb


def check_publishable(doc: Mapping[str, Any]) -> Problems:
    """What keeps a valid profile out of a public repository. Does not replace a review."""
    return [f"source {n}: rights \"{s['rights']}\", \"publishable\" is needed"
            for n, s in doc["sources"].items() if s["rights"] != "publishable"]


def load_profile(data: bytes, codecs: Mapping[str, BlockCodec] = BLOCK_CODECS) -> tuple[dict[str, Any], str]:
    """The profile and its fingerprint. Raises InvalidDocument."""
    doc = read_json(data)
    if pb := check_profile(doc, codecs):
        raise InvalidDocument(pb)
    return doc, hashlib.sha256(data).hexdigest()


# --- site -------------------------------------------------------------------------------------------------------------

def check_site(site: Any) -> Problems:
    """Overall check. Two declarations of one device would lose the restrictions of one of them."""
    if pb := _schema_problems(site, "site"):
        return pb
    seen: dict[str, str] = {}
    for name, e in site["equipment"].items():
        keys = [f"identity {e['identity'].casefold()}"] if "identity" in e else []
        for c, link in e["channels"].items():
            where = link.get("host") or link["serial"]["device"]
            unit = link.get("unit", link.get("device_instance", (link.get("pla"), link.get("ela"))))
            keys.append(f"{c} {where.casefold().rstrip('.')} {unit}")
        for k in dict.fromkeys(keys):
            if k in seen:
                pb.append(f"{seen[k]} and {name} designate the same device ({k})")
            seen[k] = name
    return pb


def load_site(data: bytes) -> dict[str, Any]:
    site = read_json(data)
    if pb := check_site(site):
        raise InvalidDocument(pb)
    return site


@dataclass(frozen=True)
class Rights:
    """What is really open for one equipment of a site."""

    writes: dict[str, dict[str, Any]] = field(default_factory=dict)      # point -> right, with its only "channel"
    closed: dict[str, str] = field(default_factory=dict)                 # point or block -> reason
    blocks: dict[str, str] = field(default_factory=dict)                 # block -> channel
    commands: tuple[str, ...] = ()


def rights(profile: Mapping[str, Any], sha256: str, equipment: Mapping[str, Any], *,
           codecs: Mapping[str, BlockCodec] = BLOCK_CODECS, today: datetime.date | None = None) -> Rights:
    """Rights really open. Raises InvalidDocument if the site widens anything."""
    pb = check_profile(profile, codecs) or _schema_problems({"format": 1, "equipment": {"x": equipment}}, "site")
    if pb:
        raise InvalidDocument(pb)
    e, r, blocks = equipment, equipment.get("restrict", {}), profile.get("blocks", {})
    if (e["profile"]["id"], e["profile"]["version"]) != (profile["id"], profile["version"]):
        pb.append("not the profile or the version expected by the site")
    if e["profile"]["sha256"] != sha256:
        pb.append("fingerprint of the profile different from the one expected by the site")
    by_family = e.get("write_by_family", {})
    for f in set(by_family) - {w["family"] for w in profile["writes"].values()} - set(blocks):
        pb.append(f"write channel of an unknown family {f!r}")
    if "model_checked" in e:
        try:
            if datetime.date.fromisoformat(e["model_checked"]) > (today or datetime.date.today()):
                pb.append("on-site check dated in the future")
        except ValueError:
            pb.append(f"invalid date of on-site check {e['model_checked']!r}")
    for c in {e["read"], e.get("write", e["read"]), *by_family.values(), *e["channels"]}:
        if c not in profile["channels"]:
            pb.append(f"channel {c} missing from the profile")
        if c not in e["channels"]:
            pb.append(f"channel {c} in service without an address")
    pb += [f"unknown variant {v!r}" for v in e.get("variants", []) if v not in profile.get("variants", {})]
    for k, v in e.get("wiring", {}).items():
        if v not in profile.get("wiring", {}).get(k, {}).get("values", []):
            pb.append(f"unknown wiring {k} = {v!r}")
    pb += [f"closing of a right that does not exist: {x!r}" for x in r.get("closed", []) if x not in profile["writes"] and x not in blocks]
    for pid, lim in r.get("limits", {}).items():
        base = profile["writes"].get(pid)
        if base is None:
            pb.append(f"{pid}: the site bounds a point the profile does not allow")
        elif not all(has_type(profile["points"][pid], v) for v in lim.values()) or lim["min"] > lim["max"]:
            pb.append(f"{pid}: invalid site bounds")
        elif "allowed" in base or "limits" in base and not (base["limits"]["min"] <= lim["min"] and lim["max"] <= base["limits"]["max"]):
            pb.append(f"{pid}: the site widens the bounds of the profile")
    for pid, values in r.get("allowed", {}).items():
        base = profile["writes"].get(pid)
        if base is None or not all(among(v, base.get("allowed", [])) for v in values):
            pb.append(f"{pid}: the site allows a value the profile refuses")
    if pb:
        raise InvalidDocument(pb)

    unchecked = "software_unreadable" in profile and "model_checked" not in e
    opened: dict[str, dict[str, Any]] = {}
    closed: dict[str, str] = {}
    for pid, w in profile["writes"].items():
        p, w = profile["points"][pid], dict(w)
        if pid in r.get("limits", {}) and w.get("unbounded", {}).get("status") != "to_decide":
            w.pop("unbounded", None)                # a site bound completes an accepted absence;
            w["limits"] = r["limits"][pid]          # it does not settle a bound to be decided
        if pid in r.get("allowed", {}):
            w["allowed"] = r["allowed"][pid]
        channel = w["channel"] = by_family.get(w["family"], e.get("write"))
        if channel is None:
            closed[pid] = "no write channel in service"
        elif unchecked:
            closed[pid] = "unreadable version, model not checked on site"
        elif pid in r.get("closed", []):
            closed[pid] = "closed by the site"
        elif channel not in w["channels"]:
            closed[pid] = f"not writable over {channel}"
        elif "variant" in p and p["variant"] not in e.get("variants", []):
            closed[pid] = f"variant {p['variant']} not present"
        elif any(e.get("wiring", {}).get(q["wiring"]) != q["is"] for q in w.get("requires", []) if "wiring" in q):
            closed[pid] = "wiring not declared"
        elif w.get("unbounded", {}).get("status") == "to_decide":
            closed[pid] = "bound to be decided"
        elif p.get("secret"):
            closed[pid] = "secret points are not written by this version"
        else:
            opened[pid] = w
    open_blocks: dict[str, str] = {}
    for bid, b in blocks.items():
        if b["access"] != "write":
            continue
        channel = by_family.get(bid, e.get("write"))
        if channel is None:
            closed[bid] = "no write channel in service"
        elif unchecked:
            closed[bid] = "unreadable version, model not checked on site"
        elif bid in r.get("closed", []):
            closed[bid] = "closed by the site"
        elif channel not in b["channels"]:
            closed[bid] = f"not writable over {channel}"
        elif not codecs[b["codec"]].writable:
            closed[bid] = f"{b['codec']} is not written by this version"
        else:
            open_blocks[bid] = channel

    def is_open(pid: str, v: Any) -> bool:
        # Without a core codec, the backend judges the value when the write is prepared.
        return pid in opened and (opened[pid]["channel"] not in CORE_CODECS or why_refused(
            profile["points"][pid], opened[pid], profile["forbidden"].get(pid), v, opened[pid]["channel"]) is None)

    commands = tuple(n for n, c in profile.get("commands", {}).items() if all(is_open(pid, v) for pid, v in c["set"].items()))
    return Rights(opened, closed, open_blocks, commands)
