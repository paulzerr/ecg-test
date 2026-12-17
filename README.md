# ECG at home — Python recorder

A local SDK and CLI for native ECG and chest motion. One recorder owns a session,
one bounded queue feeds one writer, and an independent checker reads the saved
bytes. Sessions are named and bundled automatically, including failed recordings
when storage permits. Detailed logging defaults off.

**Status:** synthetic recording and failure tests pass. A Movesense short physical
capture passes native-file/delivery checks at requested 512 Hz ECG and 104 Hz
acceleration. ECG delivery measured 512 Hz; acceleration measured about 99.9 Hz
despite the 104 Hz request. Combined motion and Polar H10 remain unverified.
No overnight acquisition is qualified.
Polar supports uncompressed ECG/acceleration frames; compressed frames are an
explicit error. Android remains the later stage specified in the blueprint.

## Run

The SDK currently targets Linux, using POSIX session locks. Python 3.11+ and
`bleak==3.1.0` are required for Bluetooth. Linux also needs a
working user-accessible BlueZ/D-Bus session. No system configuration changes are
made by this project. The installed entry point is optional:

```bash
python -m pip install -e .
python -m ecg_recorder --help
python -m ecg_recorder record --synthetic --seconds 10 --output recordings
python -m ecg_recorder diagnostics --output investigations
python -m ecg_recorder check recordings/NAME.zip
python -m unittest discover -s tests -v
```

Diagnostics plans synthetic checks followed by a real sensor trial. To run only
local checks while preserving a visible NOT TESTED physical stage:

```bash
python -m ecg_recorder diagnostics --output investigations \
  --skip-physical "Sensor not available for this run"
```

`scan` reads advertisements. The following recording commands start sensor
subscriptions; run them only when you intend to operate the named sensor:

```bash
python -m ecg_recorder scan
python -m ecg_recorder record --family movesense --sensor SERIAL \
  --ecg-rate 512 --motion-rate 52 --output recordings
python -m ecg_recorder record --family polar --sensor SERIAL \
  --ecg-rate 130 --motion-rate 25 --output recordings
```

For a complete example that snapshots original sensor state, selects maximum
advertised ECG rate and acceleration only at 104 Hz, see
[examples/record_movesense.py](examples/record_movesense.py):

```bash
source .venv/bin/activate
python -m examples.record_movesense --sensor 234130000644 --seconds 30
```

The CLI also supports `--ecg-rate max --motion-rate 104 --motion-channels acc`.
Requested rates are nominal; no resampling conceals a different observed rate.
The physical report is in `recordings/movesense-physical-report.json`.

Ctrl-C or SIGTERM requests Stop and waits for drain/sync/finalization. `--seconds`
sets a recording deadline including connection time. `--motion-rate off` disables
motion. `--motion-rate max` requests the maximum common advertised motion rate;
this is a stress setting, not a qualification. Unsupported settings fail visibly.
Omitting `--motion-rate` selects nominal 52 Hz for Movesense or 25 Hz for Polar,
including when the family is discovered from the selected sensor. Polar Stop
requests explicit PMD stream termination before disconnect; failed termination
is reported as a recording failure. No recorded sample bytes are changed.
`--logs` pins detailed logs on for that session.

Normal physical recording remembers the output folder and verified sensor's
serial/family/address in `.ecg-settings.json`; `--settings PATH` before the command
chooses another local record. Explicit selection wins over that cache. Reconnects
remain pinned to the same serial and settings. Synthetic/replay recordings and
diagnostics never change those preferences.

Exit codes: 0 means the command completed, 1 means recording/check failure,
2 means diagnostics contain FAIL, NOT TESTED or INCOMPLETE. A successful command
or bundle delivery alone does not establish uninterrupted acquisition; inspect
the assessment.

## SDK

```python
import asyncio
from pathlib import Path
from ecg_recorder import Recorder
from ecg_recorder.replay import SyntheticSource

async def main():
    source = SyntheticSource(2, realtime=True)
    recorder = await Recorder(source, Path("recordings")).start()
    try:
        await source.finished.wait()
    finally:
        bundle = await recorder.stop()
    print(bundle, recorder.accounting())

asyncio.run(main())
```

For physical recording use `ecg_recorder.sensor.BleSource`. Sources provide
`streams`, `identity`, `label`, `provenance` and `async run(emit, ready)`. They
verify identity/capabilities before awaiting `ready()`, then synchronously submit
immutable `Batch` values through `emit`. A `ConnectionError` requests reconnect;
protocol/configuration exceptions stop the session. `ReplaySource` reads native
session chunks through the same callback path. No abstract base class is needed.

One `Recorder` instance owns exactly one session. Concurrent/repeated Start returns
the same owner; Stop fences callbacks and cannot be undone by stale work. Use a
new instance for another session. `wait()` observes terminal completion without
issuing Stop. Queue exhaustion and storage failures are terminal, not radio
retries. A blocked writer exceeding the default 30-second join deadline produces
no completed bundle; it is never declared flushed.

## Files, checks and recovery

The output contains a retained `.session` directory and its automatically produced
ZIP. Data rotate at 16 MiB. The directory includes native chunks, identity and
settings, durable progress and Stop intent, essential events, accounting,
assessment, completion hashes and a delivery receipt. Detailed logs are optional;
essential evidence is always saved. Diagnostic investigations include isolated
sessions, their logs/native data, known-input hashes and a combined report/ZIP.

```bash
python -m ecg_recorder check recordings/NAME.session
python -m ecg_recorder check recordings/NAME.session --expected known-input.json
python -m ecg_recorder recover recordings/NAME.session
python -m ecg_recorder recover recordings/NAME.session --finalize
python -m ecg_recorder record --replay recordings/NAME.session --output replays
```

Recovery inspection is read-only. Explicit finalization saves the retained
evidence and disarms the session. It never resumes acquisition or truncates,
rewrites, copies or backs up damaged native chunks. The checker reports valid
prefixes; corrupt originals remain in the bundle as evidence. Resume after a
process restart is not implemented; start a new session after finalizing.
Completed delivery retries are idempotent and verify the existing receipt.
Finalization refuses a session whose writer still holds its process lock.

Assessments separate **acquisition quality**, **native file integrity** and
**delivery completion**. The ZIP checker also reports archive hash integrity.
A valid delivered ZIP may contain a failed or incomplete recording. Physical
acquisition quality remains UNKNOWN where radio/device loss is unobservable.
Timestamp discontinuities preserve original timestamps and never invent a missing
sample count. Checks retain at most 100 discontinuity examples, plus a total count.

See [FORMAT.md](FORMAT.md), [engineering decisions](docs/ENGINEERING.md),
[validation status](docs/VALIDATION.md) and [the blueprint](RECORDING_BLUEPRINT.md).
