import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from ecg_recorder import diagnostics
from ecg_recorder.checker import check_bundle
from ecg_recorder.recorder import Recorder
from ecg_recorder.replay import SyntheticSource


class DiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.output = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    async def test_cancelled_investigation_preserves_both_stages(self):
        with patch.object(diagnostics, "normal", AsyncMock(side_effect=asyncio.CancelledError())):
            bundle = await diagnostics.run_diagnostics(self.output, skip_reason="test")
        report = json.loads((bundle.with_suffix("") / "report.json").read_text())
        self.assertEqual(report["overall"], "INCOMPLETE")
        self.assertEqual(report["results"][-1]["name"], "real_sensor")
        self.assertEqual(report["results"][-1]["status"], "INCOMPLETE")
        self.assertEqual(check_bundle(bundle)["archive_integrity"], "PASS")

    async def test_wire_and_remembered_scenarios(self):
        await diagnostics.combined_fragments(self.output / "wire")
        await diagnostics.malformed_packets(self.output / "bad")
        await diagnostics.remembered_settings(self.output / "settings")

    async def test_missing_and_failed_physical_stage(self):
        # Synthetic scenarios have their own production-path tests. Here replace
        # them to isolate investigation-level status and bundle behavior.
        names = ("normal", "overload", "storage_failure", "reconnect", "stop_races",
                 "combined_fragments", "malformed_packets", "remembered_settings",
                 "corrupt_and_clocks", "clock_changes", "process_death")
        from contextlib import ExitStack
        with ExitStack() as stack:
            for name in names:
                stack.enter_context(patch.object(diagnostics, name, AsyncMock(return_value={})))
            stack.enter_context(patch("ecg_recorder.sensor.discover", AsyncMock(return_value=[])))
            bundle = await diagnostics.run_diagnostics(self.output / "missing")
            report = json.loads((bundle.with_suffix("") / "report.json").read_text())
            self.assertEqual(report["results"][-1]["status"], "NOT TESTED")
        with ExitStack() as stack:
            for name in names:
                stack.enter_context(patch.object(diagnostics, name, AsyncMock(return_value={})))
            stack.enter_context(patch("ecg_recorder.sensor.discover", AsyncMock(side_effect=OSError("D-Bus unavailable"))))
            bundle = await diagnostics.run_diagnostics(self.output / "failed")
            report = json.loads((bundle.with_suffix("") / "report.json").read_text())
            self.assertEqual(report["results"][-1]["status"], "FAIL")
            self.assertEqual(report["overall"], "FAIL")

    async def test_detailed_log_permission_failure_is_visible(self):
        real_open = Path.open
        def guarded_open(path, *args, **kwargs):
            if path.name == "debug.jsonl":
                raise PermissionError("Injected log permission failure")
            return real_open(path, *args, **kwargs)
        with patch.object(Path, "open", guarded_open):
            recorder = await diagnostics.capture(SyntheticSource(.1), self.output)
        self.assertEqual(recorder.state, "stopped")
        self.assertIsNone(recorder.error)
        trace = recorder.accounting()["diagnostics"]
        self.assertIn("permission failure", trace["error"])
        self.assertFalse(trace["complete"])
        self.assertEqual(check_bundle(recorder.bundle)["acquisition_quality"], "PASS")
