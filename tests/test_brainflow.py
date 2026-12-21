"""Exercise the real native board and stock writer, without Bluetooth hardware."""

import asyncio
from dataclasses import replace
from importlib.util import find_spec
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ecg_recorder.brainflow_format import (check_brainflow_session, encode_batch,
                                         file_batches, visible_boundary)
from ecg_recorder.brainflow_session import MovesenseSession
from ecg_recorder.movesense import GspFrames
from ecg_recorder.model import Batch, Stream


spec = find_spec("brainflow")
HAS_DRIVER = bool(spec and (Path(spec.origin).parent / "lib/movesense-build.json").exists())


class FixtureSource:
    label = "movesense-fixture"
    provenance = "SIMULATED"
    identity = {"family": "movesense", "serial": "fixture", "firmware": "fixture"}

    def __init__(self, packets=64, *, disconnect=False, silent=False, acc=True, transform=None):
        self.streams = {"ecg": Stream(512, "int32le", "ADC counts")}
        if acc:
            self.streams["acc"] = Stream(104, "float32le", "m/s^2", 3)
        self.packets, self.disconnect, self.silent = packets, disconnect, silent
        self.transform = transform
        self.connections = 0
        self.finished = asyncio.Event()
        self.callbacks = []
        self.originals = {key: [] for key in self.streams}

    async def run(self, emit, ready):
        self.connections += 1
        self.callbacks.append(emit)
        frames = GspFrames()
        frames.profiles = {1: (("ecg",), 16), 2: (("acc",), 8)}
        await ready()
        for number in range(self.packets):
            for key, reference, count in [("ecg", 1, 16), ("acc", 2, 8)]:
                if key not in self.streams or (self.silent and key == "acc"):
                    continue
                if key == "ecg":
                    data = struct.pack("<16i", *[number * 16 + i - 512 for i in range(16)])
                else:
                    data = struct.pack("<24I", *[0x3f123400 + number * 24 + i for i in range(24)])
                anchor = round(number * count * 1000 / self.streams[key].rate)
                packet = bytes([2, reference]) + struct.pack("<I", anchor) + data
                # Exercise the production fragment decoder as well as native storage.
                split = 37
                batches = frames.feed(packet[:split]) + frames.feed(bytes([3, reference]) + packet[split:])
                for batch in batches:
                    if self.transform:
                        batch = self.transform(batch, number)
                    self.originals[key].append(batch)
                    emit(batch)
            if number % 8 == 0:
                await asyncio.sleep(.001)
        if self.disconnect and self.connections == 1:
            raise ConnectionError("Fixture link loss")
        self.finished.set()
        await asyncio.Event().wait()


@unittest.skipUnless(HAS_DRIVER, "Install/build the optional Movesense BrainFlow driver")
class BrainFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.sessions = []

    async def asyncTearDown(self):
        for session in self.sessions:
            await session.stop()
        self.folder.cleanup()

    async def start_session(self, source=None, **options):
        source = source or FixtureSource()
        session = MovesenseSession(output=Path(self.folder.name), source=source, **options)
        self.sessions.append(session)
        await session.start()
        return session

    async def capture(self, **options):
        source = FixtureSource(**options)
        session = await self.start_session(source, acc_rate=104 if "acc" in source.streams else None)
        await session.wait_ready(4)
        await source.finished.wait()
        await session.stop()
        result = await session.check()
        return source, session, result

    async def test_real_writer_preserves_all_original_bits_and_clock_words(self):
        source, session, result = await self.capture()
        self.assertEqual(result["driver_to_file"], "PASS", result)
        for key in source.streams:
            decoded = [batch for batch, _, _, _ in file_batches(session.path / f"{key}.tsv", key)]
            self.assertEqual(decoded, source.originals[key])
            self.assertEqual(result["streams"][key]["samples"], 64 * (16 if key == "ecg" else 8))
        self.assertEqual(result["upstream_sample_loss"], "UNKNOWN")
        self.assertFalse((session.path / "debug.jsonl").exists())

    async def test_flat_android_recording_checks_without_creating_extra_files(self):
        import shutil
        _, session, _ = await self.capture()
        flat = Path(self.folder.name) / "flat"
        flat.mkdir()
        name = "movesense_hr2_20261221_120000_007"
        for stream in ("ecg", "acc"):
            shutil.copyfile(session.path / f"{stream}.tsv", flat / f"{name}_{stream}.tsv")
        report = flat / f"{name}_session.json"
        report.write_text(json.dumps({"format": "ecg-home-session-1", "name": name,
            "metadata": json.loads((session.path / "metadata.json").read_text()),
            "completion": json.loads((session.path / "completion.json").read_text())}))
        self.assertEqual(check_brainflow_session(report)["driver_to_file"], "PASS")
        self.assertEqual(len(list(flat.iterdir())), 3)
        ecg = flat / f"{name}_ecg.tsv"
        ecg.write_text(ecg.read_text().split("\n", 1)[1])
        self.assertEqual(check_brainflow_session(report)["driver_to_file"], "FAIL")

    async def test_cancelled_before_acquisition_has_no_data_not_corruption(self):
        import hashlib
        flat=Path(self.folder.name)/'cancelled';flat.mkdir()
        name='movesense_hr2_cancelled_007'
        accepted={key:{'samples':0,'batches':0,'sha256':hashlib.sha256().hexdigest()} for key in ('ecg','acc')}
        for key in accepted:(flat/f'{name}_{key}.tsv').write_text('')
        completion={'state':'cancelled','error':None,'acquisition_started':False,'accepted':accepted,
                    'received':{'ecg':0,'acc':0},'forwarded':{'ecg':0,'acc':0},'rejected':{'ecg':0,'acc':0}}
        report=flat/f'{name}_session.json'
        report.write_text(json.dumps({'format':'ecg-home-session-1','name':name,
            'metadata':{'streams':{'ecg':{'rate':512},'acc':{'rate':104}}},'completion':completion}))
        self.assertEqual(check_brainflow_session(report)['driver_to_file'],'NO_DATA')
        self.assertEqual(len(list(flat.iterdir())),3)
        completion['acquisition_started']=True
        report.write_text(json.dumps({'format':'ecg-home-session-1','name':name,
            'metadata':{'streams':{'ecg':{'rate':512},'acc':{'rate':104}}},'completion':completion}))
        self.assertEqual(check_brainflow_session(report)['driver_to_file'],'FAIL')
        # Cancellation cannot excuse a missing file or an inconsistent claimed count.
        completion['acquisition_started']=False;completion['accepted']['ecg']['samples']=1
        report.write_text(json.dumps({'format':'ecg-home-session-1','name':name,
            'metadata':{'streams':{'ecg':{'rate':512},'acc':{'rate':104}}},'completion':completion}))
        self.assertEqual(check_brainflow_session(report)['driver_to_file'],'FAIL')

    async def test_public_check_refuses_an_active_writer(self):
        session = await self.start_session()
        await session.wait_ready(4)
        with self.assertRaisesRegex(RuntimeError, "active writer"):
            await asyncio.to_thread(check_brainflow_session, session.path)
        await session.stop()
        self.assertIsNone(session.board)
        self.assertEqual(check_brainflow_session(session.path)["driver_to_file"], "PASS")

    async def test_concurrent_checks_persist_one_consistent_result(self):
        _, session, _ = await self.capture()
        results = await asyncio.gather(session.check(), session.check())
        self.assertTrue(all(result["driver_to_file"] == "PASS" for result in results))
        self.assertEqual(json.loads((session.path / "assessment.json").read_text()), results[-1])

    async def test_failed_release_keeps_ownership_and_refuses_file_verification(self):
        session = await self.start_session()
        await session.wait_ready(4)
        board = session.board
        try:
            with patch.object(board, "release_session", side_effect=RuntimeError("close failed")):
                await session.stop()
            self.assertIn("close failed", session.error)
            with self.assertRaisesRegex(RuntimeError, "Stop and close"):
                await session.check()
            with self.assertRaisesRegex(RuntimeError, "active writer"):
                check_brainflow_session(session.path)
        finally:
            board.release_session()
            session.board = None
            session._owner_lock.close()

    async def test_invalid_settings_fail_before_opening_files(self):
        for options in ({"queue_batches": .5}, {"queue_batches": True}, {"queue_batches": 1000001},
                        {"stall_seconds": float("nan")}, {"stop_seconds": float("inf")},
                        {"retry_seconds": float("nan")}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                MovesenseSession(output=Path(self.folder.name), **options)
        self.assertEqual(list(Path(self.folder.name).iterdir()), [])

    async def test_ecg_only_and_large_burst(self):
        _, _, result = await self.capture(packets=1000, acc=False)
        self.assertEqual(result["driver_to_file"], "PASS", result)
        self.assertEqual(result["streams"]["ecg"]["samples"], 16000)

    async def test_signed_zero_infinities_and_nan_payloads_preserved(self):
        def transform(batch, number):
            if batch.stream == "acc" and number == 0:
                words = [0x80000000, 0x7f800000, 0xff800000, 0x7fc01234, 0xffc05432, 0]
                return replace(batch, data=struct.pack("<6I", *words) + batch.data[24:])
            return batch
        source, session, result = await self.capture(transform=transform)
        self.assertEqual(result["driver_to_file"], "PASS", result)
        first = next(file_batches(session.path / "acc.tsv", "acc"))[0]
        self.assertEqual(first.data, source.originals["acc"][0].data)
        self.assertEqual(result["streams"]["acc"]["nonfinite_scalar_values"], 4)

    async def test_reconnect_keeps_sequence_and_fences_old_callbacks(self):
        source = FixtureSource(disconnect=True)
        session = await self.start_session(source, retry_seconds=.01)
        await session.wait_ready(4)
        await source.finished.wait()
        before = dict(session.accepted)
        source.callbacks[0](source.originals["ecg"][0])
        self.assertEqual(dict(session.accepted), before)
        await session.stop()
        self.assertEqual((await session.check())["driver_to_file"], "PASS")
        self.assertEqual(len(session.segments), 2)
        self.assertEqual(session.stale_batches, 1)
        generations = {g for _, _, _, g in file_batches(session.path / "ecg.tsv", "ecg")}
        self.assertEqual(generations, {1, 2})

    async def test_one_missing_stream_never_reports_recording(self):
        source = FixtureSource(silent=True)
        session = await self.start_session(source, stall_seconds=.3, retry_seconds=.01)
        with self.assertRaises(TimeoutError):
            await session.wait_ready(.7)
        self.assertFalse(session._ever_recorded)
        self.assertGreaterEqual(source.connections, 2)
        await session.stop()
        self.assertEqual((await session.check())["driver_to_file"], "FAIL")

    async def test_repeat_start_stop_and_immediate_stop(self):
        session = await self.start_session()
        self.assertIs(await session.start(), session)
        await asyncio.wait_for(asyncio.gather(session.stop(), session.stop()), 2)
        self.assertEqual(await session.stop(), session.path)
        self.assertFalse(session.writer.is_alive())
        self.assertEqual(session.state, "failed")

    async def test_opening_failure_releases_owner_without_starting_acquisition(self):
        source = FixtureSource()
        session = MovesenseSession(output=Path(self.folder.name), source=source)
        with patch("ecg_recorder.brainflow_session.atomic_json", side_effect=OSError("test disk full")):
            with self.assertRaisesRegex(OSError, "test disk full"):
                await session.start()
        self.assertTrue(session._owner_lock.closed)
        self.assertEqual(source.connections, 0)
        self.assertEqual(session.state, "failed")

    async def test_complete_batch_tail_loss_detected_by_independent_totals(self):
        _, session, _ = await self.capture()
        file = session.path / "ecg.tsv"
        lines = file.read_text().splitlines(keepends=True)
        file.write_text("".join(lines[:-16]))
        result = check_brainflow_session(session.path)
        self.assertEqual(result["file_integrity"], "PASS")
        self.assertEqual(result["driver_to_file"], "FAIL")

    async def test_native_word_and_receipt_metadata_corruption_detected(self):
        _, session, _ = await self.capture()
        file = session.path / "acc.tsv"
        original = file.read_text()
        for column in (4, 13):
            lines = original.splitlines(keepends=True)
            row = lines[0].split()
            row[column] = str(int(float(row[column])) + 1)
            lines[0] = "\t".join(row) + "\n"
            file.write_text("".join(lines))
            self.assertEqual(check_brainflow_session(session.path)["driver_to_file"], "FAIL")
        file.write_text(original[:-5])
        self.assertEqual(check_brainflow_session(session.path)["file_integrity"], "FAIL")

    async def test_missing_final_accounting_is_unknown(self):
        _, session, _ = await self.capture()
        (session.path / "completion.json").unlink()
        self.assertEqual(check_brainflow_session(session.path)["driver_to_file"], "UNKNOWN")

    async def test_queue_exhaustion_is_visible_and_drains_accepted_data(self):
        # Submit synchronously faster than the worker can acquire Python's GIL.
        session = await self.start_session(FixtureSource(packets=1), queue_batches=1)
        await session.source.finished.wait()
        await session.wait()
        self.assertIn("queue exhausted", session.error.lower())
        self.assertGreater(sum(session.rejected.values()), 0)
        self.assertEqual((await session.check())["driver_to_file"], "FAIL")

    async def test_diagnostics_separate_from_measurement_recording(self):
        session = await self.start_session(logs=True)
        await session.wait_ready(4)
        await session.stop()
        self.assertEqual((await session.check())["driver_to_file"], "PASS")
        self.assertTrue((session.path / "debug.jsonl").exists())

    async def test_native_rejects_bad_batch_before_partial_admission(self):
        import numpy as np
        from brainflow.board_shim import BoardShim, BrainFlowInputParams
        board = BoardShim(1001, BrainFlowInputParams())
        board.prepare_session()
        try:
            board.start_stream()
            raw = struct.pack("<16i", *range(16))
            batch = Batch.received("ecg", raw, 16, 1000,
                                  "movesense_uptime_ms_batch_first_anchor", b"\x01" + struct.pack("<I", 1000))
            packet = bytearray(encode_batch(batch, 0, 0, 1))
            struct.pack_into("<d", packet, 8 + (15 * 19) * 8, 999)
            with self.assertRaises(Exception):
                board.config_board_with_bytes(np.frombuffer(packet, dtype=np.uint8))
            self.assertEqual(json.loads(board.config_board("status"))["samples"], [0, 0])
        finally:
            board.release_session()

    async def test_device_wrap_reset_and_host_clock_step_remain_visible(self):
        def transform(batch, number):
            anchor = (0xffffff00 + batch.device_timestamp) % 2**32
            if number >= 48:
                anchor = 100 + number
            return replace(batch, device_timestamp=anchor,
                           protocol=batch.protocol[:1] + struct.pack("<I", anchor),
                           utc_ns=batch.utc_ns + (1_000_000_000 if number >= 32 else 0))
        _, _, result = await self.capture(transform=transform)
        self.assertEqual(result["driver_to_file"], "PASS")
        timing = result["streams"]["ecg"]["timing"]
        self.assertEqual(timing["device_clock_wraps"], 1)
        self.assertGreater(timing["device_anchor_irregularities"], 0)
        self.assertEqual(timing["host_wall_clock_steps_over_5ms"], 1)

    async def test_slow_writer_absorbed_without_losing_accepted_samples(self):
        session = await self.start_session()
        original = session.board.config_board_with_bytes
        def slow(packet):
            time.sleep(.002)
            original(packet)
        session.board.config_board_with_bytes = slow
        await session.wait_ready(4)
        await session.source.finished.wait()
        await session.stop()
        self.assertEqual((await session.check())["driver_to_file"], "PASS")
        self.assertGreater(session.high_water, 1)

    async def test_regular_device_anchors_do_not_hide_delivery_clock_disagreement(self):
        mono, utc = time.monotonic_ns(), time.time_ns()
        def transform(batch, number):
            # Regular device anchors; 0.5 seconds of host time per batch.
            elapsed = (number - 64) * 500_000_000
            return replace(batch, monotonic_ns=mono + elapsed, utc_ns=utc + elapsed)
        source = FixtureSource(transform=transform)
        source.provenance = "PHYSICAL"  # Deliberately enable the physical clock policy in this fixture.
        session = await self.start_session(source)
        await session.wait_ready(4)
        await session.stop()
        result = await session.check()
        self.assertEqual(result["driver_to_file"], "PASS")
        timing = result["streams"]["ecg"]["timing"]
        self.assertEqual(timing["device_anchor_irregularities"], 0)
        self.assertGreater(timing["clock_or_delivery_disagreements"], 0)

    async def test_blocked_writer_stop_deadline_does_not_claim_closed_file(self):
        session = await self.start_session(stop_seconds=.05)
        original = session.board.config_board_with_bytes
        blocked, release = threading.Event(), threading.Event()
        def stalled(packet):
            blocked.set()
            release.wait(3)
            original(packet)
        session.board.config_board_with_bytes = stalled
        try:
            await asyncio.wait_for(asyncio.to_thread(blocked.wait), 1)
            await session.stop()
            self.assertTrue(session.writer.is_alive())
            self.assertIn("deadline exceeded", session.error)
            with self.assertRaises(RuntimeError):
                await session.check()
        finally:
            release.set()
            await asyncio.to_thread(session.writer.join, 3)


@unittest.skipUnless(HAS_DRIVER, "Install/build the optional Movesense BrainFlow driver")
class BrainFlowProcessTests(unittest.TestCase):
    def test_killed_process_leaves_unknown_completion_and_checker_preserves_files(self):
        script = '''
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, 'tests')
from test_brainflow import FixtureSource
from brainflow.board_shim import BoardShim
from ecg_recorder.brainflow_session import MovesenseSession
BoardShim.disable_board_logger()
async def main():
    session = await MovesenseSession(output=Path(sys.argv[1]), source=FixtureSource(packets=128)).start()
    await session.wait_ready(4)
    (Path(sys.argv[1]) / 'ready.json').write_text(json.dumps({'session': str(session.path)}))
    await asyncio.Event().wait()
asyncio.run(main())
'''
        with tempfile.TemporaryDirectory() as output:
            child = subprocess.Popen([sys.executable, "-c", script, output], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            ready = Path(output) / "ready.json"
            try:
                deadline = time.monotonic() + 6
                while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
            finally:
                child.kill()
                child.communicate(timeout=3)
            session = Path(json.loads(ready.read_text())["session"])
            before = {p.name: p.read_bytes() for p in session.glob("*.tsv")}
            result = check_brainflow_session(session)
            self.assertEqual(result["driver_to_file"], "UNKNOWN")
            self.assertEqual(result["completion"], "UNKNOWN")
            self.assertEqual({p.name: p.read_bytes() for p in session.glob("*.tsv")}, before)

    def test_file_limit_is_detected_by_final_verification(self):
        script = '''
import asyncio, json, resource, signal, sys
from pathlib import Path
sys.path.insert(0, 'tests')
from test_brainflow import FixtureSource
from ecg_recorder.brainflow_session import MovesenseSession
async def main():
    session = await MovesenseSession(output=Path(sys.argv[1]), source=FixtureSource(packets=128)).start()
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (16384, 16384))
    await session.source.finished.wait()
    await asyncio.sleep(.2)
    await session.stop()
    result = await session.check()
    assert result['driver_to_file'] == 'FAIL', result
    assert session.state == 'failed', session.state
    print(json.dumps(result))
asyncio.run(main())
'''
        with tempfile.TemporaryDirectory() as output:
            result = subprocess.run([sys.executable, "-c", script, output], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
