# ECG at home — Python recorder

## Movesense with BrainFlow

The BrainFlow backend records ECG512 + ACC104 directly to BrainFlow text files.
It reuses the BLE decoder, adds a registered native board and a small session
controller, and verifies the finished files against independent counts and
hashes. It does not run the native `Recorder` or write a second measurement copy.

Install/build in a project-local environment on Linux (CMake and a C++ compiler
are needed once). The build adds board ID 1001 to pinned BrainFlow 5.24.0;
its file writer and buffer implementation are unchanged.

```bash
python -m pip install -e '.[brainflow]'
python brainflow_driver/build.py
movesense-record --sensor 234130000644 --ecg-rate 512 --acc-rate 104 --seconds 60
```

Omit `--seconds` to record until Ctrl-C. Duration begins when both files contain
fresh data. `--acc-rate 0` records ECG only. `--diagnostics` also saves raw protocol
and lifecycle logs. The [example](examples/record_movesense_brainflow.py) runs as
`python -m examples.record_movesense_brainflow` with the same parameters.

Startup has no overall deadline by default: temporary Bluetooth failures keep
retrying until Ctrl-C. Set `--startup-timeout 120` only when a bounded startup
wait is wanted. SDK `wait_ready()` likewise waits without a deadline unless
the caller supplies a timeout. Individual operations and Stop remain bounded.

```python
import asyncio
from pathlib import Path
from ecg_recorder import MovesenseSession

async def record():
    session = await MovesenseSession(
        "234130000644", Path("recordings"), ecg_rate=512, acc_rate=104
    ).start()
    try:
        await session.wait_ready()
        await asyncio.sleep(60)
    finally:
        await session.stop()
    result = await session.check()
    return session.path, result

print(asyncio.run(record()))
```

`check()` reports file preservation separately from device/transport timing. CLI
recording automatically runs this check after Stop; SDK callers explicitly run it.
Recheck without changing files using `movesense-record --check SESSION`.

See [the BrainFlow contract](brainflow_driver/README.md) for units, exact raw-word
reconstruction, reconnects and storage limitations. The older direct-native
backend remains available below.

A Linux SDK and CLI for native ECG and chest motion. One bounded measurement queue
feeds one file writer. Normal recording includes frame validation, sample
accounting, per-stream liveness and periodic native fsync/progress. Optional
diagnostics uses a separate bounded log writer. Samples are never filtered,
resampled or converted while recording.

ECG512 is the Movesense target. Short physical tests support ECG alone, +ACC52/104,
+gyro104 and combined ACC+gyro52. Combined ACC+gyro104 produced ECG anchor gaps;
separate subscriptions did not eliminate them. Requested rates are nominal:
standalone ACC104 measured about 99.9 vectors/s, with profile-dependent timing.
No overnight acquisition or physical H10 operation is qualified. Polar supports
uncompressed ECG/acceleration frames; unsupported encodings fail explicitly.

## Run

Python 3.11+, `bleak==3.1.0`, POSIX session locks and a working user-accessible
BlueZ/D-Bus session are required. No system configuration changes are made.

```bash
python -m pip install -e .
python -m ecg_recorder scan
python -m ecg_recorder record --synthetic --seconds 10 --output recordings
python -m ecg_recorder diagnostics --synthetic --seconds 10 --output diagnostics
python -m unittest discover -s tests -v
```

See [repeatable local and GitHub QA](docs/QA_CI.md) for software, emulator and
real-device upgrade qualification.

Physical commands operate the named sensor:

```bash
python -m ecg_recorder record --family movesense --sensor SERIAL \
  --ecg-rate 512 --motion-rate 104 --motion-channels acc --output recordings
python -m ecg_recorder diagnostics --family movesense --sensor SERIAL \
  --ecg-rate 512 --motion-rate 104 --motion-channels acc --seconds 30
python -m ecg_recorder record --family polar --sensor SERIAL \
  --ecg-rate 130 --motion-rate 25 --output recordings
```

`diagnostics` records through the same engine with raw command/notification and
batch/lifecycle logs. It does not inject faults or run allocation profilers.
Diagnostic queue overflow, disk limits and logging errors mark the optional
evidence incomplete without rejecting native samples. Essential session/segment
state is always persisted. `record --logs` also enables diagnostic logging.

Fault injection is an explicit, separate qualification operation:

```bash
python -m ecg_recorder qualify --output qualifications \
  --skip-physical "Local fault tests only"
```

Omitting `--skip-physical` also attempts the visible physical qualification stage.
The results are native session directories and a local `report.json`; there is
no automatic ZIP or acquisition-time export.

The complete [Movesense example](examples/record_movesense.py) snapshots original
sensor state before subscriptions and selects maximum advertised ECG plus ACC104:

```bash
python -m examples.record_movesense --sensor 234130000644 --seconds 30
```

Ctrl-C/SIGTERM requests Stop and waits for accepted data to drain and sync. The
session path is returned; `completion.json` records its final state/counts.
Full-file checks and hashes run only when explicitly requested. `--seconds` in
the CLI includes connection time; the example times its duration from fresh,
committed recording readiness. `--motion-rate off` disables motion; `max` is a
stress setting. Defaults are nominal Movesense52 / Polar25. Unsupported settings
fail visibly. No rate downgrade, device reset or timestamp correction is automatic.

Normal physical recording remembers output and verified serial/family/address in
`.ecg-settings.json`; `--settings PATH` selects another local record. Explicit
selection wins. Reconnects stay pinned to the same sensor/settings. Diagnostics,
synthetic and replay recording do not update preferences.

## SDK and state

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
        session = await recorder.stop()
    print(session, recorder.accounting())

asyncio.run(main())
```

`BleSource` provides the physical source. `Recorder.start()` returns the owner;
`state` remains `starting` until every enabled stream has fresh, durably committed
data from its current connection generation. Old committed samples cannot qualify
a reconnect. Liveness also runs during startup. Accounting includes in-flight
writes, per-stream durable boundaries/lag and separate diagnostic status.

Session metadata identifies the host boot and process instance. Native records
and essential events identify each connection segment and its end reason. A new
process starts a new session; sensor boot identity is not inferred from host IDs
or a backward timestamp. Repeated Start returns the same owner, Stop fences stale
callbacks, and `wait()` observes terminal completion. Queue exhaustion/native
storage faults are terminal. A blocked measurement writer is never declared
flushed. Transient transport failures reconnect; invalid protocol/device state
fails explicitly. Polar sends acknowledged PMD STOP commands before disconnect.

## Files, checks and recovery

Native `.session` directories contain CRC-framed chunks, metadata, atomic durable
progress, essential events, intent, accounting and completion. Data rotate at
16 MiB. Logs are optional. Stop does not reread, hash or package the recording.

```bash
python -m ecg_recorder check recordings/NAME.session
python -m ecg_recorder check recordings/NAME.session --expected known-input.json
python -m ecg_recorder recover recordings/NAME.session
python -m ecg_recorder recover recordings/NAME.session --finalize
python -m ecg_recorder record --replay recordings/NAME.session --output replays
```

Recovery inspection is read-only. Explicit finalization disarms interrupted
capture and saves an assessment without altering native chunks or resuming.
Completed sessions are left unchanged. Legacy ZIPs remain readable with `check`;
no ZIP creation/export command is provided.

Assessments separate native integrity, acquisition continuity/uncertainty and
recording completion. Physical upstream loss is not fully observable. Source
anchors, gaps and uncertain time axes remain unchanged; missing sample counts are
not invented. Exit 0 means the command completed, not that acquisition was
loss-free. Recording/check failures exit 1; an incomplete qualification exits 2.

See [FORMAT.md](FORMAT.md), [engineering decisions](docs/ENGINEERING.md) and
[validation status](docs/VALIDATION.md). Current recording requirements supersede
older packaging/export suggestions in [the blueprint](RECORDING_BLUEPRINT.md).

Polar H10 also uses the checked BrainFlow session API:

```python
from ecg_recorder import PolarSession

session = await PolarSession("H10_SERIAL", ecg_rate=130, acc_rate=25).start()
try:
    await session.wait_ready()
    await asyncio.sleep(60)
finally:
    await session.stop()
assessment = await session.check()
```

CLI: `ecg-brainflow-record --family polar --sensor H10_SERIAL --seconds 60`.
See [device formats and qualification limits](brainflow_driver/README.md).

Movesense GSP acquisition is also available in C++:

```bash
ecg-brainflow-record --transport native --sensor 234130000644 --seconds 60
```

Use `NativeMovesenseSession` for the same async start/readiness/stop/check workflow.
The Python transport remains the default reference path. See the [native driver
contract and physical qualification limits](brainflow_driver/README.md#native-c-movesense-acquisition).
