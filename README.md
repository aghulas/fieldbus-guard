# fieldbus-guard

Guarded writes to building equipment (ventilation units, extractors, controllers), whatever the field bus.

The library knows no protocol, no assistant, no message broker and no home automation platform. It takes three things: a
**profile** (what a model of equipment exposes, and what may be written to it), a **site declaration** (addresses, wiring,
restrictions) and a **backend** per channel (your Modbus, BACnet or EXOline transport). It gives back one way to write:

1. **prepare**: reads the device, checks the request, returns a preview and a token. Nothing is sent.
2. a person reads the preview and agrees;
3. **confirm**: checks everything again on fresh values, writes, reads back, logs.

> **Alpha.** Tested on simulated equipment only. It is a safety net against mistakes, not a certified safety function,
> and not an access control: whoever can run code next to it can go around it. Never rely on it to protect people.

## What it guarantees, as long as every write goes through it

- **Closed by default.** Only the points of `writes` can be written, over the channels they name. A prohibition wins on
  every channel, also when two points share an address under different names. Writing is off until the application enables it.
- **A bound or a reason.** Values are judged as requested *and* as the device will hold them after rounding. A bound
  "to be decided" keeps the point closed. A site can restrict a right, never widen it.
- **The right device.** One lock per physical identity. Every channel used, even only to read a condition, is asked for its
  identity, software version and private table: a wrong answer means no write, no answer is said in the preview.
- **All or nothing before sending.** The whole batch and its conditions are read again under the lock; one difference, or one
  warning the preview did not show, and nothing is written. Conditions must hold before the batch and after it.
- **Lost answers are not failures.** One attempt per write, no retry, no automatic rollback. A write whose answer was lost
  is `undetermined` until a read back proves it, and finding a value that was already there proves nothing.
- **Logged first.** The intent is on disk before the first write. If the process is killed in between, the batch shows as
  `undetermined` and can still be restored.
- **Restoring is a write.** Same whitelist, bounds, conditions and confirmation; the whole batch or nothing.

What it does **not** do:

- set a clock, or keep rewriting a value to stay in control (`hold`): profiles may describe them, this version refuses them;
- write points marked `secret`;
- lock across machines, or stop an application that does not take the same lock (same directory, same identity);
- judge what a device falls back to once a BACnet priority is released: it only warns;
- a full restore or a firmware update done with other tools: prohibitions do not reach them.

## Example

```python
import asyncio
from pathlib import Path
from fieldbus_guard import Equipment, Executor, Guard, Journal
from fieldbus_guard.testing import SimulatedDevice

device = SimulatedDevice(identity="DEMO-0001")       # your transport goes here
device.words["holding", 10] = 200                    # setpoint: 20.0 °C

def resolve(name):
    return Equipment.load(name, Path("examples/demo-extractor.json").read_bytes(),
                          Path("examples/demo-site.json").read_bytes(), connect=device.backend)

state = Path("state")
guard = Guard(Executor(Journal(state / "journal.jsonl"), state / "locks", enabled=lambda channel, kind: True), resolve)

async def main():
    preview = await guard.prepare_write("demo", {"supply_setpoint": 21})
    print(preview.as_dict())                         # show it, and wait for an explicit agreement
    print(await guard.confirm(preview.token))

asyncio.run(main())
```

## Writing a backend

See `fieldbus_guard.backend`. Three methods: `identify`, `read`, `write`. The rules that matter:

- `write` makes one attempt. It must not return, raise, or give in to a cancellation while the request may still be sent.
- raise `BackendError(..., maybe_applied=False)` only when the device certainly did not apply the write. Any other exception
  counts as "maybe applied".
- `read` returns fresh values. For a commandable BACnet object, `Reading.restore` is the content of the priority slot. Fill
  `Reading.overridden` when you can read the priority array: without it, a stronger priority goes unnoticed when your slot is
  empty.
- `identify` never guesses: `None` means "this channel cannot tell".
- channels whose addresses come from a private table (EXOline, EXOsocket) also provide a `codec`, since only that table
  knows the types.

A backend that hangs keeps the device locked: put your timeouts inside it.

## Profiles

`schema("profile")` and `schema("site")` return the JSON schemas; `check_profile`, `check_site` and `rights` do the checks a
schema cannot express. `examples/` holds an invented extractor. `check_publishable` lists the sources a profile may not
publish. No real equipment profile ships with this package.

Unknown keys are refused, so a typo on a bound blocks loading. These keys inform and restrict nothing: `proof`, `step`,
`decimals`, `open_questions`, `level`, `risk`, `views`, `loops`, `faults`. Weekly schedules and periods go through named codecs
(`weekly-hhmm@1`, `periods-mmdd@1`); pass your own in `codecs`.

## Requirements

Python 3.11+, macOS or Linux (POSIX locks), `jsonschema`. MIT license.
