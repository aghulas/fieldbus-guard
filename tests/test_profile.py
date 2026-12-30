"""Checks of profiles and site declarations, on the invented example."""
from __future__ import annotations

import copy
import hashlib
from pathlib import Path

import pytest

import fieldbus_guard.profile as CP
from fieldbus_guard.errors import InvalidDocument


def rights(*a):
    return vars(CP.rights(*a))


ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "examples/demo-extractor.json"
SHA = hashlib.sha256(PROFILE.read_bytes()).hexdigest()
SITE = ROOT / "examples/demo-site.json"


@pytest.fixture
def profile():
    return CP.read_json(PROFILE.read_bytes())


@pytest.fixture
def demo():
    return CP.read_json(SITE.read_bytes())["equipment"]["demo"]


def test_valid_example(profile, demo):
    assert CP.check_profile(profile) == []
    assert CP.check_site(CP.read_json(SITE.read_bytes())) == []
    d = rights(profile, SHA, demo)
    assert d["writes"]["supply_setpoint"]["limits"] == {"min": 17, "max": 22}
    assert d["closed"] == {"night_limit": "bound to be decided"}
    assert (d["blocks"], d["commands"]) == ({"schedule": "modbus"}, ("take_control", "stop"))


def w(pid, **k):
    return lambda d: d["writes"][pid].update(k)


def alias(d):
    d["points"]["alias"] = copy.deepcopy(d["points"]["service_stop"])
    d["writes"]["alias"] = dict(d["writes"]["acknowledge"])


def other_channel(d):
    """Write over BACnet the Modbus address of a forbidden point."""
    alias(d)
    d["points"]["alias"]["access"]["bacnet"] = {"object": "binary-value,1"}
    d["writes"]["alias"]["channels"] = ["bacnet"]


def declared_alias(d):
    d["points"]["night_limit"]["access"]["modbus"]["aliases"] = [60]
    d["points"]["hidden"] = copy.deepcopy(d["points"]["supply_setpoint"])
    d["points"]["hidden"]["access"] = {"modbus": {"table": "holding", "address": 60, "encoding": "u16"}}
    d["forbidden"]["hidden"] = {"reason": "attempted bypass"}


def second_word(d):
    """Writing the other register of a bounded airflow would get around the bound."""
    d["points"]["night_limit"]["access"]["modbus"]["address"] = 16


def exosocket(d):
    d["channels"]["exosocket"] = d["channels"]["exoline"]
    d["points"]["service_stop"]["access"]["exoline"] = {"signal": "Demo.ServiceStop"}
    d["points"]["night_limit"]["access"]["exosocket"] = {"signal": "demo.servicestop"}


def two_blocks(d):
    d["blocks"]["other"] = copy.deepcopy(d["blocks"]["schedule"])


def zone_through_a_third(d):
    """A point that is only read links the zones of two codecs."""
    d["points"]["hour"] = {"label": {"en": "Hour"}, "type": "number", "kind": "live", "unit": "h", "access": {"modbus": {"table": "holding", "address": 101, "encoding": "u16"}, "exoline": {"signal": "Clock.Heure"}}}
    d["blocks"]["other"] = {**copy.deepcopy(d["blocks"]["schedule"]), "owns": {"modbus": [{"table": "holding", "from": 200, "to": 231}], "exoline": ["Clock\\..*"]}}
    d["blocks"]["other"]["params"]["base"] = 200


def zone_over_bacnet(d):
    d["points"]["night_limit"]["access"] = {"modbus": {"table": "holding", "address": 101, "encoding": "u16"}, "bacnet": {"object": "analog-value,101"}}
    d["writes"]["night_limit"]["channels"] = ["bacnet"]


@pytest.mark.parametrize(("change", "expected"), [
    (w("supply_setpoint", limit={"max": 99}), "limit"),
    (lambda d: d["writes"]["supply_setpoint"].pop("limits"), "schema"),
    (lambda d: d["writes"]["supply_setpoint"].pop("channels"), "channels"),
    (lambda d: d["points"]["supply_setpoint"]["access"]["modbus"].update(words_per_unit=0), "schema"),
    (w("supply_setpoint", limits={"min": 26, "max": 15}), "inverted bounds"),
    (w("supply_setpoint", limits={"min": 15, "max": 60}), "wider than the device range"),
    (w("mode", allowed=["manual", "auto"]), "both allowed and forbidden"),
    (w("acknowledge", allowed=[1]), "is not a value of type boolean"),
    (w("acknowledge", restorable=True), "impulse"),
    (w("heater", channels=["bacnet"]), "without an address"),
    (lambda d: d["writes"].update(service_stop=d["writes"]["acknowledge"]), "both allowed and forbidden"),
    (alias, "of the forbidden point"),
    (other_channel, "of the forbidden point"),
    (declared_alias, "of the forbidden point"),
    (second_word, "write the same address"),
    (exosocket, "of the forbidden point"),
    (lambda d: d["points"]["service_stop"]["access"]["modbus"].update(table="holding", address=105, encoding="u16"), "covers the forbidden point"),
    (zone_over_bacnet, "owned by block"),
    (lambda d: d["blocks"]["schedule"].update(codec="unknown@99"), "unknown codec"),
    (lambda d: d["blocks"]["schedule"]["params"].update(base=0), "not exactly"),
    (lambda d: d["blocks"]["schedule"]["params"].update(slot=9), "parameters"),
    (lambda d: d["points"]["mode"]["access"]["modbus"]["codes"].update(auto=1.0), "schema"),
    (lambda d: d["points"]["mode"]["access"]["modbus"]["codes"].update(auto="01"), "schema"),
    (lambda d: d["points"]["mode"]["access"]["modbus"]["codes"].update(auto=65537), "schema"),
    (lambda d: d["points"]["mode"]["access"]["modbus"]["codes"].update(auto=1), "same code"),
    (lambda d: d["points"]["mode"]["access"]["bacnet"]["codes"].update(off=0), "impossible code"),
    (lambda d: d["points"]["acknowledge"]["access"]["modbus"].update(codes={"true": 0, "false": 0}), "same code"),
    (lambda d: d["points"]["supply_setpoint"]["access"]["bacnet"].update(object="analog-value,010"), "schema"),
    (lambda d: d["points"]["supply_setpoint"]["access"]["bacnet"].update(object="analog-value,10\n"), "schema"),
    (lambda d: d["points"]["supply_setpoint"]["access"]["bacnet"].update(object="multi-state-value,9"), "value_offset"),
    (lambda d: d["points"]["supply_setpoint"]["access"]["modbus"].update(address=20.0), "schema"),
    (lambda d: d["points"]["night_limit"]["access"]["modbus"].update(words_per_unit=float("inf")), "schema"),
    (w("supply_airflow", limits={"min": 0, "max": float("inf")}), "schema"),
    (w("supply_airflow", limits={"min": 0, "max": 1e300}), "does not fit in the register"),
    (w("heater", releasable=True), "over BACnet"),
    (lambda d: d["channels"]["modbus"].update(transport={"host": "unit.example.invalid"}), "schema"),
    (lambda d: d["points"]["mode"].update(secret=True), "is secret"),
    (lambda d: d.pop("software"), "schema"),
    (lambda d: d["blocks"]["schedule"].update(channels=["exoline"]), "only writes over Modbus"),
    (two_blocks, "owned twice"),
    (zone_through_a_third, "owned twice"),
    (lambda d: d["points"]["faults"]["flags"].update(fire=65536), "schema"),
    (lambda d: d["points"]["night_limit"]["access"]["modbus"].update(table="input"), "is not writable"),
    (lambda d: d["points"]["supply_setpoint"]["access"]["bacnet"].update(object="analog-input,10"), "is not writable"),
    (lambda d: d["points"]["supply_setpoint"]["access"]["bacnet"].update(object="multi-state-value,9", value_offset=1), "multi-state object"),
    (lambda d: d["points"]["night_limit"].update(kind="live"), "kind live"),
    (lambda d: d["commands"]["stop"]["set"].update(service_stop=True), "whitelist"),
    (lambda d: (d["points"]["night_limit"].update(device_range=[0, 50]), d["writes"]["night_limit"].pop("unbounded"), d["writes"]["night_limit"].update(allowed=[20, 90])), "outside the device range"),
    (lambda d: d["channels"]["bacnet"]["priority"].update(default=8, highest=12), "priority"),
    (lambda d: d["hold"].update(point="acknowledge", value=True), "is not held"),
    (lambda d: d["hold"].update(period_s=4), "schema"),
    (lambda d: d["hold"].update(max_duration_s=30), "shorter"),
    (lambda d: d["points"]["night_limit"]["access"]["modbus"].update(address=101), "owned by block"),
    (lambda d: d["points"]["night_limit"]["access"]["modbus"].update(address=13), "write the same address"),
    (lambda d: d["commands"]["stop"]["set"].update(supply_setpoint=40), "is outside"),
    (lambda d: d["commands"]["stop"]["set"].update(mode="manual"), "forbidden"),
    (lambda d: d["hold"].update(released_by=[]), "without stopping the hold"),
    (lambda d: d["sources"]["manual"].update(title="http://192.0.2.5/"), "network address"),
    (lambda d: d["sources"]["manual"].update(title="read on 192.0.2.6"), "network address"),
])
def test_profile_refused(profile, change, expected):
    change(profile)
    assert any(expected in p for p in CP.check_profile(profile)), CP.check_profile(profile)


@pytest.mark.parametrize(("change", "expected"), [
    ({"restrict": {"limits": {"supply_setpoint": {"min": 10, "max": 22}}}}, "widens"),
    ({"restrict": {"allowed": {"mode": ["manual"]}}}, "refuses"),
    ({"restrict": {"limits": {"service_stop": {"min": 0, "max": 1}}}}, "does not allow"),
    ({"wiring": {"heater_output": "other"}}, "unknown wiring"),
    ({"write": "bacnet"}, "without an address"),
    ({"write_by_family": {"unknown": "modbus"}}, "unknown family"),
    ({"write_by_family": {"mode": "bacnet"}}, "without an address"),
    ({"model_checked": "2026-02-31"}, "invalid date"),
    ({"model_checked": "9999-12-31"}, "future"),
    ({"channels": {"modbus": {"serial": {"device": "ttyUSB0", "baud": 9600}, "transport": "serial", "unit": 0}}}, "schema"),
    ({"channels": {"modbus": {"host": "a.invalid", "transport": "rtu_tcp", "unit": 0}}}, "schema"),
    ({"profile": {"id": "demo-extractor", "version": "0.2.0", "sha256": SHA}}, "version"),
    ({"channels": {"modbus": {}}}, "schema"),
])
def test_site_can_only_restrict(profile, demo, change, expected):
    with pytest.raises(InvalidDocument, match=expected):
        rights(profile, SHA, {**demo, **change})


def test_value_judged_as_written(profile):
    p, w1 = profile["points"]["supply_setpoint"], profile["writes"]["supply_setpoint"]
    f = {"reason": "test", "values": [20]}
    assert CP.why_refused(p, w1, f, 20.5, "modbus") is None
    for v in (20, 20.0, 20.04, 26.04, 14.96, float("nan"), float("inf"), "20", True, 10**400):
        assert CP.why_refused(p, w1, f, v, "modbus"), v
    clock = {"type": "time_of_day", "access": {"modbus": {"table": "holding", "address": 0, "encoding": "hhmm"}}}
    limits = {"limits": {"min": "06:00", "max": "20:00"}}
    assert CP.why_refused(clock, limits, None, "07:30", "modbus") is None
    assert CP.why_refused(clock, limits, None, "0\u0660:00", "modbus")


def test_site_bound_on_accepted_absence(profile, demo):
    profile["writes"]["night_limit"]["unbounded"]["status"] = "accepted"
    demo["restrict"]["limits"]["night_limit"] = {"min": 10, "max": 20}
    w1 = rights(profile, SHA, demo)["writes"]["night_limit"]
    assert w1["limits"] == {"min": 10, "max": 20} and CP.why_refused(profile["points"]["night_limit"], w1, None, 500, "modbus")


def test_unreadable_version(profile, demo):
    del profile["software"]
    profile["software_unreadable"] = "no version register"
    d = rights(profile, SHA, demo)
    assert not (d["writes"] or d["blocks"] or d["commands"])
    assert rights(profile, SHA, {**demo, "model_checked": "2026-12-30"})["writes"]


def test_publishable(profile):
    assert CP.check_publishable(profile) == []
    profile["sources"]["manual"]["rights"] = "to_check"
    assert CP.check_publishable(profile)


def test_fingerprint(profile, demo):
    with pytest.raises(InvalidDocument, match="fingerprint"):
        rights(profile, "0" * 64, demo)


def test_closed_by_default(profile, demo):
    assert "heater" in rights(profile, SHA, {**demo, "wiring": {}})["closed"]
    assert "heater" in rights(profile, SHA, {**demo, "variants": []})["closed"]
    none = rights(profile, SHA, {k: v for k, v in demo.items() if k != "write"})
    assert not (none["writes"] or none["blocks"] or none["commands"])
    # a site bound does not settle a bound to be decided
    bound = {"restrict": {"limits": {"night_limit": {"min": 10, "max": 20}}}}
    assert "night_limit" in rights(profile, SHA, {**demo, **bound})["closed"]


@pytest.mark.parametrize("text", [b'{"a": 1, "a": 2}', b'{"a": NaN}', b'{"a": Infinity}', b'{"a": 1e400}', b"{", b"\xff", b"[" * 200000])
def test_strict_json(text):
    with pytest.raises(InvalidDocument):
        CP.read_json(text)


def test_identity_required_to_write(profile, demo):
    del demo["identity"]
    with pytest.raises(InvalidDocument, match="identity"):
        rights(profile, SHA, demo)


def test_closed_by_the_site(profile, demo):
    d = rights(profile, SHA, {**demo, "restrict": {"closed": ["mode", "schedule"]}})
    assert d["closed"]["mode"] == "closed by the site"
    assert (d["blocks"], d["commands"]) == ({}, ())


def test_one_channel_per_family(profile, demo):
    demo["channels"]["bacnet"] = {"host": "extractor.example.invalid", "device_instance": 7}
    d = rights(profile, SHA, {**demo, "write": "bacnet"})
    assert set(d["writes"]) == {"supply_setpoint", "mode"} and not d["blocks"]
    d = rights(profile, SHA, {**demo, "write_by_family": {"setpoints": "bacnet"}})
    assert (d["writes"]["supply_setpoint"]["channel"], d["writes"]["mode"]["channel"]) == ("bacnet", "modbus")
    assert d["blocks"] == {"schedule": "modbus"}


def test_device_declared_once():
    for changed in ({"identity": "demo-0001"}, {"identity": "OTHER-1"}):      # same identity; same address
        site = CP.read_json(SITE.read_bytes())
        site["equipment"]["demo2"] = {**copy.deepcopy(site["equipment"]["demo"]), **changed}
        assert any("same device" in x for x in CP.check_site(site))


def test_two_controllers_behind_one_host():
    site = CP.read_json(SITE.read_bytes())
    base = site["equipment"].pop("demo")
    for i, ela in enumerate((1, 2)):
        link = {"host": "gateway.example.invalid", "pla": 1, "ela": ela, "table_sha256": "0" * 64}
        site["equipment"][f"cta{i}"] = {**base, "identity": f"DEMO-{i}", "channels": {"exoline": link}, "read": "exoline"}
    assert CP.check_site(site) == []
    site["equipment"]["cta1"]["channels"]["exoline"]["ela"] = 1
    assert any("same device" in x for x in CP.check_site(site))
    del site["equipment"]["cta1"]["channels"]["exoline"]["ela"]
    assert any("ela" in x for x in CP.check_site(site))


def test_forbidden_float_and_bound(profile):
    p, w1 = profile["points"]["supply_airflow"], profile["writes"]["supply_airflow"]
    assert CP.why_refused(p, w1, {"reason": "test", "values": [1000]}, 1000.00001, "modbus")
    assert CP.why_refused(p, {"limits": {"min": 0, "max": 26.1}}, None, 26.1, "modbus") is None


def test_four_number_version(profile):
    profile["software"] = ["1.2.3.4"]
    assert CP.check_profile(profile) == []
