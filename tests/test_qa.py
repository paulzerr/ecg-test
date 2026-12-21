"""The harness must fail honestly, preserve evidence and never invent coverage."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "brainflow_driver"))
import qa
import qa_wire


def instrument(names, codes=None):
    codes = codes or [0] * len(names)
    lines = []
    for name, code in zip(names, codes):
        for status in (1, code):
            lines += ["INSTRUMENTATION_STATUS: class=Example", f"INSTRUMENTATION_STATUS: test={name}",
                      f"INSTRUMENTATION_STATUS_CODE: {status}"]
    return "\n".join(lines) + f"\nOK ({len(names)} tests)\nINSTRUMENTATION_CODE: -1\n"


class QAResultTests(unittest.TestCase):
    def test_instrumentation_requires_every_expected_completion(self):
        self.assertEqual(qa.instrumentation_result(instrument(["a", "b"]), ["a", "b"])["tests"], 2)
        for text in (instrument(["a"]), instrument(["a", "b"], [0, -4]),
                     instrument(["a", "b"], [0, -3]), instrument(["a", "b"], [0, -2]),
                     "OK (2 tests)", instrument(["a", "b"]) + "\nINSTRUMENTATION_FAILED: crashed"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                qa.instrumentation_result(text, ["a", "b"])

    def test_duplicate_completion_does_not_count_as_two_tests(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            qa.instrumentation_result(instrument(["a", "a"]))

    def test_timeout_keeps_full_output_exit_status_and_kills_descendants(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "timeout.log"
            script = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); print(p.pid,flush=True);time.sleep(30)"
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                qa.run_command([sys.executable, "-c", script], log, timeout=.2)
            report = json.loads(log.with_suffix(".command.json").read_text())
            self.assertTrue(report["timed_out"])
            self.assertNotEqual(report["returncode"], 0)
            pid = int(log.read_text().strip())
            status = Path(f"/proc/{pid}/status")
            if status.exists():
                # A dead child can remain a zombie briefly until init reaps it.
                self.assertIn("State:\tZ", status.read_text())

    def test_nonzero_command_keeps_original_error(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "failure.log"
            with self.assertRaisesRegex(RuntimeError, "exit=7"):
                qa.run_command([sys.executable, "-c", "import sys; print('original failure'); sys.exit(7)"], log, timeout=5)
            self.assertIn("original failure", log.read_text())
            self.assertEqual(json.loads(log.with_suffix(".command.json").read_text())["returncode"], 7)

    def test_resource_lock_excludes_another_process_and_releases(self):
        resource = f"qa-test-{os.getpid()}"
        code = "import qa;\nwith qa.exclusive(%r): print('acquired')" % resource
        env = dict(os.environ, PYTHONPATH=str(Path(qa.__file__).parent))
        with qa.exclusive(resource):
            other = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=5)
            self.assertNotEqual(other.returncode, 0)
            self.assertIn(b"already in use", other.stderr)
        other = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=5)
        self.assertEqual(other.returncode, 0)

    def make_runner(self, folder):
        args = qa.parser().parse_args(["case", "environment", "--output", str(Path(folder) / "run")])
        return qa.QA(args)

    def test_missing_hardware_is_blocked_without_any_adb_mutation(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.make_runner(folder)
            with patch.object(runner, "adb") as adb:
                self.assertFalse(runner.execute("physical", runner.physical))
                self.assertEqual(runner.finish(), 2)
                adb.assert_not_called()
            report = json.loads((runner.output / "report.json").read_text())
            self.assertFalse(report["physical_qualified"])
            self.assertEqual(report["cases"][0]["status"], "BLOCKED")

    def test_failure_is_preserved_if_later_case_passes(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.make_runner(folder)
            def fail():
                raise ValueError("original defect")
            runner.execute("first-attempt", fail)
            runner.execute("second-attempt", lambda: {"tests": 1})
            self.assertEqual(runner.finish(), 1)
            self.assertEqual([v["status"] for v in runner.report["cases"]], ["FAIL", "PASS"])
            self.assertIn("original defect", (runner.output / "summary.md").read_text())

    def test_output_must_be_new(self):
        with tempfile.TemporaryDirectory() as folder:
            self.make_runner(folder)
            with self.assertRaises(FileExistsError):
                self.make_runner(folder)

    def test_source_change_invalidates_run(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.make_runner(folder)
            with patch.object(qa, "source_state", return_value={"sha256": "different"}):
                self.assertEqual(runner.finish(), 1)
            self.assertEqual(runner.report["cases"][-1]["id"], "source-stability")

    def test_previous_apk_changes_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            runner = self.make_runner(folder)
            previous = root / "previous"; previous.mkdir()
            (previous / "candidate.apk").write_bytes(b"changed")
            (previous / "instrumentation.apk").write_bytes(b"instrumentation")
            qa.save(previous / "report.json", {"package": {"apk_sha256": "old", "test_apk_sha256": "old"}})
            runner.previous = previous
            with self.assertRaisesRegex(RuntimeError, "Previous pinned APKs changed"):
                runner.pin_package()

    def test_empty_recordings_cannot_qualify_acquisition(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.make_runner(folder)
            (runner.output / "recordings").mkdir()
            with self.assertRaises(qa.Blocked):
                runner.verify()

    def test_invalid_endurance_durations_are_rejected_before_hardware(self):
        with tempfile.TemporaryDirectory() as folder:
            for value in ("nan", "inf", "-1", "0", "169", "0.000000001"):
                with self.subTest(value=value), self.assertRaises(SystemExit):
                    qa.main(["endurance", "--hours", value, "--output", str(Path(folder) / "unused")])
            self.assertFalse((Path(folder) / "unused").exists())

    def test_collection_includes_actual_session_json_name(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.make_runner(folder)
            expected = {"movesense_hr2_20261221_203929_502_session.json", "movesense_hr2_20261221_203929_502_ecg.tsv"}
            with patch.object(runner, "adb", return_value=("\n".join(expected) + "\nnotes.txt\n").encode()):
                self.assertEqual(runner.remote_files(), expected)

    def test_timeout_cleanup_stops_remote_instrumentation_even_when_graceful_stop_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.make_runner(folder); runner.args.phone = "phone"
            calls = []
            def adb(*args, **kwargs):
                calls.append(args)
                if "dumpsys" in args:
                    return b"ServiceRecord{ RecordingService"
                if "startservice" in args:
                    raise RuntimeError("graceful stop unavailable")
                return b""
            with patch.object(runner, "adb", side_effect=adb):
                result = runner.cleanup_phone_timeout()
            self.assertTrue(result["forced_process_stop"])
            self.assertEqual(result["errors"], ["graceful stop unavailable"])
            self.assertTrue(any("force-stop" in call for call in calls))

    def test_mismatched_instrumentation_build_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.make_runner(folder)
            for name, metadata in (("app.apk", {"x": 1}), ("test.apk", {"x": 2})):
                with zipfile.ZipFile(Path(folder) / name, "w") as archive:
                    archive.writestr("assets/driver-build.json", json.dumps(metadata))
            runner.args.apk = Path(folder) / "app.apk"
            runner.args.test_apk = Path(folder) / "test.apk"
            with patch("check_android_package.check_package", return_value={"abis": []}):
                with self.assertRaisesRegex(RuntimeError, "different source builds"):
                    runner.pin_package()

    def test_apk_source_provenance_detects_added_changed_and_deleted_app_files(self):
        source = {"files": {"brainflow_driver/movesense_native.h": "driver", "brainflow_driver/build.py": "build",
            "brainflow_driver/build_android.py": "android", "brainflow_driver/android_ble_patches.py": "patch",
            "android/app/src/main/Main.java": "app"}}
        metadata = {"upstream_commit": "915009afb0a0ea41095dc9cf90e28a99bef8c38f", "board_id": 1003,
            "driver_files": {"movesense_native.h": "driver"}, "build_scripts": {"build.py": "build",
            "build_android.py": "android", "android_ble_patches.py": "patch"},
            "android_files": {"app/src/main/Main.java": "app"}}
        qa.verify_apk_sources(metadata, source)
        for replacement in ({"app/src/main/Main.java": "changed"}, {},
                            {"app/src/main/Main.java": "app", "app/src/main/New.java": "extra"}):
            with self.subTest(files=replacement), self.assertRaises(qa.Blocked):
                qa.verify_apk_sources(dict(metadata, android_files=replacement), source)


class QAWireTests(unittest.TestCase):
    def test_fragment_reassembly_retains_flat_file_basename_and_receipt_clock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); path = root / "movesense_hr2_test.json"
            payload = bytes(range(64)); stamp = bytes.fromhex("10000000")
            report = {"name": path.stem, "metadata": {"streams": {"ecg": {}}},
                "completion": {"native": {"transport": "native_gsp"}, "diagnostics": {"complete": True}},
                "segments": [{"started_monotonic_ns": 1, "generation": 1}],
                "device_before": [{"name": "sensor-before-1.json", "state": {"planned": [
                    {"subscribe_hex": "0107", "path": "/Meas/ECG/512"}]}}],
                "diagnostics_log": [{"kind": "notification", "raw": (b"\x02\x07" + stamp + payload[:20]).hex(),
                    "monotonic_ns": 10, "utc_ns": 20},
                    {"kind": "notification", "raw": (b"\x03\x07" + payload[20:]).hex(), "monotonic_ns": 11, "utc_ns": 21}]}
            qa.save(path, report)
            batch = SimpleNamespace(protocol=b"\x07" + stamp, data=payload, monotonic_ns=10, utc_ns=20)
            with patch.object(qa_wire, "file_batches", return_value=[(batch, 0, 0, 1)]) as parser:
                result = qa_wire.check(path)
            parser.assert_called_once_with(root / "movesense_hr2_test_ecg.tsv", "ecg")
            self.assertTrue(result["all_saved_data_exact_and_no_internal_omissions"])
            self.assertEqual(result["streams"]["ecg"]["file_samples"], 16)
            batch.monotonic_ns = 11
            with patch.object(qa_wire, "file_batches", return_value=[(batch, 0, 0, 1)]):
                result = qa_wire.check(path)
            self.assertFalse(result["all_saved_data_exact_and_no_internal_omissions"])


if __name__ == "__main__":
    unittest.main()
