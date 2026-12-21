# Movesense BrainFlow recorder

Linux session implementation with Python or native C++ acquisition for Movesense
GSP Default Firmware. ECG512 + ACC104 is the default profile. Requested rates are nominal; the device's original
timestamps and values are retained. The API does not silently change rates.

## Responsibilities

- `BleSource` and `GspFrames`: discover/verify the sensor, query capabilities,
  decode original fragmented GSP batches and retain receipt clocks. Discovery
  passes the observed BLEDevice into Bleak, avoiding an extra implicit scan.
- `MovesenseSession`: connection ownership, bounded callback queue, per-stream
  liveness, reconnects, old-callback fencing, independent counts/hashes and Stop.
- `MovesenseBoard`, private board ID **1001**: validate complete batches, admit
  frames to BrainFlow, expose independently counted native totals. Batches enter
  through the existing `config_board_with_bytes` API, in the same process.
- Unchanged BrainFlow: ring buffers and direct file streamers.
- `check_brainflow_session`: reconstruct native batches, verify sequences and
  metadata, reconcile hashes/totals and report timing after capture.

There is no UDP bridge or second measurement recorder. Board 1001 requires the
Python BLE frontend. Board 1003 owns the complete native GSP acquisition path and can be called through BrainFlow's other bindings. The
[Android test app](../android/README.md) shares this driver. Physical Android qualification remains outstanding.

Manual startup has no automatic overall deadline. Temporary discovery/connection
failures keep retrying until Stop; explicit fatal errors still end the session.
CLI `--startup-timeout SECONDS` and SDK `wait_ready(timeout=SECONDS)` optionally
bound the initial wait. Recording duration starts after fresh file output from
every enabled stream. Per-operation timeouts, file-progress checks and Stop
deadlines are independent of this startup policy.

## Build

```bash
python -m pip install -e '.[brainflow]'
python brainflow_driver/build.py
```

Use a project virtual environment. The build downloads upstream tag 5.24.0,
checks commit `915009afb0a0ea41095dc9cf90e28a99bef8c38f`, adds the board header,
registration and description, builds BoardController and SimpleBLE, then installs those libraries
into this interpreter's BrainFlow package. It adds the three private board enum
names to the pinned Python binding. It also registers their IDs in the staged C++, Java, C#, TypeScript, MATLAB, Julia, Swift
and Rust bindings; R uses the Python binding. No per-language protocol rewrite is
needed. Only the Linux/Python installation is built and software-tested here.
Build products and downloaded source stay in ignored `.brainflow-build/`.
Building Linux SimpleBLE also requires system D-Bus development headers and
`pkg-config`. The build uses the system D-Bus library rather than Conda's copy.

`--source references/brainflow-evaluation/source` reuses a downloaded git checkout;
its working changes are ignored. `--jobs N` controls compilation parallelism.
Reinstalling the BrainFlow wheel requires rebuilding/reinstalling this board.
Optional vendor SDKs are disabled in this build. Other BrainFlow boards have not
been qualified with this build configuration.

Linux discovery explicitly requests Bluetooth LE advertisements. After a
cancellable 20-second scan it matches the exact selected sensor and retries if it
is not found. `NativeMovesenseSession(scan_seconds=...)` can set this per-attempt
scan duration. Connection failures retain the underlying SimpleBLE/OS error in
`attempts.json`; cleanup records whether disconnection was confirmed. A sensor
already connected before this driver's attempt is not taken over. The installed
build manifest fingerprints both native libraries.

## Files and timing

Each new process/session creates a new `.brainflow` directory:

| File | Contents |
| --- | --- |
| `ecg.tsv`, `acc.tsv` | BrainFlow's direct recording, one sample frame per line |
| `metadata.json` | Streams, column names, host boot/process IDs, driver build |
| `segments.json` | Verified sensor identity, each connection's boundaries and reason |
| `attempts.json` | Connection attempts, including failures before subscriptions |
| `completion.json` | Independent received/admitted/native counts and SHA-256 hashes |
| `assessment.json` | Explicit post-recording check result |
| `device-before/` | Original readable device state and exact planned subscriptions |
| `debug.jsonl` | Optional diagnostics only |

Default preset 0 is ECG; auxiliary preset 1 is acceleration. Both have 19 rows.
The full column mapping is in `metadata.json` and `brainflow_format.COLUMNS`.
Dynamic nominal rates are available through `get_board_sampling_rate(preset)`;
BrainFlow's static descriptor defaults remain 512/104.

ECG signal values remain **original signed ADC counts**. A physical voltage scale
is not assumed. Acceleration signal values are m/s². Additional unsigned integer
columns retain every original int32/float32 bit, so the text writer's six-decimal
formatting does not lose the native measurements. Use `file_batches()` to recover
the exact original bytes; ordinary signal columns alone can have decimal rounding.
Signed zero, infinities and original NaN payload bits are retained in the raw
words; non-finite scalar values are counted in the assessment.

Device milliseconds anchor the **first sample of a batch**. There is no device
sample counter in this GSP payload: sample/batch indices are explicitly assigned
by the host. Nanosecond host monotonic and UTC receipt clocks are split into two
integer words each, preserving them exactly. BrainFlow's standard timestamp row
is **host batch receipt UTC**, repeated for each sample in that batch. It is not
a reconstructed acquisition timestamp. No correction/resampling is applied.

Readiness requires a fresh complete file row from every enabled stream in the
current connection generation. This establishes visible file output, not fsync
durability. Per-stream silence triggers a reconnect to the pinned sensor; file
output stalls with continuing input fail the session. Reconnects do not reset
sample indices or disguise missing time. Sensor boot identity remains unknown
where the firmware does not expose it; backward device time is reported as an
irregularity, not interpreted as proof of reboot.

## Verification and limits

The worker calls BrainFlow outside Bluetooth callbacks. Its bounded queue absorbs
bursts; exhaustion is terminal and explicitly counted. Stop fences new input,
cleans up Bluetooth, drains accepted batches and closes BrainFlow's files.
`check()` then fsyncs the closed files and checks them incrementally with bounded
memory. It compares original bytes and batch metadata against hashes computed
before BrainFlow admission, and compares file counts with Python and native
driver totals. Whole-batch tail loss is detectable even when the file is otherwise
well formed. Missing final accounting produces UNKNOWN, not a clean result.

The untouched stock writer still ignores individual write/close failures. Live
progress checks can detect a stall; final verification detects missing/changed
data. Neither recovers unwritten samples. There is no periodic fsync guarantee
during acquisition, no automatic process-restart resume and no claim of an
exact crash-loss bound. A writer that exceeds its Stop deadline is not declared
closed or safe to check. Normal and diagnostic recording use the same data path.
The public file checker also refuses sessions with an active writer. Failed file
release retains ownership until the resources are closed. There is no fixed
connection-attempt or connection-segment count at which recording gives up.

Timing results include device interval ranges, nominal-rate residuals and observed
rates by connection segment. Physical recordings also compare device elapsed time
with the independent host monotonic clock in 10-second windows, using the same
policy as the direct-native checker. Timestamp anomalies do not establish an exact number
of missing sensor conversions. Matching hashes establish retention from decoded
host batches to file, not loss-free operation inside the device or radio.

## Tests

```bash
python -m unittest discover -s tests -v
```

BrainFlow integration tests use the real custom board and stock writer; they are
explicitly skipped when the optional driver has not been built. They cover exact
native words/clocks, fragment decoding, reconnects, stale callbacks, missing
streams, Stop races, overload, corrupted/truncated files, missing final accounting
and a forced process-local file-size failure. These do not replace physical or
overnight qualification.

A 30-second replay at the original arrival pace produced 4.30 MB of text at
ECG512 + ACC104 (15,360 ECG samples and 3,008 acceleration vectors), approximately
0.52 GB/hour at that profile. This includes redundant per-frame timing/raw-word
columns. It is an extrapolation from that replay, not an overnight measurement.

## Polar H10 through the same Python recorder

```bash
ecg-brainflow-record --family polar --sensor H10_SERIAL --ecg-rate 130 --acc-rate 25 --seconds 60
```

`PolarSession` has the same `start()`, `wait_ready()`, `stop()` and `check()` API.
Its defaults are ECG130 and ACC25. Rates/resolution are checked against the PMD
settings returned by the sensor. Only raw H10 ECG and 16-bit, three-axis ACC are
accepted; unsupported/compressed encodings fail explicitly.

Private board 1002 uses 23 columns: the first 19 retain the same roles as the
Movesense format, with column 7 holding device nanoseconds low32 and column 12 the
PMD frame type. Columns 19–22 store timestamp high32 and the entire 10-byte PMD
header in three integer words. ECG remains signed 24-bit microvolts and ACC signed
16-bit milli-g. All original native bytes, uint64 device timestamps and host
nanosecond clocks survive the stock text writer exactly.

Polar anchors the **last** sample of each batch. Continuity checks use the next
batch's count, including variable-length batches. Its original epoch-2000 PMD
clock is preserved but its mapping to real time remains unverified. It is not
silently treated as Movesense uptime or used as a trusted wall clock.

Before Polar measurements start, the source saves original notification settings,
identity, capabilities and PMD measurement status, plus exact START/STOP packets.
It refuses to replace an already-active requested measurement. If the device
cannot report the original measurement status, evidence-enabled acquisition stops
before measurement START; do not infer a stopped original state. Complete this
compatibility check on the actual H10 firmware before claiming physical support.

The Polar tests use native BrainFlow and its unchanged file writer, with generated
PMD inputs and existing protocol fixtures. They establish software behavior, not
physical H10 qualification. No H10 was available for a live test in this round.

## Native C++ Movesense acquisition

```bash
ecg-brainflow-record --family movesense --transport native --sensor 234130000644 --seconds 60
```

```python
import asyncio
from ecg_recorder import NativeMovesenseSession

async def main():
    session = await NativeMovesenseSession("234130000644", ecg_rate=512, acc_rate=104).start()
    try:
        await session.wait_ready()
        await asyncio.sleep(60)
    finally:
        await session.stop()
    return await session.check()

asyncio.run(main())
```

`NativeMovesenseSession` supervises files and recording readiness; it does not
connect through Bleak or forward measurements from Python. Private board 1003
owns discovery, serial verification, capability/config reads, subscriptions,
fragment assembly, host clocks, bounded batch intake, reconnects and admission
into BrainFlow. A worker writes measurements outside the BLE callback. Native
counts/hashes are computed before queue admission and reconciled with independently
parsed files after Stop. The original Movesense 19-column format is unchanged.

A silent stream triggers reconnection to the pinned serial and a new connection
generation. Identity/firmware changes, invalid packets, unknown command outcomes,
unsupported rates and queue exhaustion are explicit failures. Sensor reset,
clock writes and automatic rate reduction are absent. Connection attempts and
recording segments are recorded separately. No samples are reconstructed across
an interruption. Device reboot identity remains unknown.

The native board requires an existing writable evidence directory in
`BrainFlowInputParams.other_info`. It saves original connection/notification/configuration
state and planned commands before subscriptions. The Python session creates the
directory automatically. For a direct BrainFlow call in any binding, provide:

```json
{"evidence_folder":"/absolute/existing/device-before","adapter_index":0,"queue_batches":8192,"stall_seconds":10}
```

Set `params.serial_number`, or `params.mac_address`, to select a sensor. Call
`prepare_session()`, configure the supported ECG/ACC rates with
`config_board('{"ecg_rate":512,"acc_rate":104}')`, attach file streamers and call
`start_stream()`. An ACC rate of zero disables its subscription. `status` reports
acquisition state, independent source counts/hashes, native row totals, timing
warning counts and history lengths. `segment:N` and `attempt:N` retrieve one
history entry each, keeping responses within BrainFlow's 4 KiB response buffer.
Standard BrainFlow timestamps remain host receipt time, not corrected sample
acquisition times.

`--diagnostics` selects an additional bounded native log queue/thread. It records
commands and raw notifications separately from measurements. Logging omissions,
limits and write errors appear in status; a full log queue does not stop
acquisition. Normal mode does not start a log writer. The session reports
recording only when fresh rows from every enabled stream are visible in its files;
the native board's acquisition state alone does not establish file progress.

The Android app opts into separate connection ownership by calling
`config_board("connect")` after preparation and rate configuration. This starts
discovery, GSP HELLO and capability/configuration reads without subscribing to
measurements or allocating recording files. Status becomes `connected` only
after those checks. In this mode `start_stream()` requires a verified connection;
`stop_stream()` writes UNSUBSCRIBE using each original subscription reference,
fences later data, drains accepted batches and retains the BLE connection.
Default Firmware sends no GSP response to UNSUBSCRIBE. Remove each recording's
file streamers after Stop; `release_session()` disconnects. A new capture resets
sample counters/hashes while keeping monotonically assigned subscription
references. The driver refreshes an idle connection before its reference budget
is exhausted. `recording_context:` supplies each capture's diagnostic path and
persistent evidence directory while idle; it is rejected during acquisition.
The Python session API continues to use the original combined start/stop path.

Native `prepare_session()` validates local options; discovery/connection happens
on the acquisition worker after `start_stream()`. This allows Stop during discovery
or retry, but differs from drivers that complete connection in `prepare_session()`.
Discovery uses a 20-second scan window by default. Stop interrupts the scan wait;
an OS call already in progress can still delay cleanup. The session's default
Stop deadline is 30 seconds.
Stop fences input, closes the BLE connection and drains accepted batches before
closing files. The session imposes a Stop deadline and does not declare blocked
native writes closed. There is no periodic fsync guarantee from the stock writer.
Read-only driver status uses atomic progress counters and does not wait behind
a blocked file streamer. Live counters can describe adjacent instants; exact
reconciliation is performed after Stop. A full-pipe fault test exercises the real
stock writer, responsive status, Stop deadline and refusal to verify open files.

The installer extends BrainFlow's existing BLE bridge with scan result
count/handle, descriptor reads and an error-detail accessor. It builds the pinned
SimpleBLE source with explicit LE discovery and retained C API exceptions. Static
BLE builds call the same C APIs directly. The shared protocol core is C++11; SHA-256
uses the MIT-licensed, pinned PicoSHA2 header with its license/source metadata
under `third_party/`. BrainFlow's file writer is unchanged.

Qualification: C++/Python decoder/encoded-frame/hash parity is checked on generated
fragmented/interleaved packets and retained physical recordings, including the
reproduced ECG gaps. Full acquisition tests use a private, test-only SimpleBLE
library with the real custom BoardController and stock writer. These include
identity mismatch, inaccessible original state, failed commands/partial starts,
missing ACC, reconnect, malformed packets, overload, normal Stop and diagnostics.
No native real-sensor recording succeeded in this round: the Movesense was absent
when native testing became available. The port is not a demonstrated fix for the
previous physical ECG gaps. Real Movesense and H10 recordings, longer qualification,
and Android builds remain required before production/reliability claims.

## Android test app

`build_android.py` stages the same driver separately, builds the Android native
libraries and packages BrainFlow's Java API and BLE bridge. The minimal service
based recorder and build/test commands are in [android/README.md](../android/README.md).
Its direct files retain the same Movesense sample and timestamp contract.
Physical Android Bluetooth and background qualification remain separate from
compilation, emulator and desktop sensor tests.
