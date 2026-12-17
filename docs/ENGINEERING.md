# Engineering basis — 15 December 2026

This repository implements the Python stage of RECORDING_BLUEPRINT.md. Android
and physical qualification remain separate gates. No existing recordings are edited.

## Decisions

* Use Bleak 3.1.0 and dbus-fast 5.2.0 in the project's `.venv`, on one asyncio loop.
  The initial 2.0.0 runtime captured data but raised EOFError on disconnect. The
  [Bleak changelog](https://bleak.readthedocs.io/en/stable/history.html) documents
  the fix in later versions; the repeat physical capture stops cleanly.
  Notification
  handlers are synchronous: copy native bytes, decode bounded frames, submit to
  `queue.Queue.put_nowait`. No per-packet tasks and no callback filesystem work.
  [Bleak client API](https://bleak.readthedocs.io/en/stable/api/client.html)
  and [Linux backend](https://bleak.readthedocs.io/en/stable/backends/linux.html).
* One writer thread owns append, sync and progress. A bounded, thread-safe
  [standard queue](https://docs.python.org/3/library/queue.html) connects it to
  acquisition. Stop is an independent event. Exhaustion is a terminal software
  failure; reconnecting cannot repair it. Defaults are 8192 batches, at most
  64 KiB native data per batch. These are bounds, not a physical qualification.
* Flush/fsync data before atomically replacing progress; fsync directories after
  rename/create. [fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html)
  explains why syncing a file alone does not persist its directory entry.
  Sync runs at least every second while the writer is making progress. Backlogs
  and blocked storage can increase the actual durable lag.
* Existing H10ECG1/vector formats lack a general raw-wire/protocol metadata
  field. Use a documented CRC-framed container carrying original native bytes,
  anchors and receipt clocks without float conversion. Keep old readers intact;
  the new checker independently parses the new format. Never repair by truncating.
* Movesense uses GSP, not Android MDS. HELLO has no status field. GET and
  SUBSCRIBE use reference IDs and status responses. Fragment buffers are per
  subscription and bounded by the expected sample shape. Preserve raw float32
  words, including signed zero/NaN payloads. Unknown layouts fail explicitly.
  [Official GSP specification](https://www.movesense.com/docs/esw/gatt_sensordata_protocol/),
  [vendor Python example](https://bitbucket.org/movesense/movesense-device-lib/src/master/samples/gatt_sensordata_app/),
  [vendor introduction](https://www.movesense.com/news/2024/10/python-script-for-collecting-real-time-ecg-and-imu-data/).
  The Bitbucket source could not be retrieved here. The documented native
  16-sample ECG / eight-vector motion layout is provisional until HR2 capture
  is compared with the vendor example. Fixtures are constructed, not physical.
* Polar uses direct PMD commands via Bleak, retaining signed int24 ECG and
  int8/16/24 acceleration frames. Unsupported compressed formats fail rather
  than guessing. The [official SDK](https://github.com/polarofficial/polar-ble-sdk)
  targets Android/iOS; no third-party sensor package is copied or depended on.
  BLE dependency Bleak is MIT licensed. Polar frame/settings reference:
  [official technical documentation](https://github.com/polarofficial/polar-ble-sdk/tree/master/technical_documentation).

## Evidence and limits

Known synthetic inputs are hashed independently before callback submission;
the checker compares stream sequence, counts and ordered native-byte hashes.
This catches entire omitted batches as well as corruption. Diagnostics record
queue high-water marks, wall elapsed time and environment versions. Expected
failure handling and loss-free acquisition are different results.

Initial sandbox probe: Python 3.13.9, Bleak 2.0.0; hci0/hci1 visible. `bluetoothctl list`
aborted with a null D-Bus connection inside the sandbox. At that stage no sensor commands were sent. Physical
identity, firmware, concurrent rate support, range return and overnight operation
are NOT TESTED. Neither 52 Hz nor highest advertised is claimed qualified.

Follow-up authorized physical capture: host Bluetooth works outside the sandbox.
Serial 234130000644 exposes GSP v1. Its actual ECG Info response starts directly
with the count-prefixed rates array, omitting CurrentSampleRate. The parser now
accepts this observed layout and the earlier schema with CurrentSampleRate.
Max advertised ECG is 512 Hz; raw ECG contains 16 samples, raw acceleration eight
vectors. HELLO reports AppVersion 1.0.1; this is explicitly distinguished from
unverified core firmware. The short capture records original state and exact
subscription command bytes before streaming. ECG delivery agrees with 512 Hz;
104 Hz acceleration subscription delivers about 99.9 samples/s. No configuration
PUT, sensor clock write or firmware update was performed.

The user's instructions require explicit approval before external
mutations, with an original-state snapshot. Implementation and synthetic tests
do not grant permission to start a real sensor subscription in this session.

## Current recording contract — 17 December 2026

The recorder now waits for fresh durable boundaries from every enabled stream in
the active generation. Metadata identifies Linux boot and process instance;
headers/events identify segments. Old-generation commits cannot qualify a new
connection. Native writer backlog includes the in-flight append.

Normal capture performs bounded validation/accounting/liveness and native sync.
Optional diagnostics has its own bounded log queue/writer and explicit incomplete
status. Stop saves native completion without scanning, hashing, ZIP creation or
format conversion. `diagnostics` selects this same engine with detailed tracing;
`qualify` is the separately selected fault/physical qualification harness.

GSP commands are serialized for the known Default Firmware control path. Direct
`GET /Info` and `/Info/App` are rejected before transmission: in the inspected
Default Firmware 1.0.1/core2.3.2 image these are HELLO assembly branches that skip
ordinary pending-GET cleanup. HELLO provides app identity; its app version must
not be reported as a verified core version or firmware hash. Unknown command
outcomes are terminal, rather than blindly reconnecting/reissuing a timed-out GET.
No automatic reset is implemented. Unsupported resources are not probed during
normal recording startup.

Adjacent-anchor warnings remain inexpensive during capture. Longer-window
host/device clock comparisons run in the offline checker and report timing
uncertainty separately from corruption/loss. A passing native/accounting check
still cannot establish physical sample continuity or an exact sampling trigger.
