# Recorder QA

Run the same coordinator locally and on GitHub Actions. It reuses the existing
Python tests, native build, Android tests, exact-APK qualifier and real-phone
instrumentation. It does not create a second recording engine.

## Local commands

Use a new output directory for each attempt. Failed attempts retain their logs;
rerunning a case does not replace earlier evidence.

```bash
.venv/bin/python brainflow_driver/qa.py list
.venv/bin/python brainflow_driver/qa.py upgrade \
  --scope software --sdk-root "$ANDROID_HOME" \
  --output artifacts/qa-software-001
```

The software scope builds the current native driver before testing it, then
builds the Android AAR and APK, runs JVM tests and lint, and checks packaging.
It does not qualify Bluetooth acquisition. Emulator and real-device results are
explicitly outside this scope.

Run the build and software checks plus the installed-app suite, without touching
a phone:

```bash
.venv/bin/python brainflow_driver/qa.py upgrade \
  --scope emulator --sdk-root "$ANDROID_HOME" --emulator emulator-5560 \
  --output artifacts/qa-emulator-001
```

The emulator must support arm64-v8a and x86_64. This scope leaves physical
recording, file collection and endurance checks `SKIPPED` and cannot set
`physical_qualified` to true.

Full upgrade qualification requires an emulator supporting **every packaged
ABI**, an attached Android phone and the real Movesense:

```bash
.venv/bin/python brainflow_driver/qa.py upgrade \
  --sdk-root "$ANDROID_HOME" --emulator emulator-5560 \
  --phone PHONE_ADB_SERIAL --sensor MOVESENSE_SERIAL --allow-disruptive \
  --output artifacts/qa-upgrade-001
```

The physical suite takes control of the selected phone and changes Bluetooth
state. Keep the sensor worn, disconnect phone apps that use it, and leave the
phone untouched. The explicit `--allow-disruptive` flag permits the test's radio
interruptions; it is not a normal recording setting. Test deadlines belong to
the harness and do not limit production connection retries.

Rerun the installed-app case against the previous run's exact app and
instrumentation APKs:

```bash
.venv/bin/python brainflow_driver/qa.py case emulator \
  --run artifacts/qa-emulator-001 --emulator emulator-5560 \
  --output artifacts/qa-emulator-002
```

The hashes must match the earlier pinned copies. The earlier package's source
provenance is retained, even if the current checkout has since changed. A fresh
upgrade build instead qualifies the current source. App and instrumentation
APKs carry the same manifest covering the driver, build scripts and Android
source; stale or mismatched builds are rejected.

Physical selectors `physical.a` through `physical.h` can be rerun separately:

```bash
.venv/bin/python brainflow_driver/qa.py case physical.f \
  --run artifacts/qa-upgrade-001 --phone PHONE_ADB_SERIAL \
  --sensor MOVESENSE_SERIAL --allow-disruptive \
  --output artifacts/qa-cancel-002
```

Endurance is explicit and is not included in the short upgrade suite:

```bash
.venv/bin/python brainflow_driver/qa.py endurance --hours 1 \
  --run artifacts/qa-upgrade-001 --phone PHONE_ADB_SERIAL \
  --sensor MOVESENSE_SERIAL --allow-disruptive \
  --output artifacts/qa-endurance-001
```

The duration must be finite and greater than zero, at most 168 hours. A harness
timeout requests recording Stop and Disconnect, allows finalization, then stops
the timed-out test process; the original failure and cleanup result remain in
the evidence.

`report.json` is the machine-readable result; `summary.md` is the concise human
report. Each case is `PASS`, `FAIL`, `SKIPPED` or `BLOCKED`, with its logs and
reproduction inputs. A missing phone or sensor cannot become a recording pass.
Long endurance tests and coverage planned for later phases remain separately
identified; a short upgrade suite is not an overnight reliability claim.

## Cases and evidence

Every case writes its result and reproduction inputs to `report.json`. Process
steps retain their full `.log` and `.command.json`, including exit status and
deadline. Physical cases require an idle installed recorder with its destination
already set to Internal storage/Download/recordings; the coordinator does not
replace a different user-selected destination.

| Case | Inputs | Required result | Evidence |
| --- | --- | --- | --- |
| `environment` | Interpreter, SDK, optional selected ADB IDs | Dependencies/tools available; selected devices ready | `environment.json`, actual tool versions |
| `native-build` | Pinned upstream checkout or automatic fetch | Current driver source and installed library hashes match | Build log, native manifest |
| `python` | Current native build | Entire software suite completes without skips/failures | `python.log`, `python-results.json` |
| `android-build` | JDK, SDK/NDK, Maven | Both native ABIs; JVM tests, lint and APK builds pass | Build logs, `jvm-results/`, lint XML |
| `package` | App/test APKs or prior run | Required libraries per ABI; matching source manifests and hashes | Pinned APKs, `android-driver-build.json` |
| `emulator` | Pinned APKs, all-ABI emulator | Permission denial, installed-app assertions and Android recording fault cases complete in each ABI | `emulator/qualification.json`, per-ABI logs, synthetic files and independent checks |
| `physical` | Phone, sensor, explicit disruptive opt-in | All eight cases complete; all new files collected | `physical.log`, phone before-state, new-file list, recordings |
| `verify` | Collected recordings or `--recordings PATH` | Exact inventory; independent counts/hashes/timing; diagnostic packets match | `recording-inventory.json`, `recording-checks.json`, `wire-checks.json`, `recording-summary.json` |
| `endurance` | Physical inputs plus `--hours N` | One screen-off ECG512/ACC104 capture, independently checked | Physical log and recording evidence |

The physical selectors have the following exact expected inventories:

| Selector | Behavior | Data captures | Cancelled captures | Files |
| --- | --- | ---: | ---: | ---: |
| `physical.a` | Bluetooth off/on, screen off, notification Stop | 1 | 0 | 3 |
| `physical.b` | Two radio interruptions; same recording reconnects | 1 | 0 | 3 |
| `physical.c` | ECG-only diagnostics, then normal ECG+ACC | 2 | 0 | 5 |
| `physical.d` | Discovery, settings, terminal and timer | 1 | 0 | 3 |
| `physical.e` | Idle connection creates no files; two captures reuse it | 2 | 0 | 6 |
| `physical.f` | Cancel startup; then record on the retained connection | 1 | 1 | 6 |
| `physical.g` | Cancel connecting; no late capture or files | 0 | 0 | 0 |
| `physical.h` | Activity recreation retains connection/capture ownership | 1 | 0 | 3 |
| Full `physical` | All eight | 9 | 1 | 29 |
| `endurance` | ECG512+ACC104, screen off | 1 | 0 | 3 |

Each capture has `_session.json`, `_ecg.tsv` and, when enabled, `_acc.tsv`.
Case `physical.c` includes one ECG-only capture. A missing TSV, orphan file or
missing capture fails inventory verification. Case `physical.g` is a valid
zero-file control test and never qualifies actual acquisition. Full physical
qualification requires both the complete physical suite and independent file
verification; individual case reruns retain their narrower scope.

## Coverage limits

The installed suite includes 15 Android recording scenarios (16 captures):

| Injected case | App/file assertion |
| --- | --- |
| Normal ECG512 + ACC100 actual / ACC104 requested | Exact waveform bytes, receipt clocks and zero detected gaps |
| Acquisition disconnect/reconnect events | Same capture, two segments, quantified unobserved interval |
| Missing batches | One gap per stream; 32 ECG and 16 ACC samples estimated missing |
| Missing acceleration | Never declares recording; Cancel preserves the ECG prefix |
| Device clock rollover | Actual large-to-small timestamp crossing; no invented gap |
| Device clock reset | New segment; file sample indices remain continuous |
| Host wall-clock step | Original clocks retained across a two-second UTC step |
| Malformed batch | Native intake rejects it; app reports failure and retains valid prefix |
| Duplicate batch | Native intake rejects it; saved data contains no duplicate |
| Delayed/burst delivery | All accepted bytes retained; no invented device-time gap |
| Optional diagnostic failure status | Measurement continues; omissions remain in the final JSON |
| Incorrect source totals | App and independent checker reject the 16-sample discrepancy |
| Corrupted saved file | App and independent checker reject a deliberate one-byte corruption |
| Rotation/background/notification Stop | One service/capture owner; files finalize correctly |
| Cancel before samples, then reuse | Empty cancellation followed by a valid capture on the same connection |

`FaultReplayBoard` exists only in the instrumentation APK. It supplies finite
synthetic ECG and three-axis movement through the real native checked intake
and BrainFlow writer. Every capture includes a separate input ledger of raw
words, batch sizes, device anchors, generations and both receipt clocks.
`qa_android_faults.py` parses the resulting 19-column TSVs and compares them
with that ledger. Missing scenarios, extra/missing captures, changed clocks,
lost/duplicated rows and unexplained corruption fail qualification. The one
intentional corrupt byte is checked explicitly; the rest of that file must still
match exactly. The app/test APKs also carry the expected installed-test inventory,
so rerunning a pinned older build does not use a newer checkout's test list.

Android fault tests inject synthetic acquisition events into the actual app's
connection/session entry point. They exercise its controls, recording service,
BrainFlow writer, selected destination and final JSON; independent Python checks
then inspect the resulting files. This adds Android integration coverage to the
existing Python/native fault suite. It is not a virtual Bluetooth peripheral and
does not validate the phone radio or sensor firmware.
The reconnect and diagnostics cases check how the Android recorder responds to
adapter events/status; they do not execute the real Bluetooth reconnect code or
force a real native diagnostic sink to fail. Those native paths have separate
software tests, and their physical behavior remains part of the final phone run.

The emulator's synthetic files are marked as test evidence and can be uploaded
to GitHub. Real recording files remain local. Reports distinguish recorded
sample counts and gaps from unobservable upstream sample loss; the physical
Movesense stream has no independent sample counter.

The final local phone/sensor run remains required for Bluetooth behavior,
actual sensor timing, physical range loss and Android device-specific behavior.
Physical storage failures, other phone/Android versions, physical 16 KiB-page
hardware and overnight reliability need their own real-world checks. Persisted
process-death recovery (Phase 3) and Android Polar H10 support (Phase 4) remain
future product features. Earlier app recordings are not relabelled as a new
physical qualification of a changed build.

## Reproducible build inputs

- Little-endian Linux, Python 3.12, a project virtual environment.
- Python dependencies from `pyproject.toml`, including BrainFlow **5.24.0**.
- BrainFlow source commit **915009afb0a0ea41095dc9cf90e28a99bef8c38f**;
  `build.py` fetches the 5.24.0 tag and rejects a different commit.
- CMake, C++ compiler, `pkg-config`, D-Bus development headers and Maven.
- JDK 21, Android platform 36, build-tools 36.0.0, platform-tools and NDK
  **25.1.8937393**.
- Gradle 8.13 has a checked distribution SHA-256; AGP is 8.13.2.
- JNA Android 5.10.0 is downloaded and hash-checked by `build_android.py`.

For Ubuntu, install native prerequisites with:

```bash
sudo apt-get install cmake g++ pkg-config libdbus-1-dev maven
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[brainflow]'
```

Set `JAVA_HOME` to JDK 21 and `ANDROID_HOME` to the SDK root. Install SDK
packages through `sdkmanager`; accept its licenses during runner preparation.
The build commands record their actual versions in QA evidence. A cache or
prebuilt native library cannot substitute for rebuilding the current source.

## GitHub Actions

[`.github/workflows/qa.yml`](../.github/workflows/qa.yml) runs two hosted jobs on
pushes to `main`, pull requests and manual dispatch:

1. **Software, native driver and Android build:** Ubuntu 24.04, Python 3.12 and
   JDK 21 build and test the current source, then pin the app and instrumentation
   APKs plus the source/hash report in an artifact.
2. **Android app faults, ARM64 and x86_64:** downloads that exact build without
   rebuilding it. Separate API 31 and API 35 Google APIs x86_64 emulator jobs use
   ARM translation to run both packaged architectures. Qualification checks the installed
   `primaryCpuAbi` and tests native loading in the selected architecture; merely
   including ARM libraries in the APK does not count as running them.

The emulator case uses `qa.py case emulator --run artifacts/qa-ci`, verifies
both APK hashes and their matching source manifests, and executes the same
installed-app/fault suite in each architecture. A missing ARM translation path
fails qualification; it cannot silently downgrade to x86-only. Fault files are
collected separately for each architecture and independently checked before
that architecture can pass.

Action revisions are pinned to full commits. Reports, logs, screenshots,
synthetic recordings and the exact APKs are retained for 14 days. Failed runs
retain their evidence; later successful runs do not overwrite it. ARM execution
uses binary translation and still needs the final physical ARM phone test.

Trusted `main` builds restore the existing local debug signing identity from the
encrypted repository secret `QA_ANDROID_DEBUG_KEYSTORE`. This permits an APK
downloaded from CI to update the existing test app without uninstalling it or
losing its folder grant. The key is never committed or uploaded as an artifact.
Pull-request jobs do not receive it and use an ephemeral debug identity; their
APKs are for CI testing rather than updating the installed phone app. This is
test signing only, not a production release-signing setup.

There is no self-hosted hardware job. After GitHub passes, download its
`qualified-build-<run-id>-<attempt>` artifact and run the physical case locally
against those same bytes:

```bash
.venv/bin/python brainflow_driver/qa.py case physical \
  --run artifacts/qa-ci --phone PHONE_ADB_SERIAL --sensor MOVESENSE_SERIAL \
  --allow-disruptive --output artifacts/qa-final-phone-001
```

Keep the phone reserved and sensor worn for that test. No GitHub job installs
an APK on a phone, changes Bluetooth, serves `movesense.apk` or publishes a
release. The coordinator uses local exclusive hardware locks; other software
can still interfere with Bluetooth and must be disconnected.

Run full upgrade QA after major or breaking changes and after each roadmap
phase. Use focused cases for routine edits. Publication still requires the
exact candidate APK's emulator and available real-device qualification.

References: [GitHub runner selection](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job),
[checkout](https://github.com/actions/checkout),
[setup-python](https://github.com/actions/setup-python),
[setup-java](https://github.com/actions/setup-java),
[Android SDK setup](https://github.com/android-actions/setup-android),
[Android emulator runner](https://github.com/ReactiveCircus/android-emulator-runner),
[ARM translation on GitHub](https://github.com/ReactiveCircus/android-emulator-runner/issues/458),
[artifact storage](https://github.com/actions/upload-artifact).
