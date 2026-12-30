"""What counts as proof, which device answers, and what a batch leaves behind. Each case was found by trying."""
from __future__ import annotations

import asyncio

import pytest

from conftest import Bench
from fieldbus_guard import BackendError, DeviceInfo, Refused, WritesDisabled
from fieldbus_guard.backend import Reading
from fieldbus_guard.codecs import BacnetCodec
from fieldbus_guard.testing import SimulatedDevice

AIR = {"supply_airflow": 1000, "extract_airflow": 1000}


async def refused(coro, text):
    with pytest.raises(Refused, match=text):
        await coro


async def write(bench, values):
    p = await bench.guard.prepare_write("demo", values)
    return await bench.guard.confirm(p.token)


@pytest.mark.parametrize(("mode", "status"), [("dropped", "undetermined"), ("ignored", "unverified")])
async def test_tolerance_is_no_proof_when_nothing_moved(bench, mode, status):
    bench.profile["writes"]["supply_setpoint"]["verify"] = {"tolerance": 0.2}
    bench.device.words["holding", 10] = 209
    bench.device.fail[1] = mode
    r = await write(bench, {"supply_setpoint": 21})
    assert r.status == status and r.outcomes[0].verified is None


@pytest.mark.parametrize(("mode", "status"), [("dropped", "undetermined"), ("ignored", "contradicted"), (None, "written")])
async def test_tolerance_looks_at_the_priority_slot(bench, mode, status):
    bench.over_bacnet()
    bench.profile["writes"]["supply_setpoint"]["verify"] = {"tolerance": 0.2}
    bench.device.objects["analog-value,10"] = 21.0                  # the default already shows the wanted value
    bench.device.fail[1] = mode
    assert (await write(bench, {"supply_setpoint": 21})).status == status


def two_devices(bench):
    """Modbus and BACnet lead to different devices."""
    other = SimulatedDevice(identity="OTHER")
    other.objects |= bench.device.objects

    def resolve(name):
        eq = bench.resolve(name)
        eq._connect = lambda channel, *_: other if channel == "bacnet" else bench.device
        return eq
    bench.guard._resolve = resolve
    return other


async def test_every_channel_used_is_identified(bench):
    bench.over_bacnet()
    bench.demo["write"] = "modbus"
    bench.profile["points"]["faults"]["access"] = {"bacnet": {"object": "analog-value,5"}}
    other = two_devices(bench)
    other.objects["analog-value,5"] = 0
    await refused(bench.guard.prepare_write("demo", AIR), "bacnet: this device is 'OTHER'")
    other.info = DeviceInfo("9", "DEMO-0001")
    await refused(bench.guard.prepare_write("demo", AIR), "'9' is not covered")
    other.info = DeviceInfo("1.0", "DEMO-0001")
    bench.device.info = DeviceInfo(None, None)                      # the right answer of one channel proves nothing for the other
    p = await bench.guard.prepare_write("demo", AIR)
    assert any(w.startswith("modbus: the device does not say who it is") for w in p.warnings)
    assert any(w.startswith("modbus: the device does not say its software") for w in p.warnings)


@pytest.mark.parametrize("delay", [0.05, 30])
def test_shutdown_before_the_read_back(tmp_path, delay):
    b = Bench(tmp_path)
    b.profile["writes"]["supply_setpoint"]["verify"] = {"delay_s": delay}

    async def main():
        p = await b.guard.prepare_write("demo", {"supply_setpoint": 21})
        task = asyncio.create_task(b.guard.confirm(p.token))
        while not b.device.writes:
            await asyncio.sleep(0)
        return task
    asyncio.run(main())
    assert b.journal.read()[0][0].status == "unverified"


async def test_delay_kept_after_the_caller_gave_up(bench):
    bench.profile["writes"]["supply_setpoint"]["verify"] = {"delay_s": 0.3}
    apply = bench.device.apply
    bench.device.apply = lambda t, raw: asyncio.get_running_loop().call_later(0.1, apply, t, raw)
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.02):
            await bench.guard.confirm(p.token)
    while bench.executor._running:
        await asyncio.sleep(0.01)
    assert bench.journal.read()[0][0].status == "written"


async def test_contradiction_shows_in_a_partial_batch(bench):
    bench.device.fail = {1: "ignored", 2: "refused"}
    assert (await write(bench, AIR)).status == "contradicted"


@pytest.mark.parametrize("already", [False, True])
async def test_restoring_half_a_batch_of_linked_points(bench, already):
    bench.profile["linked"][0]["effect"] = "refuse"
    if already:                                                    # the second point already holds the value
        bench.device.words["holding", 14], bench.device.words["holding", 15] = 0x447A, 0
    else:
        bench.device.fail[2] = "refused"
    r = await write(bench, AIR)
    assert r.status == ("written" if already else "partial")
    p = await bench.guard.prepare_restore("demo", r.batch_id)
    assert [c["item"] for c in p.changes] == ["supply_airflow"]
    second = bench.device.words["holding", 14]
    assert (await bench.guard.confirm(p.token)).status == "written"
    assert bench.device.words["holding", 12] == 0x44BB and bench.device.words["holding", 14] == second


async def test_news_at_confirmation_stop_the_write(bench):
    p = await bench.guard.prepare_write("demo", {"heater": "off"})
    bench.device.words["input", 0] = 65436
    await refused(bench.guard.confirm(p.token), "did not say this.*may be cold")
    p = await bench.guard.prepare_write("demo", {"heater": "off"})
    bench.device.info = DeviceInfo("1.0", None)
    await refused(bench.guard.confirm(p.token), "does not say who it is")
    assert not bench.device.writes


async def test_overridden_is_not_already_there(bench):
    bench.over_bacnet()
    bench.device.slots |= {("analog-value,10", 12): 21.0, ("analog-value,10", 8): 18.0}
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "overridden by a higher priority; in use: 18")
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21, "mode": "off"})
    assert any("overridden" in w for w in p.warnings)


async def test_restoring_over_the_command_of_someone_else(bench):
    bench.over_bacnet()
    bench.profile["writes"]["supply_setpoint"]["releasable"] = True
    r = await write(bench, {"supply_setpoint": 21})
    bench.device.slots["analog-value,10", 12] = 18.0
    p = await bench.guard.prepare_restore("demo", r.batch_id)
    assert any("changed again" in w for w in p.warnings)
    p = await bench.guard.prepare_release("demo", ["supply_setpoint", "supply_setpoint"])
    assert len(p.changes) == 1
    r = await bench.guard.confirm(p.token)
    bench.device.slots["analog-value,10", 12] = 19.0
    p = await bench.guard.prepare_restore("demo", r.batch_id)
    assert any("changed again" in w for w in p.warnings)


@pytest.mark.parametrize("existing", [False, True])
async def test_no_trace_of_what_was_not_logged_for_good(bench, monkeypatch, existing):
    if existing:
        await write(bench, {"mode": "off"})
    before, sent = bench.journal.read(), len(bench.device.writes)
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})

    def broken(_fd):
        raise OSError("disk error")
    monkeypatch.setattr("fieldbus_guard.journal._sync", broken)
    await refused(bench.guard.confirm(p.token), "disk error")
    assert bench.journal.read() == before and len(bench.device.writes) == sent


async def test_disabled_during_the_checks(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    read = bench.device.read

    async def and_disable(targets):
        bench.enabled = False
        return await read(targets)
    bench.device.read = and_disable
    with pytest.raises(WritesDisabled):
        await bench.guard.confirm(p.token)
    assert not bench.device.writes and bench.journal.read() == ([], 0)


async def test_what_cannot_be_undone_is_said(bench):
    p = await bench.guard.prepare_write("demo", {"acknowledge": True, "supply_setpoint": 21})
    assert any("cannot be restored afterwards: acknowledge" in w for w in p.warnings)
    assert not (await bench.guard.prepare_write("demo", {"supply_setpoint": 21})).warnings


async def test_a_batch_is_executed_once(bench):
    eq = bench.resolve("demo")
    batch = await bench.executor.plan_write(eq, {"acknowledge": True})
    await bench.executor.execute(eq, batch)
    await refused(bench.executor.execute(eq, batch), "already executed")
    assert len(bench.device.writes) == 1


@pytest.mark.parametrize(("mode", "status"), [("dropped", "undetermined"), ("ignored", "unverified")])
async def test_another_priority_moving_proves_nothing(bench, mode, status):
    bench.over_bacnet()
    bench.profile["writes"]["supply_setpoint"]["verify"] = {"tolerance": 0.2}
    slots = bench.device.slots
    slots |= {("analog-value,10", 12): 20.9, ("analog-value,10", 8): 18.0}
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    assert any("no effect until" in w for w in p.warnings)
    write_ = bench.device.write

    async def meanwhile(t, raw):
        slots["analog-value,10", 8] = None
        await write_(t, raw)
    bench.device.write, bench.device.fail[1] = meanwhile, mode
    assert (await bench.guard.confirm(p.token)).status == status


async def test_an_overridden_write_is_judged_on_what_remains_in_use(bench):
    bench.over_bacnet()
    p = bench.profile
    for i, n in ((12, "supply_airflow"), (14, "extract_airflow")):
        p["points"][n]["access"]["bacnet"] = {"object": f"analog-value,{i}"}
        p["writes"][n]["channels"].append("bacnet")
        bench.device.objects[f"analog-value,{i}"] = 1500.0
    p["linked"] = [{"rule": "ordered", "points": ["supply_airflow", "extract_airflow"], "effect": "refuse"}]
    values = {"supply_airflow": 600, "extract_airflow": 1000}
    ok = await bench.guard.prepare_write("demo", values)
    bench.device.slots["analog-value,12", 8] = 1500.0
    await refused(bench.guard.prepare_write("demo", values), "increasing order")
    await refused(bench.guard.confirm(ok.token), "supply_airflow changed")


@pytest.mark.parametrize(("mode", "value", "text"), [(2, 120, "outside"), (1, 200, "forbidden")])
async def test_a_restore_bound_to_fail_is_announced(bench, mode, value, text):
    bench.device.words["holding", 20], bench.device.words["holding", 10] = mode, value
    p = await bench.guard.prepare_write("demo", {"mode": "off", "supply_setpoint": 21})
    assert any("cannot be restored afterwards" in w and text in w for w in p.warnings)


async def test_unrelated_point_does_not_block_a_restore(bench):
    r = await write(bench, {"supply_setpoint": 21, "heater": "auto"})
    bench.device.unreadable.add(21)
    p = await bench.guard.prepare_restore("demo", r.batch_id)
    assert (await bench.guard.confirm(p.token)).status == "written"


async def test_rounding_by_the_device_is_not_a_change_by_someone(bench):
    bench.profile["writes"]["supply_setpoint"]["verify"] = {"tolerance": 0.2}
    apply = bench.device.apply
    bench.device.apply = lambda t, raw: apply(t, (raw[0] + 1,))
    r = await write(bench, {"supply_setpoint": 21})
    assert r.status == "written" and not (await bench.guard.prepare_restore("demo", r.batch_id)).warnings


async def test_directory_synced_until_it_works(bench, monkeypatch):
    real, calls = bench.journal._sync_directory, []

    def sync():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk error")
        real()
    monkeypatch.setattr(bench.journal, "_sync_directory", sync)
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    await refused(bench.guard.confirm(p.token), "disk error")
    assert (await write(bench, {"supply_setpoint": 21})).status == "written" and len(calls) == 2


async def test_a_batch_is_executed_once_across_executors(bench):
    eq = bench.resolve("demo")
    batch = await bench.executor.plan_write(eq, {"acknowledge": True})
    await bench.executor.execute(eq, batch)
    await refused(Bench(bench.tmp).executor.execute(eq, batch), "already executed")


@pytest.mark.parametrize("error", [TimeoutError, OSError, ValueError("x"), BackendError("x"), AttributeError("x")])
@pytest.mark.parametrize("where", ["identify", "read"])
@pytest.mark.parametrize("confirming", [False, True])
async def test_any_error_before_the_first_write_says_so(bench, error, where, confirming):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})

    async def broken(*_a):
        raise error
    monkey = bench.device.__dict__
    monkey[where] = broken
    await refused(bench.guard.confirm(p.token) if confirming else bench.guard.prepare_write("demo", {"supply_setpoint": 21}),
                  "nothing was written")
    del monkey[where]
    assert not bench.device.writes and bench.journal.read() == ([], 0)
    assert (await write(bench, {"supply_setpoint": 21})).status == "written"        # the lock is free


async def test_transport_that_does_not_open(bench):
    def connect(*_a):
        raise OSError("no route")
    bench.guard._resolve = lambda name: _with(bench.resolve(name), connect)
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "no route")


def _with(eq, connect):
    eq._connect = connect
    return eq


async def test_lock_that_cannot_be_taken(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    bench.executor.lock_dir.write_text("not a directory")
    await refused(bench.guard.confirm(p.token), "lock.*nothing was written")
    bench.executor.lock_dir.unlink()
    assert (await bench.guard.confirm(p.token)).status == "written"                 # the token was not used


async def test_provider_that_fails(tmp_path):
    def broken(_eq):
        raise RuntimeError("x")
    b = Bench(tmp_path, backup_age_h=broken)
    b.profile["writes"]["supply_setpoint"]["requires"] = [{"backup_max_age_h": 24}]
    await refused(b.guard.prepare_write("demo", {"supply_setpoint": 21}), "nothing was written")


@pytest.mark.parametrize("answer", [None, {}, 7])
async def test_read_back_without_meaning(bench, answer):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    read = bench.device.read

    async def odd(targets):
        return answer if bench.device.writes else await read(targets)
    bench.device.read = odd
    assert (await bench.guard.confirm(p.token)).status == "unverified"


def airflows_over_bacnet(bench, supply, extract):
    bench.over_bacnet()
    p = bench.profile
    for i, n, v in ((12, "supply_airflow", supply), (14, "extract_airflow", extract)):
        p["points"][n]["access"]["bacnet"] = {"object": f"analog-value,{i}"}
        p["writes"][n]["channels"].append("bacnet")
        bench.device.objects[f"analog-value,{i}"] = v
    p["linked"] = [{"rule": "ordered", "points": ["supply_airflow", "extract_airflow"], "effect": "refuse"}]


async def test_an_overridden_write_is_also_judged_on_what_it_will_become(bench):
    airflows_over_bacnet(bench, 1500.0, 1500.0)
    slots = bench.device.slots
    slots |= {("analog-value,12", 8): 1500.0, ("analog-value,14", 8): 1500.0}
    await refused(bench.guard.prepare_write("demo", {"supply_airflow": 3000, "extract_airflow": 500}), "increasing order")
    # already commanded, but not in use yet: it counts too
    slots["analog-value,14", 12] = 600.0
    await refused(bench.guard.prepare_write("demo", {"supply_airflow": 900, "extract_airflow": 600}), "increasing order")
    slots["multi-state-value,20", 8] = 3
    bench.profile["writes"]["supply_setpoint"]["requires"] = [{"point": "mode", "in": ["auto"]}]
    await refused(bench.guard.prepare_write("demo", {"mode": "off", "supply_setpoint": 21}), "condition")
    assert not bench.device.writes


async def test_the_announced_way_back_is_the_real_one(bench):
    airflows_over_bacnet(bench, 1000.0, 1500.0)
    bench.device.slots |= {("analog-value,12", 12): 2000.0, ("analog-value,12", 8): 600.0}
    p = await bench.guard.prepare_write("demo", {"supply_airflow": 900})
    assert any("cannot be restored afterwards" in w for w in p.warnings)
    r = await bench.guard.confirm(p.token)
    await refused(bench.guard.prepare_restore("demo", r.batch_id), "increasing order")


@pytest.mark.parametrize("offset", [None, 273, -40])
async def test_thresholds_as_the_channel_of_the_sensor_holds_them(bench, offset):
    bench.over_bacnet()
    access = {"object": "analog-input,1"} | ({"value_offset": offset} if offset else {})
    bench.profile["points"]["sensor"] = {"label": {"en": "x"}, "type": "number", "kind": "live", "unit": "", "access": {"bacnet": access}}
    point = bench.profile["points"]["sensor"]
    bench.device.objects["analog-input,1"] = BacnetCodec().encode(point, {**access, "object": "analog-value,1"}, 26.1)
    w = bench.profile["writes"]["supply_setpoint"]
    for q in ({"max": 26.1}, {"min": 26.1}, {"in": [26.1]}):
        q = {"point": "sensor", **q}
        w |= {"requires": [q], "warns": [{"when": q, "message": {"en": "DANGER"}}]}
        assert any("DANGER" in x for x in (await bench.guard.prepare_write("demo", {"supply_setpoint": 21})).warnings)
    w["requires"] = [{"point": "sensor", "max": 26.0999}]
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "condition")


async def test_a_late_value_is_not_called_an_override(bench):
    bench.over_bacnet()
    get = bench.device._get
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    bench.device._get = lambda t: Reading(20.0, 21.0, False) if bench.device.writes else get(t)
    r = await bench.guard.confirm(p.token)
    assert r.status == "contradicted" and r.outcomes[0].note == "the device shows another value"
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "but the device shows another value")
