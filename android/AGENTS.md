# Android APK delivery

- The user permanently authorizes APK installation and updates without snapshots
  or backups. Do not ask again or make either unless the user requests it.
- Never serve the build-output APK directly or link the download to it. Building
  a new APK must not replace the last qualified download.
- `assembleDebug` must pass `verifyDebugApk`, including `libjnidispatch.so` and
  every required native library in every declared CPU architecture.
- Before making an APK downloadable, run `brainflow_driver/qualify_android.py`
  on an emulator supporting every packaged architecture. It installs and tests
  a pinned copy of the exact candidate APK and publishes only after all
  architecture and app-flow tests pass. Honor explicit user instructions to skip
  backups with `--no-backup`.
- A successful build, JVM tests, idle launch, earlier APK test or x86-only run
  does not qualify the current ARM64 APK.
- Keep the download filename `movesense.apk`. Use the qualifier's `--publish`
  option to atomically replace it after tests pass. Do not copy it manually to
  bypass failed or missing qualification.
- Test the exact final APK against the real sensor on an attached phone before
  delivery when hardware is available. Use the opt-in `PhysicalRecordingTest`.
  Cover Bluetooth off at launch, enable without process restart, screen-off
  recording, radio off/on reconnects and repeated Start/Stop.
- Do not introduce virtual Movesense peripherals. Unit tests of file values and
  absent-device app flows do not qualify physical acquisition.
- Inspect the entire app flow, including permission failures, interrupted
  sessions, file closure and readiness clocks; a native loading test is not an
  app recording test.
