# Movesense Android test recorder

Android 12+ test app using the shared C++ GSP driver, private BrainFlow board
1003. Defaults: ECG512 + requested ACC104. Native values and original device
and host timestamps are written directly by BrainFlow. No resampling or format
conversion occurs. This is a test app; physical phone qualification is pending.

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
Bluetooth permissions, enter the serial/address and requested rates, then Start.
ACC 0 disables acceleration. Unsupported settings fail explicitly. Diagnostics
adds a separate bounded raw-packet log; normal recording uses the same measurement
path without this log.

A foreground service owns the recording and a renewed partial wake lock keeps
its CPU work active when the screen is off. Closing the activity does not Stop.
Readiness requires fresh, visible file output from every enabled stream in the
current connection segment. It is not a power-loss durability guarantee.
Temporary discovery/connection failures keep retrying until Stop, without an
automatic overall startup deadline. Explicit acquisition/file failures still
end the session; individual operation and Stop deadlines remain in place.
During retries, the screen shows the attempt number and latest failed attempt's
reason. An empty recording is reported as `NO_DATA`; zero samples do not imply
that independent counters disagree. A true disagreement includes the actual
received, accepted, written and rejected sample counts in its error.

Each recording creates a new `.brainflow` directory under the app's external
files/`recordings` directory. The screen shows its exact path. ECG/ACC TSV files
are the recordings themselves. Metadata includes process identity, readable host
boot identity (null when Android denies it), requested rates and the driver build.
Original settings and subscription plans are saved before acquisition. Connection
attempts and recording segments are retained. Sensor boot identity remains unknown.
**Share session details** opens Android's share chooser with saved metadata,
connection attempts and completion/assessment JSON, without measurement values.
After reopening or updating the app it uses the most recent saved session when
there is no current session. This lets a phone failure be inspected without
accessing Android's restricted app-data directory or making a new recording.

Stop fences input, closes the native writer and then checks exact values,
original timestamps, sequences and independent counts/hashes. Files are synced
after close. `completion.json` records lifecycle state; `assessment.json` records
verification separately. A failure is explicit; a gap-free sensor timeline is
not implied by a matching file. Long ECG batch intervals are reported separately.

No periodic fsync or crash-loss bound is claimed. A killed process leaves an
unfinished recording; a later Start creates a new session. There is no automatic
restart/resume, silent sensor reset, rate lowering or gap filling. A 30-second
Stop timeout leaves files explicitly unverified while native cleanup is still
running. Discovery checks Stop between polls; an OS Bluetooth call already in
progress can still delay cleanup. Files are declared closed only after successful
native release, and verification never runs while they remain open.

## Tests

```bash
android/gradlew -p android connectedDebugAndroidTest
```

JVM tests exercise exact int32/float32 words, non-finite values, clocks, readiness,
truncation, corruption, missing tails and Stop during blocked metadata persistence.
Instrumented tests load the real native
Android driver without starting Bluetooth, then feed simulated frames through
the Android BrainFlow writer and verify them independently. They do not qualify
physical phone Bluetooth, foreground lifecycle, screen-off recording or reconnects.
Those require recordings with the actual sensor and phone.

## Qualify and publish the exact APK

With an authorized test emulator running and the APK/test APK built:

```bash
.venv/bin/python brainflow_driver/qualify_android.py --emulator emulator-5560 \
  --output artifacts/android-qualification-UNIQUE \
  --publish artifacts/apk-download/movesense.apk
```

The emulator must support every ABI declared by the APK; the current Google APIs
x86-64 image also supports ARM64 native translation. The script snapshots the
original installed packages/data before replacement, installs a pinned APK in
each architecture, checks denial of Bluetooth permission, and runs seven device
tests. Those exercise native loading, exact simulated file writing, invalid
inputs, duplicate Start, rotation, background notification Stop and retries for
an absent virtual sensor. Physical Bluetooth recording is not exercised.

Publication happens only after every architecture passes. The served APK is a
regular file, not a symlink to mutable build output. A failed or untested build
cannot silently replace it. Qualification evidence includes the exact APK hash.
