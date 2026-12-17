# ECG recording: requirements and engineering blueprint

## Requirements — executive summary

- Record original ECG and all supported chest motion, at verified rates.
- Start and stop reliably; on signal loss, reconnect automatically and disclose recording gaps.
- Save named sessions automatically in one chosen folder. Logs default off.
- Offer a diagnostics mode, which tests the app with synthetic data as well as a test reocrindg and produces useful diagnostic files that show what passed, failed or remains untested. Must test fail modes, edge cases, etc.
- Make the recording engine in Python. Later we will develop an Android app.
- Keep each part small, clear and independently testable.

## Elements — executive summary

- **Sensor source:** connects to a sensor and delivers its measurements. Saves sensor data for faster connection next time. 
- **Recorder:** owns the session, handles interruptions and buffers incoming data.
- **File store:** saves measurements safely and completes the session files.
- **Checker:** independently checks saved data and reports recording problems.
- **Test harness:** deliberately causes failures and saves the evidence.
- **Android host, later:** keeps the recorder running when the phone screen closes.

## guiding principles — executive summary

- simplicity. if it seems too simple, it's still too complicated. If it can be done in 3 lines of code, don't write 100 lines.
- clear, direct, simple, elegant, readable/maintainable code
- start by investigating state of the art engineering principles for this task and use them throughout
- note: the requirements above are not a contradiction. you should still make things reliable and robust, essentially we should have zero sample loss that isn't device-side. However, trying to overcomplicate things (which you seem to love to do) leads to fragility. So don't try to be an A++ student showing off your fancy engineering skills, but build reliable tech. Simple is more difficult than verbose and complicated, but that's the goal.


## 1. Purpose and development order

Build a dependable recorder for continuous chest ECG and motion, including overnight use. Select a folder and sensor, press Start, press Stop, and find an identifiable recording ready for PC analysis. Remember successfully connected sensors to make the next connection faster. Problems must be visible in that session's files.

Build the recording engine as a usable Python SDK on the Linux PC, with a small command-line interface for recording and diagnostics. Diagnostics must exercise synthetic data, failure modes and edge cases, and attempt a real sensor test recording through that same engine. Develop the Android app later, carrying over the Python contracts, fixtures and failure scenarios and the existing Android background-recording work.

**Design plan, 15 December 2026. The Python SDK is not yet implemented.** Existing Android code and tests are references, not proof of the new SDK. Flesh out one component at a time.

## 2. Guiding principles in practice

> If it seems too simple, it is still too complicated. If it can be done in three lines, do not write one hundred.

Write clear, direct, readable code. Use functions, small data records and standard queues. Add a class when it owns a resource or state with a lifetime. Each component below is a responsibility, not a framework or separate service. Prefer the shortest implementation that remains easy to understand and maintain.

Before implementation, investigate established engineering practice for this task: BLE notification handling, producer/consumer buffering, cancellation, durable file writes and fault testing. Check vendor examples and primary documentation, then record the few choices that affect correctness. Apply those principles throughout; avoid adding machinery merely because it is fashionable.

**Acceptance goal: zero sample loss caused by our software.** Every complete, valid measurement batch delivered to the supported host interface must reach the recording unchanged and in order during supported operation, including declared callback bursts and storage pauses. Device-side loss remains separate and must be disclosed when detectable. If loss location is unknown, report unknown rather than attributing it to the device.

Simplicity and reliability are joint requirements. Use measured buffer capacity, fast callbacks, explicit ownership and failure tests to satisfy both. Reporting a dropped sample does not make that loss acceptable. Add complexity only when a failing test or measurement demonstrates the need; remove complexity that contributes no reliability or clarity.

## 3. Product requirements

| Area | Required behavior |
| --- | --- |
| Sensors | Support Movesense HR2 and Polar H10. Implement Movesense first. Record actual model, identity and firmware; the user reported 2.3.1, while an earlier recording reported 2.3.2. |
| Selection | An explicit device selection takes priority. Otherwise try the last successfully connected sensor, then the first compatible sensor. Once recording starts, reconnect only to that sensor. |
| Remembered sensor | Persist the minimum connection details locally: sensor identity, family and last working Bluetooth address/identifier. Reuse them on the next start to avoid unnecessary discovery. If they are stale, rediscover; verify the connected identity and current capabilities before recording. |
| ECG | Preserve native samples, units, nominal rate and timing information. Movesense 512 Hz is a requested operating point, subject to reported support and physical validation. |
| Motion | Use the same chest sensor. Discover acceleration, gyroscope and magnetometer support; record every supported motion channel when motion is enabled. Record why a channel is unavailable. |
| Rates | Query capabilities and validate the combined ECG/motion workload. A provisional 52 Hz motion setting is not an official maximum. Offer maximum common advertised motion rate as an explicit stress setting. Never silently lower rates or remove channels during a session. |
| Lifecycle | Start once, Stop once, and tolerate repeated commands. On signal loss or a silent stream, reconnect automatically while recording remains requested and disclose the recording gap. Stop must work during discovery, connection, backoff and recording. |
| Output | Choose one local output folder and remember it. Each session automatically produces a named data bundle and assessment, including interrupted/error sessions when storage permits. No separate export or CSV-generation step is required. |
| Logs | One SDK option defaults off; Android exposes it as a checkbox. Pin it per session. Identity, essential integrity/recovery metadata and assessment remain mandatory. Diagnostics always include detailed logs. |
| Diagnostics | One mode runs synthetic recordings, deliberately tests failure modes and edge cases, and attempts a real sensor test recording through the production path. Automatically save one investigation bundle showing what passed, failed or remains untested. Keep simulated and physical results distinct. |
| Data retention | Zero software-caused sample loss under the qualified workload. Preserve every complete, valid batch delivered by the host interface. Exact accounting and file integrity must verify this; logging a software drop does not satisfy the requirement. |
| Duration | Support long recordings with bounded memory and rotating data files. Establish reliability with measured endurance runs, including overnight operation. |

The capture scope is ECG and chest motion. Derived activity counts, sleep scoring, ECG interpretation, plotting and cloud clients are later work. Existing FolderSync/pCloud/kDrive arrangements can consume completed files independently.

Qualify the full path from the supported host interface to durable files, not just batches already accepted into our queue. An application rejection, overwrite or bookkeeping race is software loss and fails qualification. Fault tests must still verify safe behavior during disk failure, power loss or load beyond the qualified limit; truthful failure reporting preserves evidence but does not turn a lossy recording into a successful one. Never claim loss-free acquisition across a radio outage without evidence of sensor-side buffering and recovery.

## 4. Five Python components

```text
real sensor or test source
          ↓
recorder → bounded batch queue → file store
                                    ↓
                            independent checker

test harness drives these same components and collects their evidence
```

### A. Sensor source

**Owns:** discovery, remembered-sensor lookup, identity, capability checks, connection, native protocol decoding and subscription cleanup.

**Provides:** immutable native batches and explicit connection/protocol errors. A replay source obeys the same contract. Keep vendor-specific Bluetooth commands here; use the file store for persistence and the recorder for reconnect policy.

After a verified connection, remember the sensor's stable identity, family and last working address/identifier in one small local settings record. Try those details first next time; fall back to discovery if needed. Explicit selection overrides the saved preference. Cached details accelerate discovery, but do not replace identity or capability checks. A stale address must not connect a recording to the wrong sensor. Persist settings outside notification callbacks; no new cache service or database is needed.

Movesense documents GATT SensorData Protocol (GSP) in default firmware from 2.3.0 and supplies a Python example. Verify the actual HR2 service, ECG and combined motion streams first. Use the [vendor sample](https://bitbucket.org/movesense/movesense-device-lib/src/master/samples/gatt_sensordata_app/) as the protocol reference, including fragmentation; retain wire fixtures with independently checked decoded batches. Android MDS is not the Python transport. No firmware update is planned. See the [firmware notes](https://www.movesense.com/news/2024/12/movesense-firmware-update-2-3-0-a-perfect-holiday-gift-for-developers-and-researchers/).

Polar's [official SDK](https://github.com/polarofficial/polar-ble-sdk) targets Android/iOS. Verify a Python route to ECG and acceleration; ordinary heart-rate notifications are insufficient. Check coverage, maintenance and license before reusing a library.

### B. Recorder

**Owns:** one session, desired running/stopped state, active connection generation, reconnect policy, per-stream liveness and one bounded intake queue. It is the only component allowed to start or replace acquisition.

Callbacks copy the required batch and enqueue it; they do not sync files, build ZIPs or update a UI. Disk writes run outside the Bluetooth callback/event-loop path, with one serialized writer. Keep control commands independent of the data queue so a full queue cannot prevent Stop.

Size a standard bounded queue from measured peak byte/batch rate and tolerated storage pause, including object overhead. Verify zero rejection/loss throughout that workload and measure the high-water mark. Bound vendor ingress and fragment assembly too. Python's [`asyncio.Queue`](https://docs.python.org/3/library/asyncio-queue.html) bounds items and is not thread-safe; choose the standard queue appropriate to the callback context. An unbounded queue or one task per incoming packet is not a substitute for keeping up with the source.

On signal loss or a silent enabled stream, retry the same sensor automatically with bounded backoff and record the interruption and resumed-data boundaries. Remembered sensor details help locate that sensor; they never authorize switching an active session to another device. Queue exhaustion, invalid data and storage failure have separate reports and recovery policies. A buffer absorbs short pauses; neither more buffering nor Bluetooth retries fix sustained storage overload.

### C. File store

**Owns:** session naming, append-only native chunks, durable progress, minimal recovery state, optional logs, automatic bundle delivery and the small remembered-sensor settings record.

Sensor connection settings persist across SDK invocations independently of session files and the logs option. A missing or unreadable settings record falls back to discovery without affecting saved recordings. Store only connection details needed for reuse, not a second copy of measurement data.

Start with the existing documented binary formats if they satisfy the new contract. Buffer writes, batch synchronization and rotate chunks. After data sync succeeds, atomically replace progress metadata and sync the relevant directories. Only then publish committed counts. Recovery validates records, reads valid prefixes and continues in new chunks. Keep damaged originals untouched; do not create backup/evidence copies or silently truncate them in this session.

On Stop: finish safe writes, validate retained data, add the assessment and create the final bundle. Publish completion only after successful finalization; Android also requires destination length/hash readback. A `.partial` file is never completed output. Saving failure retains source data for retry; ordinary retries must not duplicate a completed delivery. After a crash, recover or finalize on the next explicit SDK invocation/app recovery.

### D. Independent checker

**Owns:** reading saved files and evaluating their integrity and acquisition evidence, without relying on the recorder's in-memory counters.

Check framing, CRCs, ordering, per-stream counts, hashes and settings. Compare independent known inputs with saved outputs; valid CRCs alone cannot detect an entire batch omitted before writing. Report gaps, rejected samples, unknown loss intervals, coverage and the last durable boundary. Classify software-caused loss separately from confirmed device-side loss and unknown loss. Reuse existing PC readers with independently known fixtures.

Report separately: **acquisition quality, file integrity and delivery completion.** A valid ZIP does not prove continuous recording. Timestamp discontinuities alone do not establish cause or exact missing-sample counts.

### E. Test harness

**Owns:** synthetic/replayed recordings, fault schedules, edge-case tests, the real sensor test recording and the investigation report. The SDK's diagnostics mode invokes this harness through a thin command-line entry point. Every recording uses the production recorder and store.

Each diagnostic run has two parts: controlled synthetic checks of failure modes and edge cases, followed by an attempted real recording from the selected sensor. Use isolated test sessions so injected faults cannot alter an existing user recording or saved sensor preference. The physical test has an explicit duration, selected channels/rates and acceptance criteria; stopping it early marks it INCOMPLETE.

Use scripted sources, an injectable clock and storage faults for controlled checks. Replay actual packet sizes and bursts, including the minimum failure tests below. Separate real-time throughput from accelerated logical-time tests. Absent hardware produces NOT TESTED for the physical stage; a connection or recording failure produces FAIL. Synthetic results cannot substitute for the real test recording.

Automatically bundle both stages' results, configuration, provenance, logs and native data in one investigation file. Cancellation saves available evidence and marks unfinished scenarios. An expected fault passes only when the required failure behavior occurs; an unexpected exception fails. Distinguish a passing fault-handling check from a recording that met the zero-loss target. Any failed or untested stage stays visible in the overall report.

## 5. Shared contracts

### Native batch

Define one small batch record containing stream/channel identity, original values and encoding, units, nominal rate, original device timestamp(s), timestamp provenance, host monotonic receipt time and host UTC receipt time. Session and connection-generation IDs associate batches with acquisition attempts. Preserve meaningful sensor loss flags and protocol metadata.

Retain raw counts/float32 values and sample order. Do not deduplicate equal values, fill gaps, filter, resample, or turn a batch anchor into invented per-sample timestamps. Host receipt time is not measurement time. Any offline conversion or estimated time reconstruction must be labelled and separate from capture.

### Session lifecycle

Track **desired state** separately from **observed state**. A disconnected recorder can still be requested to run. A stopped recorder must never resume because a stale reconnect task finishes late.

Use the smallest state set needed: connecting, recording, reconnecting, stopping, stopped and failed. Keep the error reason as data. Exactly one owner writes each session; late callbacks from disposed connection generations are fenced out.

Stop fences new input, cancels connection/retry work, persists stopped intent, drains accepted batches where storage remains usable, syncs and finalizes. Failure to finish is reported as incomplete, never successful. Repeating Stop is safe. Define and test deadlines; a stuck disk cannot be declared safely flushed just to meet a timeout. Recovery after process restart respects durable Stop; ambiguous recovery requires an explicit resume decision.

### Data accounting and durability

Expose per-stream received/accepted/rejected counts, queued batches/bytes, written and durably committed counts, last arrival and last successful commit. Reconcile received data with durable output, including batches rejected before queue admission and accepted batches that could not be saved. A supported-workload run passes only with zero software loss; if counts or loss location are unknowable, report unknown rather than claiming success. Use monotonic time for liveness; preserve UTC for human identification.

A crash can lose queued, in-flight and unsynced data. Record the last durable boundary and the configured commit policy. A nominal one-second sync interval does not promise only one second of loss when a backlog exists. Recovery and the checker must agree on valid retained prefixes.

### Output and diagnostics

Use one stable session ID across reconnects and resumes. Names include start time/offset, sensor identity, stream rates and a short ID. The bundle contains native data, metadata, assessment and a completion/hash manifest; detailed logs follow the pinned setting. Minimal recovery metadata is always retained even with logs off.

Diagnostics always plans both synthetic checks and a real test recording. Results use PASS, FAIL, NOT TESTED or INCOMPLETE, each with a reason and SIMULATED/PHYSICAL provenance. Record why a planned stage could not run. A rate is qualified only for the recorded sensor, firmware, host, channel combination, duration and test conditions. “Highest advertised,” “passed a short trial” and “passed overnight” are different claims.

## 6. Build in small, verifiable steps

| Step | Build only this | Evidence required before advancing |
| --- | --- | --- |
| 0. Engineering basis | Review vendor protocol examples and established handling of concurrency, buffering, durable writes and failure tests. | Record a few sourced design choices, their failure modes and the simplest implementation that meets the requirements. Define how zero software loss will be measured. |
| 1. Hardware access | Minimal Python HR2 discovery, capability probe and short native ECG + motion capture; remember verified connection details. | Confirm actual GSP support, identity, timestamps, stream units and settings. Preserve a small test fixture. Stop cleanly, then connect again using saved details; stale details trigger rediscovery and identity verification. |
| 2. Small complete recorder | Native batch contract, recorder, bounded queue, writer and independent reader, initially with replay plus the proven sensor path. | One normal session starts, stops and appears automatically in the selected folder; every known input batch/value is retained exactly once and in order, with zero software loss. |
| 3. Recording failures | Reconnect, watchdog, cancellation, overload, storage error and crash recovery. | Every relevant failure row below passes through the production path. Stop always wins; failures remain visible. |
| 4. Diagnostics and device coverage | Python diagnostics mode combining synthetic failure/edge-case checks and a real test recording, with one automatic bundle; log policy and Polar adapter. | A new agent can investigate a failed run using its files alone. Both diagnostic stages are reported, even if one cannot run. Both sensor families pass their own protocol/capture checks. |
| 5. Physical qualification | Concurrent ECG/motion rate trials, range return and long recordings. | Measure input/output accounting, loss provenance, queue depth, commit latency, memory, CPU and storage use. The normal profile must meet zero software loss; report the limits of device-side observability. Keep stress limits separate. |
| 6. Android recording host | Port the proven behavior and reuse the existing Android lifecycle work selectively. | Same fixtures and fault expectations pass; real-phone screen-off, process, Bluetooth and background behavior pass the Android checks below. |

Start with the short engineering investigation in Step 0, then the minimal hardware check in Step 1. Do not start with a package skeleton, GUI or general sensor framework. Build one complete recording path before expanding features. Pin the dependencies actually selected and record their versions with each investigation.

### Minimum failure tests

| Condition | Required observation |
| --- | --- |
| Normal load and callback bursts | Every known input batch/value is retained exactly once and in order, with zero software loss and bounded memory. Include the observed eight-sample 1666 Hz motion workload and combined motion payloads/fragmentation. |
| Slow writer, then recovery | Within the declared pause budget, the queue absorbs the pause and drains with zero sample loss; high-water mark and commit delay are measurable. |
| Sustained overload beyond the qualified limit | Explicit rejection/loss accounting and controlled shutdown; no silent drop or radio-retry loop. A passing shutdown check does not qualify the overloaded recording as loss-free. |
| Signal loss or one silent stream | Automatic reconnect resumes the same session/sensor/configuration; every enabled stream resumes; gap boundaries remain visible. |
| Saved sensor details across restarts | A verified sensor is reused without unnecessary discovery. Missing, unreadable or stale settings trigger discovery; explicit selection wins and a wrong identity is rejected. |
| Stop during connect, retry or full queue | Pending work cannot restart recording; safe accepted data drains; no false completion. Repeat Stop and Start/Stop races. |
| Disk full, denied access or write exception | Visible failure, readable retained prefix and retryable delivery when applicable. No false success when logs cannot be written. |
| Kill a real child process during append/commit/finalization | Recovery finds valid prefixes without changing damaged originals; durable Stop stays stopped; partial output is not presented as complete. Coroutine cancellation alone does not test process death. |
| Malformed/truncated packets or corrupt files | Reject explicitly without fabricating data; the independent checker detects corruption and inconsistent counts. |
| Device clock reset, wrap or host clock change | Original timestamps remain intact; discontinuities are disclosed; liveness uses the monotonic clock. |
| Diagnostics with missing sensor, failed or cancelled physical trial | Synthetic checks still produce their evidence. Physical result is NOT TESTED, FAIL or INCOMPLETE as appropriate; the investigation bundle preserves both stages' results. |

Use small known fixtures, generated boundary cases and scripted failure sequences. Run integration tests against the filesystem, then hardware trials. Require exact retention at the intended workload and separately test safe failure beyond it; a high test count is not acceptance evidence by itself. Overnight qualification must use real elapsed time and the actual sensor workload.

## 7. Android is the next layer

Develop the Android app after the Python recording engine and diagnostics are established. Port their contracts and behavior into native Android components; embedding Python is not required. Keep Bluetooth/filesystem differences in adapters.

Reassess and reuse existing foreground-service ownership, wake locks, permissions, same-session recovery, Stop fencing, notifications and output-folder access. Carry over remembered-sensor connection details and diagnostics with both synthetic checks and a real test recording. Activity closure must not cancel recording; filesystem work stays outside the UI thread.

Validate the parts Python cannot establish: screen closure/lock, task dismissal, Bluetooth toggles, permission changes, process death, Doze, reboot, folder-provider failures and OEM battery behavior. Android force-stop is a separate condition and must not be promised automatic recovery. Repeat physical simultaneous-stream and overnight qualification on the actual phone.

## 8. Handoff to a new agent

Read this blueprint first. The earlier project is a reference, located in the sibling `2026_ecg_at_home` folder. Use its [formats](../2026_ecg_at_home/FORMAT.md), [existing implementation](../2026_ecg_at_home/docs/IMPLEMENTATION.md), [diagnostics](../2026_ecg_at_home/docs/DIAGNOSTICS.md), [device tests](../2026_ecg_at_home/docs/DEVICE_TESTS.md) and [validation evidence](../2026_ecg_at_home/docs/VALIDATION.md). Those documents include superseded sections; use this blueprint and the user's latest instructions for design direction.

One earlier real recording had valid files but application queue overflows. Its diagnostic fixture used much larger motion batches than the actual sensor. Carry forward two lessons: reproduce the real callback workload, and assess acquisition separately from file integrity. See [the recorded analysis](../2026_ecg_at_home/artifacts/rebuild-0.6.0/recording-analysis.json).

For each component: check the relevant engineering practice, state its contract, implement the smallest readable path, test zero-loss operation and failure behavior, and leave concise evidence. Use a function and file wherever they suffice; avoid framework machinery. A simpler implementation is preferable when it meets the same reliability requirements.

Keep recordings and the current Android implementation intact. Honor the no-backup instruction. Firmware/cloud/external changes need their separate authorization. Finish the current component and its evidence before expanding the next.
