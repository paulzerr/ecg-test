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
| `emulator` | Pinned APKs, all-ABI emulator | Permission denial and installed-app assertions complete in each ABI | `emulator/qualification.json`, per-ABI logs |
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

The first coordinator validation is software and all-ABI emulator QA only,
as requested. No new real-phone or endurance run is claimed for that validation;
earlier app recordings are not relabelled as a new harness pass.

The report names remaining manual or future coverage: real out-of-range movement,
Android full/slow/revoked storage, a failing Android diagnostics destination,
process-death recovery (Phase 3), other phone/Android versions and physical
16 KiB-page hardware, and Android Polar H10 support (Phase 4). Software fault
injection covers its own contracts and does not substitute for those physical
cases. Timing results distinguish preserved files from unobservable upstream
sample loss; there is no independent device sample counter.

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

[`.github/workflows/qa.yml`](../.github/workflows/qa.yml) runs software/native/
Android-build QA on pushes to `main`, pull requests and manual dispatch. The
hosted job uses Ubuntu 24.04, Python 3.12 and JDK 21. Its action revisions are
pinned to full commits. Its JSON, summary, logs, JVM report and lint report are
retained for 14 days, including after failure.

A green hosted job means software/build QA passed. It does **not** mean that an
ARM64 APK or a real sensor was qualified. No APK is automatically installed on
a phone, served as `movesense.apk`, or published as a release by the hosted job.

To run physical qualification from GitHub:

1. Prepare a dedicated Linux x64 self-hosted runner with the build dependencies
   above, Android USB access, JDK/SDK environment variables and a running emulator
   supporting arm64-v8a and x86_64. The ordinary x86 emulator is insufficient.
2. Register it with the repository and add label **`ecg-hardware`**. Keep the
   Actions runner current; the Node 24 actions require runner 2.327.1 or later.
3. Use **Actions → Recorder QA → Run workflow** on the default branch. Enable
   `hardware` and enter the emulator, phone and sensor serials. This is explicit
   consent to the disruptive physical suite, so first ensure the phone and
   sensor are available.
4. Read the run summary and local evidence paths. Raw recordings and diagnostic
   traces remain on that runner and are not uploaded as GitHub artifacts.

The hardware job runs only on explicit manual dispatch of the default branch,
after software QA passes. Pull requests cannot schedule it. Workflow concurrency
queues later runs rather than cancelling an active physical recording. The
coordinator also owns local hardware locks; other software can still interfere
with Bluetooth, so the phone must be reserved for the run.

Run full upgrade QA after major or breaking changes and after each roadmap
phase. Use focused cases for routine edits. Publication still requires the
exact candidate APK's emulator and available real-device qualification.

References: [GitHub runner selection](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job),
[checkout](https://github.com/actions/checkout),
[setup-python](https://github.com/actions/setup-python),
[setup-java](https://github.com/actions/setup-java),
[Android SDK setup](https://github.com/android-actions/setup-android),
[artifact storage](https://github.com/actions/upload-artifact).
