"""Repeatable upgrade QA. Run `python brainflow_driver/qa.py list` for cases.

No publishing, automatic retries, virtual sensors or recording policy changes.
Hardware cases require explicit selection and opt-in. Reports never turn missing
hardware or skipped assertions into a physical qualification.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PACKAGE = "org.ecghome.recorder.test"
RUNNER = PACKAGE + ".test/androidx.test.runner.AndroidJUnitRunner"
PHYSICAL = {
    "physical.a": "aBluetoothOffThenOnRecordsWithScreenOff",
    "physical.b": "bBluetoothPowerLossReconnectsSameSession",
    "physical.c": "cEcgOnlyDiagnosticsThenAnotherNormalStart",
    "physical.d": "dIdleDiscoveryThenShortRecording",
    "physical.e": "eConnectedIdleCreatesNoRecordingAndKeepsConnectionAcrossTwoCaptures",
    "physical.f": "fCancelRecordingBeforeFirstOutputThenRecordNormally",
    "physical.g": "gCancelConnectingDoesNotAcquireLateAndCanConnectAgain",
    "physical.h": "hActivityRecreationKeepsConnectedAndRecordingOwners",
}
CASES = {
    "environment": "Interpreter, tools, dependency versions and selected devices (read only)",
    "native-build": "Build the pinned Linux BrainFlow driver and verify its source/library hashes",
    "python": "All software contract, native transport and independent-file tests; no silent skips",
    "android-build": "Build both native ABIs, run JVM tests and lint, assemble app/test APKs",
    "package": "Pin app/test APKs, inspect libraries in every declared ABI and build provenance",
    "emulator": "Permission denial and installed-app tests in every packaged ABI",
    "physical": "Eight real-phone cases, then collect only new files, including on failure",
    "verify": "Independently verify collected files, timing and diagnostic packet bytes",
    "endurance": "Opt-in long real ECG512/ACC104 recording with screen off",
    **{key: value for key, value in PHYSICAL.items()},
}
PLANNED = {
    "physical_range_loss": "Manual movement out of range and return; radio toggles are covered separately",
    "android_storage_faults": "Real full/slow/revoked destination during acquisition; software writer faults are covered",
    "android_diagnostics_faults": "Real failing optional Android log sink; software diagnostics faults are covered",
    "process_death_recovery": "Phase 3: persisted recording intent and process restart",
    "other_phones": "Additional Android versions, manufacturers and a physical 16 KiB-page device",
    "polar_android": "Phase 4: real Polar H10 and modular Android device adapters",
}


class Blocked(RuntimeError):
    """The assertion could not execute; not a successful test."""


def now():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for data in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest()


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


@contextmanager
def exclusive(resource):
    # Shared across checkouts, not just this output directory. Locks release on
    # process exit, including crashes; stale lock files do not mean stale owners.
    folder = Path(tempfile.gettempdir()) / f"ecg-qa-{os.getuid()}"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / (hashlib.sha256(resource.encode()).hexdigest() + ".lock")
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as failure:
            raise Blocked(f"QA resource already in use: {resource}") from failure
        handle.seek(0); handle.truncate(); handle.write(f"pid={os.getpid()} {resource}\n"); handle.flush()
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def run_command(command, log, *, timeout, env=None, cwd=ROOT):
    """Bound the harness, not normal recording. Keep errors and kill descendants."""
    log = Path(log); log.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    result = {"argv": [str(v) for v in command], "timeout_seconds": timeout,
              "log": str(log), "started_at": now(), "timed_out": False}
    with log.open("wb") as handle:
        process = subprocess.Popen(result["argv"], cwd=cwd, env=env, stdout=handle,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            result["returncode"] = process.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as failure:
            result["timed_out"] = isinstance(failure, subprocess.TimeoutExpired)
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL); process.wait()
            result["returncode"] = process.returncode
            if isinstance(failure, KeyboardInterrupt):
                result["duration_seconds"] = round(time.monotonic() - started, 3)
                save(log.with_suffix(".command.json"), result)
                raise
    result["duration_seconds"] = round(time.monotonic() - started, 3)
    save(log.with_suffix(".command.json"), result)
    if result["returncode"] or result["timed_out"]:
        raise RuntimeError(f"Command {'timed out' if result['timed_out'] else 'failed'}; "
                           f"exit={result['returncode']}; evidence={log}")
    return result


def instrumentation_result(text, expected=None):
    """JUnit's OK summary alone also counts ignored tests. Require each completion."""
    current, completed = {}, {}
    for line in text.splitlines():
        match = re.fullmatch(r"INSTRUMENTATION_STATUS: (test|class)=(.*)", line.strip())
        if match:
            current[match[1]] = match[2]
        match = re.fullmatch(r"INSTRUMENTATION_STATUS_CODE: (-?\d+)", line.strip())
        if match:
            code = int(match[1])
            if code != 1 and "test" in current:
                name = current["test"]
                if name in completed:
                    raise ValueError(f"Duplicate test completion: {name}")
                completed[name] = code
            current = {}
    expected = list(completed) if expected is None else expected
    summary = re.search(r"OK \((\d+) tests?\)", text)
    if (not expected or summary is None or int(summary[1]) != len(expected) or set(completed) != set(expected)
            or any(code != 0 for code in completed.values())
            or "INSTRUMENTATION_FAILED" in text or "FAILURES!!!" in text or "shortMsg=" in text):
        raise ValueError(f"Incomplete/failed instrumentation: expected={expected}; completed={completed}")
    return {"tests": len(completed), "completed": completed}


def source_state():
    paths = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z",
        "brainflow_driver", "ecg_recorder", "android", "tests", ".github", "pyproject.toml"], cwd=ROOT).split(b"\0")
    files = {os.fsdecode(p): sha(ROOT / os.fsdecode(p)) if (ROOT / os.fsdecode(p)).is_file() else None
             for p in paths if p}
    return {"commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip(),
            "files": files, "sha256": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}


def verify_driver(manifest):
    data = json.loads(Path(manifest).read_text())
    if data.get("upstream_commit") != "915009afb0a0ea41095dc9cf90e28a99bef8c38f":
        raise Blocked("Native driver upstream revision is not the pinned version")
    files = data.get("driver_files", {})
    headers = ROOT / "brainflow_driver"
    required = {str(f.relative_to(headers)) for f in [*headers.glob("*.h"), *headers.joinpath("third_party").iterdir()] if f.is_file()}
    if set(files) != required or any(sha(headers / name) != digest for name, digest in files.items()):
        raise Blocked("Native driver source hashes differ; rebuild it")
    scripts = data.get("build_scripts", {})
    expected_scripts = {"build.py", "android_ble_patches.py"}
    if data.get("board_id") == 1003:
        expected_scripts.add("build_android.py")
    if set(scripts) != expected_scripts or any(sha(ROOT / "brainflow_driver" / name) != digest for name, digest in scripts.items()):
        raise Blocked("Native build scripts changed or their provenance is absent; rebuild")
    return data


def native_manifest():
    import brainflow
    return Path(brainflow.__file__).parent / "lib/movesense-build.json"


def verify_apk_sources(manifest, source):
    """Bind both APKs to their actual source, including individual reruns."""
    if manifest.get("upstream_commit") != "915009afb0a0ea41095dc9cf90e28a99bef8c38f" or manifest.get("board_id") != 1003:
        raise Blocked("APK does not contain the pinned native Movesense build")
    files = source["files"]
    drivers = {name.removeprefix("brainflow_driver/"): digest for name, digest in files.items()
        if digest and name.startswith("brainflow_driver/") and
        (name.startswith("brainflow_driver/third_party/") or (name.count("/") == 1 and name.endswith(".h")))}
    scripts = {name: files.get("brainflow_driver/" + name)
               for name in ("build.py", "build_android.py", "android_ble_patches.py")}
    gradle = {"app/build.gradle.kts", "build.gradle.kts", "settings.gradle.kts", "gradle.properties",
              "gradle/wrapper/gradle-wrapper.properties", "gradle/wrapper/gradle-wrapper.jar"}
    android = {name.removeprefix("android/"): digest for name, digest in files.items()
        if digest and name.startswith("android/") and
        (name.startswith("android/app/src/") or name.removeprefix("android/") in gradle)}
    if (not drivers or not android or manifest.get("driver_files") != drivers
            or manifest.get("build_scripts") != scripts or manifest.get("android_files") != android):
        raise Blocked("APK driver/build/Java/resources/test source differs or lacks provenance; rebuild both APKs")


def python_worker(output):
    """Run unittest normally but retain exact failures and skipped test names."""
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    save(output, {"tests": result.testsRun, "failures": [(str(t), e) for t, e in result.failures],
                  "errors": [(str(t), e) for t, e in result.errors],
                  "skipped": [(str(t), reason) for t, reason in result.skipped],
                  "passed": result.wasSuccessful() and not result.skipped})
    return 0 if result.wasSuccessful() and not result.skipped else 1


class QA:
    def __init__(self, args):
        self.args = args
        self.output = args.output.resolve()
        self.output.mkdir(parents=True, exist_ok=False)
        self.previous = args.run.resolve() if args.run else None
        self.env = dict(os.environ)
        self.sdk = (args.sdk_root or Path(self.env.get("ANDROID_HOME") or ROOT / ".android-build/sdk")).resolve()
        self.env["ANDROID_HOME"] = str(self.sdk)
        if args.java_home:
            self.env["JAVA_HOME"] = str(args.java_home.resolve())
        if self.env.get("JAVA_HOME"):
            self.env["PATH"] = str(Path(self.env["JAVA_HOME"]) / "bin") + os.pathsep + self.env.get("PATH", "")
        maven = ROOT / ".android-build/tools/apache-maven-3.9.9/bin"
        if maven.exists():
            self.env["PATH"] = str(maven) + os.pathsep + self.env.get("PATH", "")
        self.report = {"schema": "ecg-qa-1", "started_at": now(), "status": "RUNNING",
            "command": vars(args).copy(), "source": source_state(), "cases": [],
            "scope": args.scope, "physical_qualified": False, "emulator_qualified": False,
            "limitations": {key: {"status": "SKIPPED", "reason": why} for key, why in PLANNED.items()}}
        self.report["command"] = {key: str(v) if isinstance(v, Path) else v for key, v in self.report["command"].items()}
        self.flush()

    def flush(self):
        save(self.output / "report.json", self.report)
        lines = [f"QA: {self.report['status']}", "", f"Scope: {self.report['scope']}", "",
                 "| Case | Result | Seconds | Details |", "| --- | --- | ---: | --- |"]
        for item in self.report["cases"]:
            lines.append(f"| {item['id']} | {item['status']} | {item.get('duration_seconds', '')} | "
                         f"{item.get('error', '').replace('|', '/').replace(chr(10), ' ')} |")
        lines += ["", f"Physical recording qualified: {self.report['physical_qualified']}",
                  f"All packaged emulator ABIs qualified: {self.report['emulator_qualified']}", "",
                  "Not covered by this run:"]
        lines += [f"- {key}: {value['reason']}" for key, value in self.report["limitations"].items()]
        (self.output / "summary.md").write_text("\n".join(lines) + "\n")

    def execute(self, name, function, *, reason=None):
        item = {"id": name, "status": "RUNNING", "started_at": now()}
        self.report["cases"].append(item); self.flush()
        print(f"{name}: starting", flush=True)
        started = time.monotonic()
        try:
            if reason:
                item.update(status="SKIPPED", error=reason)
            else:
                item.update(metrics=function() or {}, status="PASS")
        except Blocked as failure:
            item.update(status="BLOCKED", error=str(failure))
        except (Exception, KeyboardInterrupt) as failure:
            item.update(status="FAIL", error=f"{type(failure).__name__}: {failure}")
            if isinstance(failure, KeyboardInterrupt):
                raise
        finally:
            item["duration_seconds"] = round(time.monotonic() - started, 3)
            self.flush()
            print(f"{name}: {item['status']} {item.get('error', '')}", flush=True)
        return item["status"] == "PASS"

    def command(self, name, command, timeout):
        return run_command(command, self.output / f"{name}.log", timeout=timeout, env=self.env)

    def adb(self, serial, *command, timeout=30):
        adb = self.sdk / "platform-tools/adb"
        if not adb.exists():
            raise Blocked(f"Missing adb: {adb}")
        result = subprocess.run([str(adb), "-s", serial, *command], capture_output=True, timeout=timeout)
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace") + result.stdout.decode(errors="replace"))
        return result.stdout

    def environment(self):
        dependencies = {name: version(name) for name in ("brainflow", "bleak", "dbus-fast")}
        tools = {name: shutil.which(name, path=self.env.get("PATH")) for name in ("git", "c++", "cmake", "pkg-config", "java", "mvn")}
        for name in ("git", "c++", "cmake", "pkg-config"):
            if not tools[name]:
                raise Blocked(f"Missing required tool: {name}")
        data = {"python": sys.version, "executable": sys.executable, "dependencies": dependencies,
                "tools": tools, "sdk": str(self.sdk), "devices": {}}
        data["tool_versions"] = {}
        for name, arguments in (("git", ["--version"]), ("c++", ["--version"]), ("cmake", ["--version"]),
                                ("pkg-config", ["--version"]), ("java", ["-version"]), ("mvn", ["--version"])):
            if tools[name]:
                value = subprocess.run([tools[name], *arguments], capture_output=True, timeout=30, env=self.env)
                data["tool_versions"][name] = (value.stdout + value.stderr).decode(errors="replace").strip()
        for serial in filter(None, (self.args.emulator, self.args.phone)):
            if self.adb(serial, "get-state").strip() != b"device":
                raise Blocked(f"ADB device is not ready: {serial}")
            data["devices"][serial] = {key: self.adb(serial, "shell", "getprop", key).decode().strip()
                for key in ("ro.product.model", "ro.build.version.release", "ro.product.cpu.abilist", "ro.kernel.qemu")}
        save(self.output / "environment.json", data)
        return data

    def native_build(self):
        command = [sys.executable, str(ROOT / "brainflow_driver/build.py")]
        if self.args.source:
            command += ["--source", str(self.args.source.resolve())]
        self.command("native-build", command, 1800)
        return self.native_ready()

    def native_ready(self):
        manifest = native_manifest()
        if not manifest.exists():
            raise Blocked("Native driver has not been built in this interpreter")
        data = verify_driver(manifest)
        for name, key in (("libBoardController.so", "library_sha256"), ("libsimpleble-c.so", "simpleble_sha256")):
            if sha(manifest.parent / name) != data.get(key):
                raise Blocked(f"Installed native library differs from build manifest: {name}")
        return data

    def python(self):
        self.native_ready()
        self.command("python", [sys.executable, str(Path(__file__).resolve()), "_python", str(self.output / "python-results.json")], 600)
        result = json.loads((self.output / "python-results.json").read_text())
        if result["tests"] < 141 or result["skipped"] or not result["passed"]:
            raise RuntimeError("Software suite incomplete; see python-results.json")
        return result

    def android_build(self):
        command = [sys.executable, str(ROOT / "brainflow_driver/build_android.py"), "--sdk-root", str(self.sdk)]
        if self.args.source:
            command += ["--source", str(self.args.source.resolve())]
        self.command("android-native", command, 2400)
        self.command("android-gradle", [str(ROOT / "android/gradlew"), "--no-daemon", "-p", str(ROOT / "android"),
            "testDebugUnitTest", "lintDebug", "assembleDebug", "assembleDebugAndroidTest"], 1800)
        tests = failures = errors = skipped = 0
        files = list((ROOT / "android/app/build/test-results/testDebugUnitTest").glob("TEST-*.xml"))
        for path in files:
            suite = ET.parse(path).getroot()
            tests += int(suite.get("tests", 0)); failures += int(suite.get("failures", 0))
            errors += int(suite.get("errors", 0)); skipped += int(suite.get("skipped", 0))
        if tests < 12 or failures or errors or skipped:
            raise RuntimeError(f"Incomplete JVM suite: {tests} tests, {failures} failures, {errors} errors, {skipped} skips")
        evidence = self.output / "jvm-results"; evidence.mkdir()
        for path in files:
            shutil.copy2(path, evidence / path.name)
        lint = ROOT / "android/app/build/reports/lint-results-debug.xml"
        if not lint.exists():
            raise RuntimeError("Missing Android lint result")
        shutil.copy2(lint, self.output / lint.name)
        return {"jvm_tests": tests, "failures": failures, "errors": errors, "skipped": skipped, "lint": "PASS"}

    def pin_package(self):
        from check_android_package import check_package
        previous = self.previous
        apk = self.args.apk or (previous / "candidate.apk" if previous else ROOT / "android/app/build/outputs/apk/debug/app-debug.apk")
        test = self.args.test_apk or (previous / "instrumentation.apk" if previous else ROOT / "android/app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk")
        if not apk.is_file() or not test.is_file():
            raise Blocked("App and matching instrumentation APKs are required; build or supply --apk/--test-apk")
        if previous:
            previous_report = json.loads((previous / "report.json").read_text())
            original = previous_report["package"]
            if sha(apk) != original["apk_sha256"] or sha(test) != original["test_apk_sha256"]:
                raise RuntimeError("Previous pinned APKs changed; refusing a different rerun candidate")
        for source, name in ((apk, "candidate.apk"), (test, "instrumentation.apk")):
            shutil.copy2(source, self.output / name)
        package = check_package(self.output / "candidate.apk")
        with zipfile.ZipFile(self.output / "candidate.apk") as archive:
            manifest = json.loads(archive.read("assets/driver-build.json"))
        with zipfile.ZipFile(self.output / "instrumentation.apk") as archive:
            test_manifest = json.loads(archive.read("assets/driver-build.json"))
        if test_manifest != manifest:
            raise RuntimeError("Instrumentation and app APKs came from different source builds")
        save(self.output / "android-driver-build.json", manifest)
        source = previous_report.get("package_source", previous_report["source"]) if previous else self.report["source"]
        verify_apk_sources(manifest, source)
        self.report["package_source"] = source
        data = {"apk_sha256": sha(self.output / "candidate.apk"), "test_apk_sha256": sha(self.output / "instrumentation.apk"),
                "source_sha256": source["sha256"], **package}
        self.report["package"] = data
        return data

    def ensure_package(self):
        if "package" not in self.report:
            self.pin_package()
        for name, key in (("candidate.apk", "apk_sha256"), ("instrumentation.apk", "test_apk_sha256")):
            if sha(self.output / name) != self.report["package"][key]:
                raise RuntimeError("Pinned APK changed during QA")

    def emulator(self):
        if not self.args.emulator:
            raise Blocked("Select --emulator; installed-app checks were not run")
        self.ensure_package()
        self.command("emulator", [sys.executable, str(ROOT / "brainflow_driver/qualify_android.py"),
            "--emulator", self.args.emulator, "--sdk-root", str(self.sdk), "--no-backup",
            "--apk", str(self.output / "candidate.apk"), "--test-apk", str(self.output / "instrumentation.apk"),
            "--output", str(self.output / "emulator")], 2400)
        data = json.loads((self.output / "emulator/qualification.json").read_text())
        if not data["passed"] or data["apk_sha256"] != self.report["package"]["apk_sha256"]:
            raise RuntimeError("Emulator candidate/evidence mismatch")
        self.report["emulator_qualified"] = True
        return data

    def remote_files(self):
        text = self.adb(self.args.phone, "shell", "ls", "-1", "/sdcard/Download/recordings").decode()
        names = text.splitlines()
        return {name for name in names if re.fullmatch(r"movesense_hr2_\d{8}_\d{6}_\d{3}(?:_session\.json|_(?:ecg|acc)\.tsv)", name)}

    def cleanup_phone_timeout(self):
        """Stop the timed-out *test*, including its remote instrumentation process.

        The process-group deadline alone kills adb on the host. Android keeps
        running unless explicitly stopped. First give the writer a chance to
        finalize; preserve the original timeout regardless of cleanup outcome.
        """
        result = {"started_at": now(), "errors": [], "forced_process_stop": False}
        serial = self.args.phone
        try:
            state = self.adb(serial, "shell", "dumpsys", "activity", "services", PACKAGE)
            (self.output / "phone-before-timeout-cleanup.txt").write_bytes(state)
            save(self.output / "phone-timeout-cleanup-plan.json", {"actions": [
                "Request recording Stop and connection Disconnect", "Allow up to 45 seconds for finalization",
                "Force-stop only this test recorder to terminate timed-out instrumentation"]})
            if b"ServiceRecord{" in state and b"RecordingService" in state:
                for action in ("stop", "disconnect"):
                    self.adb(serial, "shell", "am", "startservice", "-n", PACKAGE + "/org.ecghome.recorder.RecordingService", "-a", action)
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    state = self.adb(serial, "shell", "dumpsys", "activity", "services", PACKAGE)
                    if b"ServiceRecord{" not in state or b"RecordingService" not in state:
                        break
                    time.sleep(.5)
        except Exception as failure:
            result["errors"].append(str(failure))
        try:
            self.adb(serial, "shell", "am", "force-stop", PACKAGE)
            result["forced_process_stop"] = True
        except Exception as failure:
            result["errors"].append(str(failure))
        result["finished_at"] = now()
        save(self.output / "phone-timeout-cleanup.json", result)
        return result

    def physical(self, case="physical", endurance=False):
        if not self.args.phone or not self.args.sensor or not self.args.allow_disruptive:
            raise Blocked("Real-phone suite requires --phone, --sensor and --allow-disruptive; it changes Bluetooth/screen/app state")
        if not re.fullmatch(r"[A-Za-z0-9:-]+", self.args.sensor):
            raise ValueError("Invalid sensor identifier")
        if self.args.phone.startswith("emulator-") or self.adb(self.args.phone, "shell", "getprop", "ro.kernel.qemu").strip() == b"1":
            raise Blocked("Physical acquisition requires a real phone")
        self.ensure_package()
        self.report["physical_case"] = "endurance" if endurance else case
        serial = self.args.phone
        before = self.output / "phone-before"; before.mkdir()
        radio = self.adb(serial, "shell", "dumpsys", "bluetooth_manager")
        (before / "bluetooth.txt").write_bytes(radio)
        prefs = self.adb(serial, "exec-out", "run-as", PACKAGE, "cat", "shared_prefs/recording_location.xml")
        (before / "recording_location.xml").write_bytes(prefs)
        values = {node.get("name"): node.text for node in ET.fromstring(prefs)}
        if values.get("recording_tree") != "content://com.android.externalstorage.documents/tree/primary%3ADownload%2Frecordings":
            raise Blocked("Choose Internal storage/Download/recordings in the app before physical QA; QA will not replace another destination")
        services = self.adb(serial, "shell", "dumpsys", "activity", "services", PACKAGE)
        (before / "services.txt").write_bytes(services)
        if b"ServiceRecord{" in services and b"RecordingService" in services:
            raise Blocked("Recorder service is already active; finish/disconnect before QA")
        original_files = self.remote_files()
        save(before / "files.json", sorted(original_files))
        save(before / "plan.json", {"install": "pinned APKs, no backup", "bluetooth": "off/on, left on by the test",
             "screen": "off/on, left awake", "capture": "ECG512/ACC104 plus ECG-only diagnostics",
             "output": "Download/recordings; existing files preserved", "case": case})
        print(f"Physical plan saved to {before / 'plan.json'}; existing files preserved", flush=True)
        if endurance:
            seconds = round(self.args.hours * 3600)
            expected = ["iEnduranceTargetProfileScreenOff"]
        else:
            seconds = 0
            expected = list(PHYSICAL.values()) if case == "physical" else [PHYSICAL[case]]
        selector = ",".join("org.ecghome.recorder.PhysicalRecordingTest#" + name for name in expected)
        try:
            self.command("phone-install", [str(self.sdk / "platform-tools/adb"), "-s", serial, "install", "-r", str(self.output / "candidate.apk")], 120)
            self.command("phone-test-install", [str(self.sdk / "platform-tools/adb"), "-s", serial, "install", "-r", str(self.output / "instrumentation.apk")], 120)
            installed = self.adb(serial, "shell", "pm", "path", PACKAGE).decode().strip()
            if not re.fullmatch(r"package:/[^\r\n]+/base\.apk", installed):
                raise RuntimeError(f"Unexpected installed APK path: {installed}")
            remote_hash = self.adb(serial, "shell", "sha256sum", installed.removeprefix("package:")).decode().split()[0]
            if remote_hash != self.report["package"]["apk_sha256"]:
                raise RuntimeError("Installed APK differs from the pinned candidate")
            command = [str(self.sdk / "platform-tools/adb"), "-s", serial, "shell", "am", "instrument", "-w", "-r",
                       "-e", "class", selector, "-e", "physical_sensor", self.args.sensor]
            if endurance:
                command += ["-e", "endurance_seconds", str(seconds)]
            self.command("physical", command + [RUNNER], max(900, seconds + 240))
            result = instrumentation_result((self.output / "physical.log").read_text(), expected)
            result["installed_apk_sha256"] = remote_hash
            return result
        except BaseException as failure:
            command_state = self.output / "physical.command.json"
            timed_out = command_state.exists() and json.loads(command_state.read_text()).get("timed_out")
            if timed_out or isinstance(failure, KeyboardInterrupt):
                self.cleanup_phone_timeout()
            raise
        finally:
            # Pull evidence even on assertion failure. Never delete phone files,
            # auto-retry the run, or replace its original instrumentation error.
            acquisition_failed = sys.exc_info()[0] is not None
            try:
                new_files = self.remote_files() - original_files
                recordings = self.output / "recordings"; recordings.mkdir(exist_ok=True)
                save(self.output / "phone-new-files.json", sorted(new_files))
                for name in sorted(new_files):
                    self.command("pull-" + name, [str(self.sdk / "platform-tools/adb"), "-s", serial, "pull",
                        "/sdcard/Download/recordings/" + name, str(recordings / name)], 120)
            except Exception as failure:
                save(self.output / "phone-collection-error.json", {"error": str(failure)})
                if not acquisition_failed:
                    raise

    def verify(self):
        from ecg_recorder.brainflow_format import check_brainflow_session
        from qa_wire import check as check_wire
        from qa_inventory import verify_inventory
        recordings = self.args.recordings or self.output / "recordings"
        if not recordings.exists() and self.previous:
            recordings = self.previous / "recordings"
        physical_case = self.report.get("physical_case")
        if not physical_case and self.previous and (self.previous / "report.json").exists():
            physical_case = json.loads((self.previous / "report.json").read_text()).get("physical_case")
        if not recordings.exists():
            raise Blocked("No collected recording JSONs; physical acquisition was not verified")
        inventory = verify_inventory(recordings, physical_case)
        save(self.output / "recording-inventory.json", inventory)
        paths = [recordings / name for name in inventory["session_files"]]
        if not paths and not inventory["control_only"]:
            raise Blocked("No collected recording JSONs; physical acquisition was not verified")
        checks, wire = {}, {}
        total = {"ecg": 0, "acc": 0}
        data_count = cancelled = 0
        failures = []
        for path in paths:
            report = json.loads(path.read_text())
            result = check_brainflow_session(path)
            checks[path.name] = {"independent": result, "recorded_assessment": report.get("assessment"),
                                 "json_sha256": sha(path)}
            state = result["driver_to_file"]
            if state == "PASS":
                data_count += 1
            elif state == "NO_DATA" and report.get("completion", {}).get("state") == "cancelled":
                cancelled += 1
            else:
                failures.append(f"{path.name}: driver_to_file={state}")
            for key, value in result.get("streams", {}).items():
                total[key] = total.get(key, 0) + value["samples"]
                checks[path.name][key + "_file_sha256"] = sha(path.with_name(report["name"] + "_" + key + ".tsv"))
            if "diagnostics_log" in report:
                decoded = check_wire(path)
                wire[path.name] = decoded
                if not decoded["all_saved_data_exact_and_no_internal_omissions"] or not decoded["diagnostics"]["complete"]:
                    failures.append(f"{path.name}: diagnostic wire comparison failed")
        save(self.output / "recording-checks.json", checks)
        save(self.output / "wire-checks.json", wire)
        summary = {"data_recordings": data_count, "cancelled_without_data": cancelled, "samples": total,
                   "diagnostic_recordings": len(wire), "failures": failures,
                   "upstream_sample_loss": "UNKNOWN: no independent device sample counter"}
        save(self.output / "recording-summary.json", summary)
        if failures or (data_count == 0 and not inventory["control_only"]):
            raise RuntimeError(f"Independent recording checks failed: {failures or 'no data recordings'}")
        if (self.output / "phone-collection-error.json").exists():
            raise RuntimeError("Phone evidence collection was incomplete")
        return summary

    def finish(self):
        after = source_state()
        if after["sha256"] != self.report["source"]["sha256"]:
            self.report["cases"].append({"id": "source-stability", "status": "FAIL", "error": "Source changed during QA; rerun the final tree"})
        self.report["source_at_end"] = after
        status = [item["status"] for item in self.report["cases"]]
        self.report["status"] = "FAIL" if "FAIL" in status else "BLOCKED" if "BLOCKED" in status else "PASS"
        self.report["finished_at"] = now()
        successful = {item["id"] for item in self.report["cases"] if item["status"] == "PASS"}
        self.report["physical_qualified"] = "physical" in successful and "verify" in successful
        self.flush()
        print(f"QA {self.report['status']}: {self.output / 'summary.md'}", flush=True)
        return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[self.report["status"]]


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("list", help="List implemented cases and explicit coverage gaps")
    for action in ("upgrade", "case", "endurance"):
        command = sub.add_parser(action)
        if action == "case":
            command.add_argument("case_id", choices=CASES)
        command.add_argument("--output", type=Path, required=True, help="New directory; existing evidence is never overwritten")
        command.add_argument("--run", type=Path, help="Rerun against the previous pinned APKs or collected recordings")
        command.add_argument("--scope", choices=("full", "software", "emulator"), default="full")
        command.add_argument("--source", type=Path, help="Existing pinned upstream BrainFlow checkout (optional)")
        command.add_argument("--sdk-root", type=Path)
        command.add_argument("--java-home", type=Path)
        command.add_argument("--apk", type=Path)
        command.add_argument("--test-apk", type=Path)
        command.add_argument("--emulator")
        command.add_argument("--phone")
        command.add_argument("--sensor")
        command.add_argument("--allow-disruptive", action="store_true", help="Opt in to phone radio/screen/app changes")
        command.add_argument("--skip-build", action="store_true", help="Use existing builds after source/hash checks; build stages are SKIPPED")
        command.add_argument("--recordings", type=Path, help="Independently check previously collected flat recordings")
        command.add_argument("--hours", type=float, default=1, help="Endurance duration; harness deadline adds 240 seconds")
    return p


def main(argv=None):
    if argv is None and len(sys.argv) > 1 and sys.argv[1] == "_python":
        return python_worker(Path(sys.argv[2]))
    args = parser().parse_args(argv)
    if args.action == "list":
        print("\n".join(f"{key}: {value}" for key, value in CASES.items()))
        print("\nPLANNED / MANUAL (not passing tests):\n" + "\n".join(f"{key}: {value}" for key, value in PLANNED.items()))
        return 0
    if not math.isfinite(args.hours) or args.hours <= 0 or args.hours > 24 * 7 or round(args.hours * 3600) < 1:
        raise SystemExit("--hours must be finite, at least one second, and no greater than 168 hours")
    qa = QA(args)
    functions = {"environment": qa.environment, "native-build": qa.native_build, "python": qa.python,
        "android-build": qa.android_build, "package": qa.pin_package, "emulator": qa.emulator,
        "physical": qa.physical, "verify": qa.verify, "endurance": lambda: qa.physical(endurance=True),
        **{key: lambda name=key: qa.physical(name) for key in PHYSICAL}}
    try:
        with ExitStack() as locks:
            locks.enter_context(exclusive("workspace:" + str(ROOT)))
            for resource in sorted(set(filter(None, (args.emulator, args.phone, args.sensor)))):
                locks.enter_context(exclusive("device:" + resource))
            if args.action == "upgrade":
                environment_ok = qa.execute("environment", qa.environment)
                native_ok = qa.execute("native-build", qa.native_ready if args.skip_build else qa.native_build,
                    reason="Existing build requested" if args.skip_build else None) if environment_ok else False
                if args.skip_build:
                    native_ok = qa.execute("native-provenance", qa.native_ready)
                qa.execute("python", qa.python if native_ok else lambda: (_ for _ in ()).throw(Blocked("Native build unavailable")))
                android_ok = qa.execute("android-build", qa.android_build, reason="Existing build requested" if args.skip_build else None)
                package_ok = qa.execute("package", qa.pin_package) if android_ok or args.skip_build else False
                for name in ("emulator", "physical", "verify"):
                    reason = "Outside selected scope" if (args.scope == "software" or
                        (args.scope == "emulator" and name in ("physical", "verify"))) else None
                    if name in ("physical", "verify") and not args.phone and args.scope == "full":
                        qa.execute(name, lambda: (_ for _ in ()).throw(Blocked("No --phone; real acquisition checks not run")))
                    elif name != "verify" and not package_ok and not reason:
                        qa.execute(name, lambda: (_ for _ in ()).throw(Blocked("No qualified package inputs")))
                    else:
                        qa.execute(name, functions[name], reason=reason)
                qa.execute("endurance", functions["endurance"], reason="Run explicitly with qa endurance --hours N; not part of the short upgrade suite")
            else:
                name = args.case_id if args.action == "case" else "endurance"
                qa.execute(name, functions[name])
                if name == "physical" or name in PHYSICAL or name == "endurance":
                    qa.execute("verify", qa.verify)
    except (Exception, KeyboardInterrupt) as failure:
        qa.report["cases"].append({"id": "coordinator", "status": "BLOCKED" if isinstance(failure, Blocked) else "FAIL", "error": str(failure)})
    return qa.finish()


if __name__ == "__main__":
    raise SystemExit(main())
