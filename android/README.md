# Movesense Android test recorder

Android 12+ test app using the shared C++ GSP driver, private BrainFlow board
1003. Defaults: ECG512 + requested ACC104. Native values and original device
and host timestamps are written directly by BrainFlow. No resampling or format
conversion occurs. This is a test app. The opt-in physical-phone tests below qualify specific
builds and devices; they do not establish reliability on every Android phone.

## Build

Use the project Python virtual environment with BrainFlow 5.24.0, an Android SDK
with platform 36, NDK 25.1.8937393, CMake, Ninja, Maven and JDK 21. Put Maven on
PATH and set JAVA_HOME. Build dependencies stay local; no system configuration
changes are needed.

```bash
.venv/bin/python brainflow_driver/build_android.py --sdk-root /path/to/Android/Sdk \
  --source references/brainflow-evaluation/source
ANDROID_HOME=/path/to/Android/Sdk android/gradlew -p android \
  testDebugUnitTest lintDebug assembleDebug assembleDebugAndroidTest
```

The build stages patched upstream source separately from the Linux installation,
compiles `arm64-v8a` and `x86_64`, and packages the native libraries, Java binding
and SimpleBLE Android bridge. Use `--abis arm64-v8a` for a phone-only package.
It also packages the pinned JNA 5.10.0 Android native libraries, matching the
Java classes in BrainFlow. A clean rebuild must not depend on files left by
an earlier build. Both AAR construction and APK assembly check every required
native library and its CPU architecture, including `libjnidispatch.so`.
The native minimum API is 31; Java bridge compilation uses an installed Android
platform. Locally built shared libraries use 16 KiB ELF load alignment and static
libc++. The bundled prebuilt JNA library is 64 KiB aligned on ARM64 and 4 KiB on
x86-64. Physical 16 KiB-page phone testing remains outstanding.

APK: `app/build/outputs/apk/debug/app-debug.apk`. The AAR, driver-build manifest,
SDK/NDK downloads and build products are excluded from Git. Unstripped native
libraries stay in `.android-build/unstripped` for debugging. Rebuilding the AAR
is required after changing the C++ driver. Gradle wrapper files retain their
original Apache 2.0 license notices.

## Record

Install the APK on a physical Android 12+ phone. Close other sensor apps, grant
Bluetooth permissions, open **Settings**, enter the serial/address and requested
rates and choose a recording folder, then Apply, **Connect**, and **Start recording**. The folder choice is
required before the first recording and persists across launches. Android grants
access only to the selected folder; broad storage permission is unnecessary.
Diagnostics is in Settings. The lamp indicates a recent
matching advertisement while idle, or an active device connection during acquisition.
Connect verifies identity and supported settings without starting measurements or
creating recording files. Record stays disabled until this check completes.
While connecting, the connection button becomes **Cancel connection**. While
recording starts, the recording button remains enabled as **Cancel**, then becomes
**Stop recording** after every enabled stream has fresh file output. Stop closes
and verifies that capture's files while retaining the device connection; Record
can start another capture without reconnecting. Disconnect is available while
connected and idle. Settings changes require disconnecting first.
The notification provides the corresponding Cancel, Stop recording or Disconnect
action. A repeated Stop cannot disconnect an idle retained connection. The timer begins with
fresh committed output and includes any later reconnect downtime. A scrollable
terminal panel appends numbered, timestamped Bluetooth/device, connection, file
and verification messages in order. Existing lines never change. A single
Show terminal / Hide terminal button controls visibility. It contains no individual samples.
ACC 0 disables acceleration. Unsupported settings fail explicitly. Diagnostics
adds a bounded raw-packet log inside the final session JSON; normal recording
uses the same measurement path without this log.

A foreground service owns the recording and a renewed partial wake lock keeps
its CPU work active when the screen is off. Closing the activity does not Stop.
Readiness requires fresh, visible file output from every enabled stream in the
current connection segment. It is not a power-loss durability guarantee.
Temporary discovery/connection failures keep retrying until Stop, without an
automatic overall startup deadline. Explicit acquisition/file failures still
end the session; individual operation and Stop deadlines remain in place.
Bluetooth power is checked before Connect and during acquisition. Discovery gets
a fresh Android scanner for each attempt, so enabling Bluetooth after an earlier
off state does not require restarting the app. Exact name/address scan filters
allow discovery with the screen off. GATT read/write failures retain their Android
status instead of being accepted as successful.
During retries, the screen shows the attempt number and latest failed attempt's
reason. An empty recording is reported as `NO_DATA`; zero samples do not imply
that independent counters disagree. A true disagreement includes the actual
received, accepted, written and rejected sample counts in its error.

Each recording writes directly into the selected folder. ECG + ACC produces
three files: `movesense_hr2_yyyyMMdd_HHmmss_NNN_ecg.tsv`, the corresponding
`_acc.tsv`, and `_session.json`. ECG alone produces two files. Names use local
phone time and three random digits, collision checked. TSVs contain original
BrainFlow rows with no conversion or resampling. The JSON defines all columns,
units, clock fields, requested rates, driver/process/host identity, original
device settings, connection attempts and segments. Sensor boot identity remains
unknown. Startup samples are retained; no automatic trimming occurs.

Android's folder picker grants access to the chosen directory. The app holds
seekable descriptors for the public TSVs. A small Android-specific extension to
BrainFlow's file writer duplicates the granted descriptor and passes it to
`fdopen`, avoiding an Android-blocked pathname reopen. Readiness and verification
open independent read handles through the same Android folder grant. Reads do
not share the writer's file position. Providers without seekable
files fail explicitly. A private working journal holds lifecycle and diagnostic
information during acquisition. Finalization merges it into the single public
JSON and removes the private recording journal. Private pre-connection evidence
is held across captures so each final JSON can include the original connection
state; this does not add files to the chosen recording folder. The public JSON is named
`_session.partial.json` until finalization. A crash retains that unfinished file
and the journal; it is not reported as a verified recording.

Stop fences input, closes the native writer and then checks exact values,
original timestamps, sequences and independent counts/hashes. Files are synced
after close. The JSON retains lifecycle and verification results, observed rates,
per-stream estimated gaps and their locations, total/longest gap duration,
estimated missing samples and percentage of the recording timeline. Its timeline
includes reconnect downtime and excludes waiting before the first sample.
Within a connection, timing uses device batch anchors and measured sample period;
between connections, it uses host receipt times. Clock uncertainty, timing
resolution and the gap detection rule are recorded. These estimates do not prove
that the sensor delivered every sample: the sensor has no packet sequence counter.
Requested ACC104 recording at measured 100Hz is not counted as 4% sample loss.
The Python `check_brainflow_session` checker accepts either this final session
JSON or a legacy session directory without creating extra files in flat folders.

No periodic fsync or crash-loss bound is claimed. A killed process leaves an
unfinished recording; a later Start creates a new session. There is no automatic
restart/resume, silent sensor reset, rate lowering or gap filling. Reopening
shows an interrupted previous session and retains its files. Selected inputs and
validation messages survive normal activity recreation. A new Start is blocked
if the earlier native writer could not be confirmed closed. A 30-second
Stop timeout leaves files explicitly unverified while native cleanup is still
running. Discovery checks Stop between polls; an OS Bluetooth call already in
progress can still delay cleanup. Files are declared closed only after successful
streamer removal (or native release on the legacy path), and verification never
runs while they remain open. Cancellation before subscription starts is recorded
as `cancelled`, `acquisition_started: false`, `data_arrived: false`, with `NO_DATA`
assessment. If samples arrived before cancellation, their actual counts are kept.

## Tests

```bash
android/gradlew -p android connectedDebugAndroidTest
```

JVM tests exercise exact int32/float32 words, non-finite values, clocks, readiness,
truncation, corruption, missing tails, measured rates, known timing gaps, clock
wraparound, reconnects and Stop during blocked metadata persistence.
Instrumented tests load the real native
Android driver without starting Bluetooth, then feed simulated frames through
the Android BrainFlow writer and verify them independently. App-flow tests cover
permission denial, input errors, rotation, notification Stop, retrying an absent
address, interrupted sessions, required folder selection, append-only terminal
visibility and refusing Start after an unclosed writer. Storage tests write
through the actual Android folder grant and check direct public file visibility,
final JSON consolidation and private journal removal. No
virtual Movesense peripheral is used.

With a real phone and worn Movesense attached/available, explicitly run:

```bash
adb -s PHONE_SERIAL install -r app/build/outputs/apk/debug/app-debug.apk
adb -s PHONE_SERIAL install -r app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk
adb -s PHONE_SERIAL shell am instrument -w \
  -e class org.ecghome.recorder.PhysicalRecordingTest \
  -e physical_sensor MOVESENSE_SERIAL \
  org.ecghome.recorder.test.test/androidx.test.runner.AndroidJUnitRunner
```

These opt-in tests operate the phone radio and actual app. They reproduce native
initialization while Bluetooth is off, enable without process restart, record
ECG512 + ACC104 for 60 seconds including 45 seconds with the screen off, Stop
from the notification, reconnect twice after radio power loss, record ECG alone
with diagnostics, then start a separate normal recording. They also check connection without files, two captures on the same connection,
immediate startup cancellation, connection cancellation and Activity recreation,
as well as idle device discovery, settings, the changing button, timer, scrollable terminal and
three-digit filename suffix. Every resulting file
is checked against the driver's independent counts and original-byte hash.
They inject a real Start tap: `performClick()` and waking an already-awake phone
do not reset the screen timeout, which can pause the UI during an assertion.
UI assertions wait for the displayed state. No display-timeout setting is changed.
They leave Bluetooth on; restore the desired phone power state after testing.
Keep test logs, final APK hash, recordings and independent post-recording checks
together. Run the exact final APK after production code changes.

## Qualify and publish the exact APK

With an authorized test emulator running and the APK/test APK built:

```bash
.venv/bin/python brainflow_driver/qualify_android.py --emulator emulator-5560 \
  --output artifacts/android-qualification-UNIQUE \
  --no-backup \
  --publish artifacts/apk-download/movesense.apk
```

The emulator must support every ABI declared by the APK; the current Google APIs
x86-64 image also supports ARM64 native translation. Unless `--no-backup` was
explicitly requested, the script snapshots installed packages/data first. It installs a pinned APK in
each architecture, selects the recording folder through Android's picker, checks denial of Bluetooth
permission, and requires every installed test listed in the pinned app/test build
manifest to complete without skips. The suite includes native loading, exact
file writing, invalid inputs, duplicate Connect, rotation, background notification
cancellation, absent-device retries, interrupted-session visibility and
unclosed-writer protection. Fifteen additional recording scenarios inject
timestamped synthetic data and faults through the actual activity/service and
native BrainFlow writer. Their saved TSVs and JSON are independently compared
against the raw input ledger in both architectures. Test replay code exists only
in the instrumentation APK; replay files are labelled `SIMULATED`.
Physical Bluetooth recording is exercised separately on the actual phone.

GitHub Actions runs the software/build and both-architecture emulator suites on
hosted runners. Download its exact pinned build for the final local phone/sensor
test. See [the QA runbook](../docs/QA_CI.md) for cases, evidence and limits.

Publication happens only after every architecture passes. The served APK is a
regular file, not a symlink to mutable build output. A failed or untested build
cannot silently replace it. Qualification evidence includes the exact APK hash.

If the emulator checks completed before physical phone testing, publish the
unchanged candidate afterward without repeating those checks:

```bash
.venv/bin/python brainflow_driver/qualify_android.py \
  --publish-qualified artifacts/android-qualification-UNIQUE \
  --no-backup --publish artifacts/apk-download/movesense.apk
```

Publication rechecks the candidate and both architecture test-log hashes against
the passing report. A rebuild, incomplete report or changed evidence is rejected.
