"""Ways around the rights and the bounds, each found by trying."""
from __future__ import annotations

import json

import pytest

from fieldbus_guard import EncodeError, Equipment, InvalidDocument, Refused, Unknown
from fieldbus_guard.backend import Reading
from fieldbus_guard.codecs import BLOCK_CODECS, BacnetCodec, WeeklyHhmm
from fieldbus_guard.profile import check_profile, read_json, why_refused

L = {"en": "x"}


def num(address, encoding="u16", table="holding", **more):
    point = {"label": L, "type": "number", "kind": "setting", "unit": ""}
    point |= {k: more.pop(k) for k in ("secret", "optional", "device_range", "variant") if k in more}
    return point | {"access": {"modbus": {"table": table, "address": address, "encoding": encoding, **more}}}


def right(**more):
    return {"family": "x", "channels": ["modbus"], "level": "user", "risk": "comfort", "restorable": True, **more}


async def refused(coro, text):
    with pytest.raises(Refused, match=text):
        await coro


def problems(bench):
    return " | ".join(check_profile(bench.profile))


async def test_a_batch_does_not_undo_its_own_conditions(bench):
    w = bench.profile["writes"]
    w["night_limit"] = right(limits={"min": 0, "max": 30}, requires=[{"point": "mode", "in": ["auto"]}])
    await refused(bench.guard.prepare_write("demo", {"mode": "off", "night_limit": 12}), "condition")
    await bench.guard.prepare_write("demo", {"night_limit": 12})
    # through another name of the same address, the outcome cannot be foreseen
    alias = json.loads(json.dumps(bench.profile["points"]["mode"]))
    bench.profile["points"]["mode_state"] = alias | {"kind": "state"}
    w["night_limit"]["requires"][0]["point"] = "mode_state"
    await refused(bench.guard.prepare_write("demo", {"mode": "off", "night_limit": 12}), "condition")
    # a condition of a point on itself is about its current value
    w["mode"]["requires"] = [{"point": "mode", "in": ["auto"]}]
    await bench.guard.prepare_write("demo", {"mode": "off"})


async def test_warning_about_the_state_the_batch_leads_to(bench):
    bench.profile["writes"]["supply_setpoint"]["warns"] = [{"when": {"point": "mode", "in": ["off"]}, "message": {"en": "is off"}}]
    p = await bench.guard.prepare_write("demo", {"mode": "off", "supply_setpoint": 21})
    assert any("is off" in w for w in p.warnings)


async def test_absent_float(bench):
    bench.profile["points"]["t"] = num(40, "f32_high_first", "input", zero_may_be_absent=True, optional=True)
    bench.profile["writes"]["night_limit"] = right(limits={"min": 0, "max": 30}, requires=[{"point": "t", "max": 15}])
    await refused(bench.guard.prepare_write("demo", {"night_limit": 12}), "not readable")
    bench.profile["points"]["t"]["access"]["modbus"]["absent"] = [0xC47A]
    assert "absent words have no meaning" in problems(bench)


@pytest.mark.parametrize("raw", [-2, 65536, 2 ** 40, 1e30, 0.5, float("nan"), "2", None, True, b"x"])
def test_flags_without_meaning(raw):
    v = BacnetCodec().decode({"type": "flags", "flags": {"fire": 1}}, {"object": "analog-value,5"}, raw)
    assert v is None or isinstance(v, Unknown)


def test_a_secret_stays_secret_under_another_name(bench):
    p = bench.profile["points"]
    p["pin"], p["pin2"] = num(50, secret=True), num(50)
    assert "pin2: not secret" in problems(bench)
    p["pin2"]["secret"] = True
    assert not problems(bench)
    del p["pin2"]
    p["pin"]["access"]["modbus"]["address"] = 110
    assert "covers a secret point" in problems(bench)


@pytest.mark.parametrize("raw", [(None,) * 4, 7, "abcd", (0.5,) * 4, (0,) * 9, (0,), b"1234", (10 ** 5000,) * 4, None])
async def test_odd_block_content(bench, raw):
    get, content = bench.device._get, {"operation": {"1": [["08:00", "09:00"]]}}
    bench.device._get = lambda t: Reading.of(raw) if bench.device.writes else get(t)
    p = await bench.guard.prepare_block("demo", "schedule", content)
    r = await bench.guard.confirm(p.token)
    assert r.status in ("contradicted", "unverified") and bench.journal.get(r.batch_id).status == r.status
    sent = len(bench.device.writes)
    try:
        p = await bench.guard.prepare_block("demo", "schedule", content)
        bench.device._get = get
        await bench.guard.confirm(p.token)
    except Refused:
        pass
    assert len(bench.device.writes) == sent


async def test_release_makes_the_value_unknown(bench):
    bench.over_bacnet()
    p = bench.profile
    for i, n in ((31, "low"), (32, "high")):
        p["points"][n] = {"label": L, "type": "number", "kind": "setting", "unit": "", "access": {"bacnet": {"object": f"analog-value,{i}"}}}
        p["writes"][n] = right(channels=["bacnet"], limits={"min": 0, "max": 25}, releasable=True)
    bench.device.objects |= {"analog-value,31": 99.0, "analog-value,32": 20.0}
    bench.device.slots["analog-value,31", 12] = 10.0
    preview = await bench.guard.prepare_release("demo", ["low"])
    assert any("no longer known nor bounded" in w for w in preview.warnings)
    p["linked"].append({"rule": "ordered", "points": ["low", "high"], "effect": "refuse"})
    assert "low cannot be releasable" in problems(bench)


async def test_block_restore_is_judged_like_a_write(bench):
    w = bench.device.words
    w["holding", 100], w["holding", 101] = 2200, 600
    p = await bench.guard.prepare_block("demo", "schedule", {"operation": {"1": [["10:00", "11:00"]]}})
    r = await bench.guard.confirm(p.token)
    await refused(bench.guard.prepare_restore("demo", r.batch_id), "not after")


def test_absurd_numbers(bench):
    with pytest.raises(InvalidDocument, match="too large"):
        read_json(b'{"a": 1' + b"0" * 400 + b"}")
    bench.profile["points"]["faults"]["flags"]["fire"] = 2 ** 2000
    assert "schema" in problems(bench)
    bench.profile["points"]["faults"]["flags"]["fire"] = 1
    bench.profile["writes"]["supply_setpoint"]["limits"]["max"] = 10 ** 308
    assert problems(bench)


async def test_float_rounding(bench):
    w = bench.profile["writes"]["supply_airflow"] = right(
        limits={"min": 0.1, "max": 700.1}, warns=[{"value": 700.1, "message": {"en": "DANGER"}}])
    bench.profile["linked"] = []
    p = await bench.guard.prepare_write("demo", {"supply_airflow": 700.1})
    assert any("DANGER" in x for x in p.warnings) and p.changes[0]["after"] == 700.1
    await bench.guard.confirm(p.token)
    p = await bench.guard.prepare_write("demo", {"supply_airflow": 0.1})
    r = await bench.guard.confirm(p.token)
    p = await bench.guard.prepare_restore("demo", r.batch_id)       # what the device held is written back exactly
    assert (await bench.guard.confirm(p.token)).status == "written"
    await refused(bench.guard.prepare_write("demo", {"supply_airflow": 700.1002}), "outside")
    w["limits"]["min"] = 0
    p = await bench.guard.prepare_write("demo", {"supply_airflow": 1e-7})
    assert p.changes[0]["after"] == 1e-7
    point = num(12, "f32_high_first")
    assert why_refused(point, {"allowed": [26.1]}, None, 26.1, "modbus") is None
    assert why_refused(point, {"allowed": [26.1]}, None, 26.11, "modbus")
    assert why_refused(point, {"limits": {"min": 0, "max": 16777216}}, None, 16777217, "modbus")


def test_keys_that_would_have_no_effect(bench):
    p = bench.profile
    p["writes"]["acknowledge"]["check_current"] = True
    p["blocks"]["schedule"]["replaces"] = "all"
    text = problems(bench)
    assert "no value in place" in text and "does not replace" in text
    del p["writes"]["acknowledge"]["check_current"]
    p["blocks"]["schedule"]["replaces"] = "day"
    p["channels"]["modbus"]["functions"] = [3, 4, 6]
    text = problems(bench)
    assert "schedule: function 16" in text and "supply_airflow: the channel has no function" in text \
        and "acknowledge: the channel has no function" in text and "supply_setpoint" not in text


async def test_device_range_and_absent_variant(bench):
    p = bench.profile
    p["points"]["night_limit"]["device_range"] = [0, 50]
    p["writes"]["night_limit"]["unbounded"]["status"] = "accepted"
    await refused(bench.guard.prepare_write("demo", {"night_limit": 60}), "range of the device")
    await bench.guard.prepare_write("demo", {"night_limit": 50})
    p["points"]["option"] = json.loads(json.dumps(p["points"]["heater"]))
    p["points"]["option"]["access"]["modbus"]["address"] = 60
    p["writes"]["night_limit"]["requires"] = [{"point": "option", "in": ["off"]}]
    await bench.guard.prepare_write("demo", {"night_limit": 50})
    p["variants"]["other"] = {"en": "x"}
    p["points"]["option"]["variant"] = "other"
    await refused(bench.guard.prepare_write("demo", {"night_limit": 50}), "condition")
    assert (await bench.resolve("demo").read(["option"])) == {"option": None}


async def test_a_block_and_a_point_do_not_share_a_name(bench):
    bench.profile["blocks"]["mode"] = bench.profile["blocks"].pop("schedule")
    assert "'mode' designates both" in problems(bench)


async def test_the_other_name_of_a_written_point_is_foreseen(bench):
    p = bench.profile
    p["points"]["mode_seen"] = json.loads(json.dumps(p["points"]["mode"])) | {"kind": "state"}
    p["writes"]["night_limit"] = right(limits={"min": 0, "max": 30}, requires=[{"point": "mode_seen", "in": ["auto", "off"]}])
    await bench.guard.prepare_write("demo", {"mode": "off", "night_limit": 12})
    p["writes"]["night_limit"]["requires"][0]["in"] = ["auto"]
    await refused(bench.guard.prepare_write("demo", {"mode": "off", "night_limit": 12}), "condition")


def bacnet(kind, **more):
    return {"label": L, "type": "number", "kind": "setting", "unit": "", "access": {"bacnet": {"object": f"{kind},1", **more}}}


def test_bounds_as_the_channel_holds_them():
    double, limits = bacnet("large-analog-value"), {"limits": {"min": 0, "max": 1000000}}
    assert why_refused(double, limits, None, 1000000, "bacnet") is None
    assert why_refused(double, limits, None, 1000000.1, "bacnet")
    assert why_refused(double, {"allowed": [1000000]}, None, 1000000.1, "bacnet")
    single = num(12, "f32_high_first")
    assert why_refused(single, {"limits": {"min": 0, "max": 16777216}}, None, 16777218.0, "modbus")
    for offset in (273, -40, 100):
        point = bacnet("analog-value", value_offset=offset)
        for right_ in ({"limits": {"min": 0.1, "max": 26.1}}, {"allowed": [0.1, 26.1]}):
            assert why_refused(point, right_, None, 0.1, "bacnet") is None and why_refused(point, right_, None, 26.1, "bacnet") is None
            assert why_refused(point, right_, None, 26.11, "bacnet")
    tenths = num(10, "s16", words_per_unit=10)
    assert why_refused(tenths, {"limits": {"min": 0, "max": 19.96}}, None, 19.96, "modbus")


@pytest.mark.parametrize(("kind", "value", "fits"), [
    ("integer-value", 2 ** 31, False), ("integer-value", -2 ** 31, True), ("positive-integer-value", 2 ** 32, False),
    ("positive-integer-value", -1, False), ("positive-integer-value", 2 ** 32 - 1, True), ("integer-value", 1e300, False)])
def test_bacnet_integers(kind, value, fits):
    point = bacnet(kind)
    if fits:
        assert BacnetCodec().encode(point, point["access"]["bacnet"], value) == value
    else:
        with pytest.raises(EncodeError):
            BacnetCodec().encode(point, point["access"]["bacnet"], value)


async def test_threshold_read_as_a_float(bench):
    p = bench.profile
    p["points"]["sensor"] = num(40, "f32_high_first", "input")
    p["writes"]["supply_setpoint"] |= {"warns": [{"when": {"point": "sensor", "max": 26.1}, "message": {"en": "DANGER"}}],
                                       "requires": [{"point": "sensor", "max": 26.1}]}
    bench.device.words["input", 40], bench.device.words["input", 41] = 0x41D0, 0xCCCD      # 26.1
    assert any("DANGER" in w for w in (await bench.guard.prepare_write("demo", {"supply_setpoint": 21})).warnings)
    bench.device.words["input", 41] = 0xCCCE
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "condition")


@pytest.mark.parametrize("error", [RuntimeError, AttributeError, KeyError, ValueError, AssertionError])
async def test_private_codec_that_fails(bench, error):
    class Codec:
        broken = ""

        def encode(self, point, access, value):
            if self.broken == "encode":
                raise error("x")
            return f"{value:.1f}"

        def decode(self, point, access, raw):
            if self.broken == "decode" or raw == "odd":
                raise error("x")
            return float(raw)
    d = bench.device
    d.codec = Codec()
    d.info = type(d.info)("1.0", "DEMO-0001", "a" * 64)
    bench.demo["channels"]["exoline"] = {"host": "extractor.example.invalid", "pla": 1, "ela": 2, "table_sha256": "a" * 64}
    bench.demo["write_by_family"] = {"setpoints": "exoline"}
    w = bench.profile["writes"]["supply_setpoint"]
    w["channels"].append("exoline")
    w["verify"] = {"tolerance": 0.2}
    d.objects["Demo.SupplySetpoint"] = "20.0"
    for step in ("encode", "decode"):
        d.codec.broken = step
        await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "supply_setpoint")
    d.codec.broken = ""
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    d.apply = lambda t, raw: d.objects.update({t.address: "odd"})
    r = await bench.guard.confirm(p.token)
    assert r.status == "contradicted" and bench.journal.get(r.batch_id).status == "contradicted"


@pytest.mark.parametrize("runs", [{100: (800, 900)}, {-1: (800,)}, {0: [800, 900, 0, 0]}, {0: (70000, 1, 0, 0)}, {0: (8.5, 9, 0, 0)},
                                  None, {"0": (800,)}, ValueError("x"), KeyError("x"), RuntimeError("x")])
async def test_custom_block_codec_that_misbehaves(bench, monkeypatch, runs):
    class Odd(WeeklyHhmm):
        def encode(self, q, content):
            if isinstance(runs, Exception):
                raise runs
            return runs
    codecs = {**BLOCK_CODECS, Odd.name: Odd()}
    load = Equipment.load
    monkeypatch.setattr(Equipment, "load", lambda *a: load(*a, codecs))
    await refused(bench.guard.prepare_block("demo", "schedule", {}), "schedule")
    assert not bench.guard.pending()


def test_codec_that_cannot_judge(bench):
    class Odd(WeeklyHhmm):
        params = {**WeeklyHhmm.params, "slots": lambda v: v > 0}

        def length(self, q):
            return "4"
    codecs = {**BLOCK_CODECS, Odd.name: Odd()}
    assert "claims '4' words" in " ".join(check_profile(bench.profile, codecs))
    bench.profile["blocks"]["schedule"]["params"]["slots"] = "4"
    assert "cannot judge" in " ".join(check_profile(bench.profile, codecs))


def test_other_documents_refused_cleanly(bench):
    bench.profile["blocks"]["schedule"]["owns"]["exoline"] = ["a{5000000000}"]
    assert "unreadable pattern" in problems(bench)
