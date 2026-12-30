"""The write path, on a simulated device that fails the way real ones do."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from conftest import Bench
from fieldbus_guard import DeviceBusy, DeviceInfo, DeviceLock, Refused, UnknownToken, WritesDisabled
from fieldbus_guard.executor import Change
from dataclasses import replace

AIR = {"supply_airflow": 1000, "extract_airflow": 1000}


async def refused(coro, text):
    with pytest.raises(Refused, match=text):
        await coro


async def test_write_and_restore(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21.04})
    assert bench.device.writes == []
    assert p.changes[0]["before"] == 20.0 and p.changes[0]["after"] == 21.0 and p.changes[0]["requested"] == 21.04
    r = await bench.guard.confirm(p.token)
    assert (r.status, r.outcomes[0].verified, bench.device.words["holding", 10]) == ("written", True, 210)
    p = await bench.guard.prepare_restore("demo", r.batch_id)
    assert (await bench.guard.confirm(p.token)).status == "written" and bench.device.words["holding", 10] == 200
    entries, bad = bench.journal.read()
    assert [e.status for e in entries] == ["written", "written"] and bad == 0
    assert oct(bench.journal.path.stat().st_mode)[-3:] == "600"


@pytest.mark.parametrize(("values", "text"), [
    ({"supply_setpoint": 23}, "outside 17 to 22"), ({"supply_setpoint": 22.04}, "outside"), ({"mode": "manual"}, "forbidden"),
    ({"service_stop": True}, "forbidden"), ({"faults": 0}, "whitelist"), ({"nothing": 1}, "whitelist"),
    ({"night_limit": 20}, "to be decided"), ({"supply_setpoint": 21, "mode": "manual"}, "forbidden"),
    ({"supply_setpoint": 20}, "nothing to change"), ({}, "nothing to write"), ({"supply_setpoint": True}, "type number"),
])
async def test_refused_at_preparation(bench, values, text):
    await refused(bench.guard.prepare_write("demo", values), text)
    assert not bench.guard.pending() and not bench.device.writes


async def test_token_used_once_even_at_the_same_time(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    got = await asyncio.gather(*(bench.guard.confirm(p.token) for _ in range(5)), return_exceptions=True)
    assert sum(not isinstance(g, Exception) for g in got) == 1 and len(bench.device.writes) == 1
    with pytest.raises(UnknownToken):
        await bench.guard.confirm(p.token)


@pytest.mark.parametrize("clock", ["time", "monotonic"])
async def test_token_expires_on_either_clock(bench, monkeypatch, clock):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    real = getattr(time, clock)
    monkeypatch.setattr(f"fieldbus_guard.guard.time.{clock}", lambda: real() + 601)
    with pytest.raises(UnknownToken):
        await bench.guard.confirm(p.token)


async def test_disabled_by_default_and_at_confirmation(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    bench.enabled = False
    with pytest.raises(WritesDisabled):
        await bench.guard.confirm(p.token)
    with pytest.raises(WritesDisabled):
        await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    assert bench.guard.cancel(p.token) and not bench.device.writes


async def test_one_change_and_nothing_is_written(bench):
    p = await bench.guard.prepare_write("demo", AIR)
    bench.device.words["holding", 14] += 1
    await refused(bench.guard.confirm(p.token), "extract_airflow changed")
    assert not bench.device.writes and bench.journal.read() == ([], 0)


async def test_value_already_in_place_is_watched(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 20, "mode": "off"})
    assert any("already holds" in w for w in p.warnings)
    bench.device.words["holding", 10] = 190
    await refused(bench.guard.confirm(p.token), "supply_setpoint changed")


async def test_condition_checked_at_both_steps(bench):
    p = await bench.guard.prepare_write("demo", AIR)
    bench.device.words["input", 5] = 1
    await refused(bench.guard.confirm(p.token), "faults")
    await refused(bench.guard.prepare_write("demo", AIR), "faults")
    bench.device.words["input", 5] = 0
    bench.device.unreadable.add(5)
    await refused(bench.guard.prepare_write("demo", AIR), "not readable")
    assert not bench.device.writes


async def test_warnings(bench):
    p = await bench.guard.prepare_write("demo", {"supply_airflow": 1000})
    assert any("changed together" in w for w in p.warnings)
    assert not (await bench.guard.prepare_write("demo", {"heater": "off"})).warnings
    bench.device.words["input", 0] = 100
    assert any("may be cold" in w for w in (await bench.guard.prepare_write("demo", {"heater": "off"})).warnings)
    bench.device.unreadable.add(0)
    assert any("not readable" in w for w in (await bench.guard.prepare_write("demo", {"heater": "off"})).warnings)


@pytest.mark.parametrize(("mode", "status", "states", "sent"), [
    ("lost", "partial", ["written", "not_written"], 1),
    ("crash", "partial", ["written", "not_written"], 1),
    ("dropped", "undetermined", ["undetermined", "not_written"], 1),
    ("refused", "failed", ["not_written", "not_written"], 1),
    ("ignored", "contradicted", ["written", "written"], 2),
])
async def test_transport_failures(bench, mode, status, states, sent):
    p = await bench.guard.prepare_write("demo", AIR)
    bench.device.fail[1] = mode
    r = await bench.guard.confirm(p.token)
    assert (r.status, [o.state for o in r.outcomes], len(bench.device.writes)) == (status, states, sent)
    assert r.errors and bench.journal.get(r.batch_id).status == status


async def test_lost_answer_and_no_read_back(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    bench.device.fail[1] = "lost"
    apply = bench.device.apply

    def then_down(t, raw):
        apply(t, raw)
        bench.device.down = True
    bench.device.apply = then_down
    r = await bench.guard.confirm(p.token)
    assert r.status == "undetermined" and r.outcomes[0].verified is None
    bench.device.down, bench.device.apply = False, apply
    p = await bench.guard.prepare_restore("demo", r.batch_id)      # the journal still knows the previous value
    assert (await bench.guard.confirm(p.token)).status == "written" and bench.device.words["holding", 10] == 200


async def test_no_journal_no_write(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    bench.journal.path.mkdir()
    await refused(bench.guard.confirm(p.token), "journal")
    assert not bench.device.writes


async def test_result_not_logged(bench, monkeypatch):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})

    def full(*_a):
        raise OSError("disk full")
    monkeypatch.setattr(bench.journal, "result", full)
    r = await bench.guard.confirm(p.token)
    assert not r.logged and any("disk full" in e for e in r.errors)
    assert bench.journal.get(r.batch_id).status == "undetermined"


async def test_cancelled_caller_keeps_the_lock(bench):
    p = await bench.guard.prepare_write("demo", AIR)
    q = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    bench.device.fail[1] = "hang"
    call = asyncio.create_task(bench.guard.confirm(p.token))
    await bench.device.hanging.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    with pytest.raises(DeviceBusy):
        await bench.guard.confirm(q.token)
    bench.device.release.set()
    while bench.executor._running:
        await asyncio.sleep(0)
    assert len(bench.device.writes) == 1                             # the second write never started
    assert bench.journal.read()[0][0].status == "partial"
    assert (await bench.guard.confirm(q.token)).status == "written"  # the token survived, the lock is free


async def test_another_device_version_or_declaration(bench):
    ok = bench.device.info
    for info, text in ((DeviceInfo("1.0", "OTHER"), "this device is"), (DeviceInfo("2.0", "DEMO-0001"), "not covered"),
                       (DeviceInfo(None, "DEMO-0001"), "cannot be read")):
        bench.device.info = ok
        p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
        bench.device.info = info
        await refused(bench.guard.confirm(p.token), text)
        await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), text)
    bench.device.info = DeviceInfo("1.0", None)
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    assert any("does not say who it is" in w for w in p.warnings)
    bench.demo["channels"]["modbus"]["host"] = "elsewhere.example.invalid"
    await refused(bench.guard.confirm(p.token), "changed since the preparation")
    assert not bench.device.writes


async def test_forged_batch(bench):
    eq = bench.resolve("demo")
    good = await bench.executor.plan_write(eq, {"supply_setpoint": 21})
    c = good.changes[0]
    for forged in (replace(c, after=(990,)), replace(c, value=99, after=(990,)), replace(c, item="service_stop"),
                   replace(c, target=replace(c.target, address=20)), replace(c, impulse=True), replace(c, after=None),
                   Change("schedule", replace(c.target, address=10), (210,), block=True)):
        with pytest.raises(Refused):
            await bench.executor.execute(eq, replace(good, changes=(forged,)))
    assert not bench.device.writes


async def test_impulse(bench):
    p = await bench.guard.prepare_write("demo", {"acknowledge": True})
    r = await bench.guard.confirm(p.token)
    assert r.status == "written" and r.outcomes[0].verified is None and "impulse" in r.outcomes[0].note
    await refused(bench.guard.prepare_restore("demo", r.batch_id), "not restorable")


async def test_command(bench):
    p = await bench.guard.prepare_command("demo", "stop")
    assert (await bench.guard.confirm(p.token)).status == "written" and bench.device.words["holding", 20] == 0
    await refused(bench.guard.prepare_command("demo", "explode"), "unknown command")


async def test_schedule(bench):
    day = {"operation": {"1": [["08:00", "12:00"], ["13:00", "24:00"]], "holiday": []}}
    bench.device.words["holding", 128] = 900
    bench.device.words["holding", 129] = 1000
    p = await bench.guard.prepare_block("demo", "schedule", day)
    r = await bench.guard.confirm(p.token)
    w = bench.device.words
    assert r.status == "written" and [w["holding", a] for a in (100, 101, 102, 103, 128, 129)] == [800, 1200, 1300, 2400, 0, 0]
    p = await bench.guard.prepare_restore("demo", r.batch_id)
    assert (await bench.guard.confirm(p.token)).status == "written" and w["holding", 128] == 900 and w["holding", 100] == 0
    for content, text in (({"operation": {"8": []}}, "unknown day"), ({"operation": {"1": [["12:00", "08:00"]]}}, "not after"),
                          ({"operation": {"1": [["08:00", "12:00"], ["11:00", "13:00"]]}}, "overlap"), ({}, "expected"),
                          ({"operation": {"1": [["8:00", "12:00"]]}}, "a slot is"), ({"x": {"1": []}}, "unknown channel")):
        await refused(bench.guard.prepare_block("demo", "schedule", content), text)


async def test_periods(bench):
    b = bench.profile["blocks"]["holidays"] = {**bench.profile["blocks"]["schedule"], "codec": "periods-mmdd@1", "replaces": "all"}
    b["params"], b["owns"] = {"base": 200, "periods": 24, "empty": 101}, {"modbus": [{"table": "holding", "from": 200, "to": 247}]}
    for a in range(200, 248):
        bench.device.words["holding", a] = 101
    bench.device.fail[1] = "lost"
    p = await bench.guard.prepare_block("demo", "holidays", [["12-19", "12-31"]])
    assert p.changes[0]["before"] == []
    r = await bench.guard.confirm(p.token)
    assert r.status == "written" and bench.device.words["holding", 201] == 1231
    p = await bench.guard.prepare_restore("demo", r.batch_id)
    assert (await bench.guard.confirm(p.token)).status == "written" and bench.device.words["holding", 200] == 101
    for bad in ([["01-01", "01-01"]], [["02-30", "03-01"]], [["12-19"]], [["12-19", "12-31"]] * 25):
        await refused(bench.guard.prepare_block("demo", "holidays", bad), "holidays")


async def test_restore_is_checked_like_a_write(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21, "mode": "off"})
    r = await bench.guard.confirm(p.token)
    bench.device.words["holding", 10] = 190
    p = await bench.guard.prepare_restore("demo", r.batch_id)
    assert any("changed again" in w for w in p.warnings)
    bench.demo["restrict"]["closed"] = ["mode"]
    await refused(bench.guard.prepare_restore("demo", r.batch_id), "as a whole or not at all.*closed by the site")
    del bench.demo["restrict"]["closed"]
    bench.demo["restrict"]["limits"]["supply_setpoint"] = {"min": 21, "max": 22}
    await refused(bench.guard.prepare_restore("demo", r.batch_id), "outside 21 to 22")
    bench.demo["identity"] = "DEMO-0002"
    bench.device.info = DeviceInfo("1.0", "DEMO-0002")
    await refused(bench.guard.prepare_restore("demo", r.batch_id), "another device")
    await refused(bench.guard.prepare_restore("demo", "0" * 32), "not in the journal")


async def test_doctored_journal(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    r = await bench.guard.confirm(p.token)
    text = bench.journal.path.read_text()
    for a, b, why in (('"before": [200]', '"before": [990]', "outside"), ('"address": 10', '"address": 20', "elsewhere"),
                      ('"item": "supply_setpoint"', '"item": "service_stop"', "forbidden"), ('"before": [200]', '"before": 7', "meaning"),
                      ('"before": [200]', '"before": null', "releasing"), ('"changes": [', '"changes": [3, ', "damaged")):
        assert a in text
        bench.journal.path.write_text(text.replace(a, b, 1))
        await refused(bench.guard.prepare_restore("demo", r.batch_id), why)


async def test_bacnet_priority(bench):
    bench.over_bacnet()
    bench.profile["writes"]["supply_setpoint"]["releasable"] = True
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21.1})
    r = await bench.guard.confirm(p.token)
    assert r.status == "written" and bench.device.slots["analog-value,10", 12] == pytest.approx(21.1)
    p = await bench.guard.prepare_restore("demo", r.batch_id)          # the slot was empty: restoring releases it
    assert p.changes[0]["after"] == "(released)"
    assert (await bench.guard.confirm(p.token)).status == "written" and bench.device.slots["analog-value,10", 12] is None
    bench.device.slots["analog-value,10", 8] = 18.0
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    r = await bench.guard.confirm(p.token)
    assert r.status == "contradicted" and "higher priority" in r.outcomes[0].note
    p = await bench.guard.prepare_release("demo", ["supply_setpoint"])
    assert (await bench.guard.confirm(p.token)).status == "written"
    await refused(bench.guard.prepare_release("demo", ["mode"]), "releasing is not allowed")
    p = await bench.guard.prepare_write("demo", {"mode": "off"})
    r = await bench.guard.confirm(p.token)
    assert r.status == "written"
    await refused(bench.guard.prepare_restore("demo", r.batch_id), "releasing is not allowed")


async def test_ordered_points(bench):
    w = bench.profile["writes"]
    bench.profile["linked"] = [{"rule": "ordered", "points": ["supply_airflow", "extract_airflow"], "effect": "refuse"}]
    p = await bench.guard.prepare_write("demo", {"supply_airflow": 2000, "extract_airflow": 2500})
    await bench.guard.confirm(p.token)
    assert [t.address for t, _ in bench.device.writes] == [14, 12]        # the upper one first
    p = await bench.guard.prepare_write("demo", {"extract_airflow": 600, "supply_airflow": 600})
    await bench.guard.confirm(p.token)
    assert [t.address for t, _ in bench.device.writes[2:]] == [12, 14]    # the lower one first
    await refused(bench.guard.prepare_write("demo", {"supply_airflow": 700}), "increasing order")
    assert w["supply_airflow"]["family"] == "airflow"


async def test_injected_conditions(tmp_path):
    age, window = [None], [False]
    b = Bench(tmp_path, backup_age_h=lambda eq: age[0], in_agreed_window=lambda eq: window[0])
    b.profile["writes"]["supply_setpoint"]["requires"] = [{"backup_max_age_h": 24}, {"agreed_window": True}]
    await refused(b.guard.prepare_write("demo", {"supply_setpoint": 21}), "backup_max_age_h.*agreed_window")
    age[0], window[0] = 3, True
    p = await b.guard.prepare_write("demo", {"supply_setpoint": 21})
    window[0] = False
    await refused(b.guard.confirm(p.token), "agreed_window")
    plain = Bench(tmp_path)
    plain.profile = b.profile
    await refused(plain.guard.prepare_write("demo", {"supply_setpoint": 21}), "backup_max_age_h")


async def test_check_current_and_verify(bench):
    w = bench.profile["writes"]["supply_setpoint"]
    w["check_current"] = True
    bench.device.words["holding", 10] = 900
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "address may be wrong")
    bench.device.words["holding", 10] = 200
    w["verify"] = {"tolerance": 0.2}
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    apply = bench.device.apply
    bench.device.apply = lambda t, raw: apply(t, (raw[0] + 1,))           # the device rounds in its own way
    assert (await bench.guard.confirm(p.token)).status == "written"
    w["verify"] = {"impossible": "write only"}
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 20})
    r = await bench.guard.confirm(p.token)
    assert r.status == "written" and r.outcomes[0].verified is None


async def test_private_table_channel(bench):
    class Codec:
        def encode(self, point, access, value):
            return f"{value:.1f}"

        def decode(self, point, access, raw):
            return float(raw)
    d = bench.device
    bench.demo["channels"]["exoline"] = {"host": "extractor.example.invalid", "pla": 1, "ela": 2, "table_sha256": "a" * 64}
    bench.demo["write_by_family"] = {"setpoints": "exoline"}
    bench.profile["writes"]["supply_setpoint"]["channels"].append("exoline")
    d.objects["Demo.SupplySetpoint"] = "20.0"
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "how to encode")
    d.codec = Codec()
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "private table is not the one")
    d.info = DeviceInfo("1.0", "DEMO-0001", "a" * 64)
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 22.04}), "outside")
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    assert "exoline" in p.changes[0]["address"]
    assert (await bench.guard.confirm(p.token)).status == "written" and d.objects["Demo.SupplySetpoint"] == "21.0"


async def test_secret(bench):
    bench.profile["points"]["supply_setpoint"]["secret"] = True
    await refused(bench.guard.prepare_write("demo", {"supply_setpoint": 21}), "secret")
    assert await bench.resolve("demo").read(["supply_setpoint", "mode"]) == {"supply_setpoint": "(secret)", "mode": "auto"}


async def test_lock_between_processes(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    code = f"from fieldbus_guard import DeviceLock; import sys\nassert DeviceLock({str(bench.tmp / 'locks')!r}, ' demo-0001').acquire(); print('held', flush=True); sys.stdin.read()"
    other = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert other.stdout.readline() == b"held\n"
    with pytest.raises(DeviceBusy):
        await bench.guard.confirm(p.token)
    other.kill()
    other.communicate()
    assert (await bench.guard.confirm(p.token)).status == "written"


async def test_killed_between_intent_and_result(bench):
    code = textwrap.dedent(f"""
        import asyncio, os, signal, sys, pathlib
        sys.path.insert(0, {os.path.dirname(__file__)!r})
        from conftest import Bench
        b = Bench(pathlib.Path({str(bench.tmp)!r}))
        async def main():
            p = await b.guard.prepare_write("demo", {{"supply_setpoint": 21}})
            b.device.apply = lambda *a: os.kill(os.getpid(), signal.SIGKILL)
            await b.guard.confirm(p.token)
        asyncio.run(main())""")
    assert subprocess.run([sys.executable, "-c", code]).returncode == -signal.SIGKILL
    [e], bad = bench.journal.read()
    assert (e.status, e.state(0), bad) == ("undetermined", "undetermined", 0)
    bench.device.words["holding", 10] = 210                               # it had been applied after all
    p = await bench.guard.prepare_restore("demo", e.id)
    assert (await bench.guard.confirm(p.token)).status == "written" and bench.device.words["holding", 10] == 200


async def test_truncated_line(bench):
    p = await bench.guard.prepare_write("demo", {"supply_setpoint": 21})
    bench.journal.path.write_text('{"record": "intent", "id": "x", "chan')
    await bench.guard.confirm(p.token)
    entries, bad = bench.journal.read()
    assert [e.status for e in entries] == ["written"] and bad == 1
    for line in bench.journal.path.read_text().splitlines()[1:]:
        json.loads(line)


def test_lock_not_reentrant(tmp_path):
    a, b = DeviceLock(tmp_path, "x"), DeviceLock(tmp_path, "X ")
    assert a.acquire() and not a.acquire() and not b.acquire()
    a.release()
    assert b.acquire()
