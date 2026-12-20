# Android APK delivery

- Never serve the build-output APK directly or link the download to it. Building
  a new APK must not replace the last qualified download.
- `assembleDebug` must pass `verifyDebugApk`, including `libjnidispatch.so` and
  every required native library in every declared CPU architecture.
- Before making an APK downloadable, run `brainflow_driver/qualify_android.py`
  on an emulator supporting every packaged architecture. It installs and tests
  a pinned copy of the exact candidate APK, saves original app state before
  mutations, and publishes only after all architecture and app-flow tests pass.
- A successful build, JVM tests, idle launch, earlier APK test or x86-only run
  does not qualify the current ARM64 APK.
- Keep the download filename `movesense.apk`. Use the qualifier's `--publish`
  option to atomically replace it after tests pass. Do not copy it manually to
  bypass failed or missing qualification.
- Test physical recording separately. Emulator test recordings must remain
  explicitly simulated or target the absent virtual sensor used by the tests.
