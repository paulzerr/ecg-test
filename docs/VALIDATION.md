# Validation status — 15 December 2026

The Python implementation is usable for synthetic capture, replay, independent
checking, explicit interrupted-session finalization and investigation bundles.
Combined-motion and Polar adapters remain provisional. This is not a claim that the full blueprint's
physical acceptance gates have been met.

## Automated evidence

`.venv/bin/python -m unittest discover -s tests -v`: **32 tests passed**, with no warnings.
The saved output is [artifacts/tests.txt](../artifacts/tests.txt).

Tests cover exact native-byte retention and rotation; independent known inputs;
CRC/corruption and omission detection; fragmented/interleaved GSP combined motion;
hand-authored signed integer and float-bit fixtures; per-stream silence and
same-session reconnection; overload and disk-full accounting; denied detailed-log
writes; repeated/concurrent Start/Stop; full-queue drain; blocked-writer deadlines;
stale callback fencing; changed sensor identity; saved settings and explicit
cross-family selection; original clock reset/wrap/host-clock changes; diagnostic
cancellation/missing/failed hardware statuses; delivery retry after missing receipt;
and prevention of recovery racing an active writer.

Real child processes are killed with SIGKILL during append, after commit and
while writing a partial ZIP. Recovery preserves native file hashes, reports valid
prefixes, never resumes and respects durable Stop. This tests process death,
not physical power failure or storage hardware guarantees.

The CLI smoke test records 0.25 seconds of synthetic data, checks its ZIP and
replays it through the recorder. Both outputs contain exactly 128 ECG samples
and 416 samples in each of ACC/GYRO/MAGN, with identical per-stream byte hashes.
See [artifacts/cli-smoke/result.txt](../artifacts/cli-smoke/result.txt).

The latest investigation and measured queue/memory results are linked from
[artifacts/latest-validation.json](../artifacts/latest-validation.json).
All 14 synthetic scenarios pass. The physical stage remains **NOT TESTED**, so
the overall investigation also remains **NOT TESTED**. Overload/disk fault cases
pass their required failure-handling observations while their recordings remain
FAIL. Simulated radio gaps remain UNKNOWN acquisition quality.

The declared synthetic workload is 512 Hz ECG with 16-sample batches plus three
1666 Hz motion channels with eight-vector batches: approximately 657 queue items
and 62,024 native bytes per second. A two-second real-time trial, accelerated
burst trial, 100 ms real-time writer-pause trial and interleaved combined-wire
trial each preserve independently known inputs exactly. The 8192-item queue has
about 12.5 seconds of *arithmetic* item capacity at this shape; only the tested
100 ms pause is demonstrated. This is not a maximum supported pause or physical
qualification. Reports measure Python traced memory, queue high-water marks,
oldest-batch durable lag, wall time and process CPU; tracing/reporting overhead
is included. These short runs do not establish endurance or a memory plateau.

Threaded asyncio tests required execution outside this environment's sandbox:
even a minimal `asyncio.to_thread` reproduction hangs under its restrictions.
The unsandboxed tests used local temporary files and synthetic inputs only.

## Authorized physical capture

Movesense serial **234130000644** was recorded for 30 seconds after both requested
streams started. The successful session retained **15,568 ECG samples** and
**3,008 acceleration vectors**. Received/accepted/written/committed counts match;
rejections and detected acquisition gaps are zero. Native file integrity and
bundle delivery pass. Overall radio/device continuity remains UNKNOWN.

The sensor advertises ECG up to **512 Hz**. ECG batch anchors verify 512.0 samples/s.
Acceleration was explicitly requested via `/Meas/Acc/104`, but both original
device anchors and host arrivals indicate approximately **99.9 samples/s**.
The 104 Hz rate is therefore **not physically verified**; cause remains unknown.
No resampling or rate adjustment was performed. HELLO AppVersion is 1.0.1; core
firmware is unverified. Original settings, exact command payloads and a small
real wire fixture are retained alongside the recordings.

The first capture retained valid native data but reports an EOFError on Stop
using Bleak 2.0.0. Updating only the project-local `.venv` to Bleak 3.1.0 and
dbus-fast 5.2.0 fixes that observed disconnect failure; the second capture stops
and finalizes cleanly. The failed first session is kept unchanged.

See `recordings/movesense-physical-report.json` and the complete runnable example
at [examples/record_movesense.py](../examples/record_movesense.py).

## Gates still open

| Blueprint step | Status |
| --- | --- |
| Engineering basis | Sourced decisions recorded; vendor Bitbucket sample retrieval unavailable |
| Minimal HR2 hardware check | Movesense GSP/ECG/acceleration short capture PASS; core firmware/model detail unverified |
| Complete recording path | Synthetic/replay and short Movesense ECG/acceleration capture PASS |
| Failure handling | Automated software scenarios PASS; power-loss hardware behavior untested |
| Diagnostics and Polar coverage | Investigation pipeline PASS; both adapters require physical capture/fixtures |
| Rate and overnight qualification | NOT TESTED |
| Android host | Deferred as specified by the blueprint |

The initial sandbox probe could not access D-Bus. Host Bluetooth access outside
the sandbox works. The initial synthetic investigation retains its historical
NOT TESTED physical stage; the later user-authorized recording is separate
physical evidence. No firmware updates, sensor clock changes or configuration
PUTs were performed.

Before using a physical recording as accepted data, verify HR2 GSP availability,
HELLO/actual firmware, exact capability schemas, 16-sample ECG/eight-vector motion
framing, combined workload and units. Preserve a small real wire fixture and
compare it independently with vendor output. Verify cached-address reuse and
identity rediscovery with the actual sensor. Repeat for Polar H10, including
device-ID/serial matching and the reported PMD frame/settings encodings. Polar
compressed frames currently fail explicitly; they are not decoded by this SDK.

No same-session Resume after process restart is implemented. Recovery can
inspect or explicitly finalize retained evidence; a new recording uses a new
session ID. No overnight, screen-off, Android, radio-range-return or real sensor
loss-free claim is made by the synthetic results.

## Implementation follow-up — 17–18 December 2026

The direct-native SDK now has 61 unit tests, including fresh durable multi-stream
readiness, generation fencing, blocked/failed progress, in-flight backlog,
optional log failure/overflow/disk budget, explicit diagnostic CLI isolation,
process-death identity, unsafe GSP GET rejection and serialized control replies.
The explicit local qualification command passed all 14 local scenarios; its
physical stage was deliberately marked NOT TESTED. Normal and diagnostic CLI
smoke tests produced native session directories without ZIPs. These local runs
do not replace physical or endurance qualification of the changed SDK.

Eight checked-in packet fixtures were generated by executing the distributed
Default Firmware's compiled packetizer, with SBEM serialization and Whiteboard
I/O stubbed. Decoder output is checked against independently generated native
payload hashes, including signed zero and NaN bits. These fixtures are not radio
captures or verification of the stubbed serializer. The fixture records its
reference application SHA-256 and exact scope.

The new offline clock comparison was also run on unchanged saved physical
sessions: ACC104 has no clock warnings; ACC1666 and gyro1666 each have four
host/device clock-window warnings despite regular adjacent anchors. Native
integrity remains PASS. ACC833 retains its previously detected startup anomaly.
Timing suspicion does not establish a missing-conversion count or the loss layer.

Prior real tests at ECG512+ACC104 and intended motion profiles remain short-run
evidence. Combined IMU6/104 produced repeatable ECG anchor gaps; IMU6/52 was clean
in its short trial. Longer physical recordings are deferred until the next round.
