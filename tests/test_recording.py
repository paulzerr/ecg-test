import asyncio
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from ecg_recorder.checker import check_session, check_bundle
from ecg_recorder.diagnostics import (capture, exact, normal, overload, storage_failure,
                                       reconnect, stop_races, corrupt_and_clocks, clock_changes, process_death)
from ecg_recorder.model import Batch, Stream
from ecg_recorder.recorder import Recorder
from ecg_recorder.replay import SyntheticSource
from ecg_recorder.store import Store, deliver
from ecg_recorder.recovery import recover


class RecordingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.output = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    async def test_complete_native_path_rotation_and_omission(self):
        source = SyntheticSource(.2)
        recorder = await capture(source, self.output,
                                 store_factory=lambda *a, **k: Store(*a, rotate_bytes=4096, **k))
        exact(recorder, source)
        self.assertGreater(len(list(recorder.store.path.glob("native-*.bin"))), 1)
        expected = source.expected()
        expected["counts"]["ecg"] += 16
        self.assertEqual(check_session(recorder.store.path, expected)["acquisition_quality"], "FAIL")
        self.assertEqual(check_bundle(recorder.bundle)["file_integrity"], "PASS")
        self.assertEqual(deliver(recorder.store.path), recorder.bundle)

    async def test_pause_then_exact_recovery(self):
        evidence = await normal(self.output, pause=.1)
        self.assertGreater(evidence["accounting"]["high_water_batches"], 10)
        self.assertGreaterEqual(evidence["accounting"]["max_commit_latency_ns"], 100_000_000)

    async def test_overload(self):
        await overload(self.output)

    async def test_disk_failure(self):
        await storage_failure(self.output)

    async def test_reconnect_same_session(self):
        await reconnect(self.output)

    async def test_per_stream_watchdog(self):
        await reconnect(self.output, silent=True)

    async def test_stop_races(self):
        await stop_races(self.output)

    async def test_corruption(self):
        await corrupt_and_clocks(self.output)

    async def test_clock_reset_wrap_and_host_change(self):
        await clock_changes(self.output)

    async def test_variable_batches_use_first_or_last_anchor_counts_and_detect_a_gap(self):
        for anchor in ("first", "last"):
            with self.subTest(anchor=anchor):
                streams = {"acc": Stream(100, "int16le", "millig", 3)}
                store = Store(self.output, anchor, streams)
                # Same acquisition: batch sizes 1, 8, 2; then a 500 ms hole.
                timestamps = [1000, 1010, 1090, 1610] if anchor == "first" else [1000, 1080, 1100, 1620]
                for count, timestamp in zip([1, 8, 2, 2], timestamps):
                    provenance = ("movesense_uptime_ms_batch_first_anchor" if anchor == "first"
                                  else "polar_epoch2000_ns_batch_last_anchor_untrusted")
                    store.append(Batch.received("acc", b"\0" * count * 6, count,
                                               timestamp if anchor == "first" else timestamp * 1_000_000,
                                               provenance), 1)
                store.close()
                try:
                    result = check_session(store.path)
                    self.assertEqual(result["file_integrity"], "PASS")
                    self.assertEqual(result["discontinuity_count"], 1)
                    self.assertEqual(result["discontinuities"][0]["sequence"], 3)
                    self.assertIsNone(result["discontinuities"][0]["missing_samples"])
                finally:
                    store.owner_lock.close()

    async def test_process_death_at_storage_boundaries(self):
        await process_death(self.output)

    async def test_logs_pinned_and_stale_callbacks_fenced(self):
        source = SyntheticSource(.05)
        recorder = await Recorder(source, self.output).start()
        await source.finished.wait()
        await recorder.stop()
        before = dict(recorder.received)
        recorder.submit(Batch.received("ecg", b"\0" * 4, 1, 0, "anchor"), recorder.generation)
        self.assertEqual(dict(recorder.received), before)
        self.assertEqual(recorder.stale_batches, 1)
        self.assertFalse((recorder.store.path / "debug.jsonl").exists())
        self.assertFalse(json.loads((recorder.store.path / "metadata.json").read_text())["logs"])

    async def test_start_repeated_and_wrong_batch(self):
        class Invalid(SyntheticSource):
            async def run(self, emit, ready):
                await ready()
                emit(Batch.received("ecg", b"bad", 1, 1, "anchor"))
                self.finished.set()
                await asyncio.Event().wait()
        source = Invalid()
        recorder = await Recorder(source, self.output).start()
        self.assertIs(await recorder.start(), recorder)
        await source.finished.wait()
        await recorder.stop()
        self.assertIn("Invalid data", recorder.error)
        self.assertEqual(recorder.rejected["ecg"], 1)

    async def test_concurrent_start_stop_creates_only_one_owner(self):
        recorder = Recorder(SyntheticSource(.1), self.output)
        await asyncio.gather(recorder.start(), recorder.start(), recorder.stop())
        self.assertEqual(recorder.state, "stopped")
        self.assertEqual(len(list(self.output.glob("*.session"))), 1)
        self.assertFalse(recorder.writer.is_alive())

    async def test_stop_with_full_queue_drains_all_accepted_data(self):
        class Burst(SyntheticSource):
            async def run(self, emit, ready):
                await ready()
                for index in range(8):
                    emit(Batch.received("ecg", bytes([index]) * 64, 16, index * 32,
                                       "movesense_uptime_ms_batch_first_anchor"))
                self.finished.set()
                await asyncio.Event().wait()
        from ecg_recorder.diagnostics import FaultStore
        source = Burst()
        recorder = await capture(source, self.output, queue_batches=8,
                                 store_factory=lambda *a, **k: FaultStore(*a, pause=.1, **k))
        self.assertFalse(recorder.error)
        self.assertEqual(recorder.received["ecg"], 128)
        self.assertEqual(recorder.store.committed["ecg"], 128)
        self.assertEqual(sum(recorder.rejected.values()), 0)

    async def test_blocked_writer_deadline_is_incomplete(self):
        release, entered = threading.Event(), threading.Event()
        class Blocked(Store):
            def append(self, batch, generation):
                entered.set()
                release.wait()
                super().append(batch, generation)
        source = SyntheticSource(.1)
        recorder = await Recorder(source, self.output, store_factory=Blocked, stop_seconds=.03).start()
        try:
            await source.finished.wait()
            await asyncio.to_thread(entered.wait, 1)
            await recorder.stop()
            self.assertEqual(recorder.state, "failed")
            self.assertIn("not declared flushed", recorder.error)
            self.assertIsNone(recorder.bundle)
            self.assertFalse(list(self.output.glob("*.zip")))
        finally:
            release.set()
            await asyncio.to_thread(recorder.writer.join, 2)

    async def test_changed_identity_is_rejected(self):
        class Changed(SyntheticSource):
            async def run(self, emit, ready):
                self.connections += 1
                if self.connections > 1:
                    self.identity = self.identity | {"serial": "wrong-sensor"}
                await ready()
                raise ConnectionError("Injected outage")
        recorder = await Recorder(Changed(), self.output, retry_seconds=.01).start()
        await asyncio.wait_for(recorder.wait(), 3)
        self.assertEqual(recorder.state, "failed")
        self.assertIn("identity", recorder.error)

    async def test_delivery_retry_after_missing_receipt_uses_exact_existing_zip(self):
        source = SyntheticSource(.1)
        recorder = await capture(source, self.output)
        from ecg_recorder.store import file_hash
        digest = file_hash(recorder.bundle)
        (recorder.store.path / "delivery.json").unlink()
        result = recover(recorder.store.path, finalize=True)
        self.assertEqual(result["action"], "verified existing delivery")
        self.assertEqual(file_hash(recorder.bundle), digest)
        self.assertEqual(check_session(recorder.store.path)["delivery_completion"], "PASS")

    async def test_recovery_cannot_finalize_an_active_writer(self):
        source = SyntheticSource(.1)
        recorder = await Recorder(source, self.output).start()
        try:
            await source.finished.wait()
            with self.assertRaisesRegex(RuntimeError, "active writer"):
                await asyncio.to_thread(recover, recorder.store.path, finalize=True)
            self.assertTrue(json.loads((recorder.store.path / "intent.json").read_text())["desired"])
        finally:
            await recorder.stop()
