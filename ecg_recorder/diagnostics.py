"""Fault schedules use the production recorder/store; physical evidence is separate."""

import asyncio
from dataclasses import replace
from datetime import datetime
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import struct
import sys
import time
import tracemalloc
import uuid
import zipfile

from .checker import check_session, check_bundle, records
from .model import Batch
from .recorder import Recorder
from .recovery import recover
from .replay import SyntheticSource
from .store import Store, atomic_json, file_hash, sync_directory


async def capture(source, output: Path, **options) -> Recorder:
    recorder = await Recorder(source, output, logs=True, **options).start()
    finished = asyncio.create_task(source.finished.wait())
    try:
        done, _ = await asyncio.wait([finished, recorder.task], timeout=10,
                                     return_when=asyncio.FIRST_COMPLETED)
        if not done:
            raise TimeoutError("Synthetic scenario deadline exceeded")
    finally:
        finished.cancel()
        await asyncio.gather(finished, return_exceptions=True)
        await recorder.stop()
    return recorder


def exact(recorder: Recorder, source: SyntheticSource) -> dict:
    expected = source.expected()
    atomic_json(recorder.store.path / "known-input.json", expected)
    result = check_session(recorder.store.path, expected)
    assert recorder.error is None, recorder.error
    assert result["file_integrity"] == "PASS", result
    assert result["acquisition_quality"] == "PASS", result
    assert result["delivery_completion"] == "PASS", result
    assert not any(recorder.rejected.values()), recorder.accounting()
    return {"assessment": result, "accounting": recorder.accounting(), "session": recorder.store.path.name}


class FaultStore(Store):
    def __init__(self, *args, pause: float = 0, fail_after: int | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.pause, self.fail_after = pause, fail_after

    def append(self, batch, generation):
        if self.pause:
            time.sleep(self.pause)
            self.pause = 0
        if self.fail_after is not None and self.sequence >= self.fail_after:
            raise OSError(28, "Injected disk full")
        super().append(batch, generation)


class ReconnectSource(SyntheticSource):
    def __init__(self, *, silent: bool = False):
        super().__init__(.1)
        self.silent = silent

    async def run(self, emit, ready):
        if self.connections == 0:
            self.connections += 1
            await ready()
            if self.silent:
                # ECG remains alive while motion is silent, testing per-stream liveness.
                while True:
                    emit(Batch.received("ecg", b"\0" * 64, 16, 0, "movesense_uptime_ms_batch_first_anchor"))
                    await asyncio.sleep(.01)
            raise ConnectionError("Injected radio outage")
        await super().run(emit, ready)


async def normal(output: Path, *, realtime: bool = False, pause: float = 0) -> dict:
    source = SyntheticSource(2, realtime=realtime)
    factory = lambda *args, **kwargs: FaultStore(*args, pause=pause, **kwargs)
    start = time.monotonic()
    recorder = await capture(source, output, store_factory=factory)
    return exact(recorder, source) | {"elapsed_seconds": time.monotonic() - start,
                                     "clock_mode": "REALTIME" if realtime else "ACCELERATED"}


async def overload(output: Path) -> dict:
    source = SyntheticSource(.2)
    recorder = await capture(source, output, queue_batches=2,
                             store_factory=lambda *a, **k: FaultStore(*a, pause=.1, **k))
    report = check_session(recorder.store.path, source.expected())
    assert recorder.state == "failed" and "queue exhausted" in recorder.error.lower(), recorder.accounting()
    assert sum(recorder.rejected.values()) > 0, recorder.accounting()
    assert report["acquisition_quality"] == "FAIL", report
    assert report["file_integrity"] == "PASS", report
    assert source.connections == 1
    return {"recording_quality": "FAIL", "handling": "PASS", "accounting": recorder.accounting()}


async def storage_failure(output: Path) -> dict:
    source = SyntheticSource(.2)
    recorder = await capture(source, output,
                             store_factory=lambda *a, **k: FaultStore(*a, fail_after=5, **k))
    report = check_session(recorder.store.path)
    assert recorder.state == "failed" and "Storage failure" in recorder.error, recorder.accounting()
    assert report["acquisition_quality"] == "FAIL", report
    assert report["records"] == 5, report
    assert source.connections == 1
    return {"recording_quality": "FAIL", "handling": "PASS", "retained_records": report["records"]}


async def reconnect(output: Path, *, silent: bool = False) -> dict:
    source = ReconnectSource(silent=silent)
    recorder = await capture(source, output, stall_seconds=.08, retry_seconds=.01)
    report = check_session(recorder.store.path)
    assert recorder.error is None and source.connections == 2, recorder.accounting()
    assert recorder.gaps and set(report["counts"]) == set(source.streams), report
    assert report["acquisition_quality"] == "UNKNOWN", report
    return {"session": recorder.store.session_id, "connections": source.connections,
            "gaps": recorder.gaps, "recording_quality": "UNKNOWN"}


async def stop_races(output: Path) -> dict:
    immediate = await Recorder(SyntheticSource(.1), output / "immediate").start()
    await asyncio.gather(immediate.stop(), immediate.stop())
    assert immediate.state == "stopped" and not immediate.writer.is_alive()

    class Connecting(SyntheticSource):
        async def run(self, emit, ready):
            self.connections += 1
            await asyncio.sleep(10)
            await ready()

    connecting = await Recorder(Connecting(), output / "connecting").start()
    await asyncio.sleep(.03)
    await connecting.stop()
    assert connecting.state == "stopped" and connecting.generation == 1

    class Retrying(SyntheticSource):
        async def run(self, emit, ready):
            self.connections += 1
            raise ConnectionError("Injected unavailable sensor")

    retrying = await Recorder(Retrying(), output / "retrying", retry_seconds=10).start()
    await asyncio.sleep(.04)
    await retrying.stop()
    assert retrying.state == "stopped" and retrying.generation == 1
    concurrent = Recorder(SyntheticSource(.1), output / "concurrent")
    await asyncio.gather(concurrent.start(), concurrent.start(), concurrent.stop())
    assert concurrent.state == "stopped" and len(list((output / "concurrent").glob("*.session"))) == 1

    class Burst(SyntheticSource):
        async def run(self, emit, ready):
            await ready()
            for index in range(8):
                emit(Batch.received("ecg", bytes([index]) * 64, 16, index * 32,
                                   "movesense_uptime_ms_batch_first_anchor"))
            self.finished.set()
            await asyncio.Event().wait()
    full = await capture(Burst(), output / "full", queue_batches=8,
                         store_factory=lambda *a, **k: FaultStore(*a, pause=.1, **k))
    assert not full.error and full.store.committed["ecg"] == full.received["ecg"] == 128
    return {"immediate_repeated_stop": "PASS", "connect_stop": "PASS", "backoff_stop": "PASS",
            "concurrent_start_stop": "PASS", "full_queue_stop": "PASS"}


async def combined_fragments(output: Path) -> dict:
    from .movesense import GspFrames
    class WireSource(SyntheticSource):
        async def run(self, emit, ready):
            await ready()
            decoder = GspFrames()
            decoder.profiles = {100: (("ecg",), 16), 99: (("acc", "gyro", "magn"), 8)}
            for index in range(64):
                ecg = struct.pack("<16i", *(range(index * 16, (index + 1) * 16)))
                # Include native signed zero and NaN bits without converting floats.
                motion = struct.pack("<72I", *([0x80000000, 0x7fc01234, 0x3f800000] * 24))
                for key, data, count in [("ecg", ecg, 16), ("acc", motion[:96], 8),
                                          ("gyro", motion[96:192], 8), ("magn", motion[192:], 8)]:
                    self.counts[key] += count
                    self.batches[key] += 1
                    self.hashes.setdefault(key, hashlib.sha256()).update(data)
                first = b"\x02\x63" + struct.pack("<I", round(index * 8000 / 1666)) + motion[:150]
                assert decoder.feed(first) == []
                for batch in decoder.feed(b"\x02\x64" + struct.pack("<I", index * 31) + ecg):
                    emit(batch)
                for batch in decoder.feed(b"\x03\x63" + motion[150:]):
                    emit(batch)
                await asyncio.sleep(0)
            self.finished.set()
            await asyncio.Event().wait()
    source = WireSource()
    recorder = await capture(source, output)
    return exact(recorder, source) | {"wire_provenance": "CONSTRUCTED", "motion_samples_per_batch": 8}


async def malformed_packets(output: Path) -> dict:
    from .movesense import GspFrames
    class Malformed(SyntheticSource):
        async def run(self, emit, ready):
            await ready()
            decoder = GspFrames()
            decoder.profiles[100] = (("ecg",), 16)
            decoder.feed(b"\x02\x64abc")
            # A second DATA cannot silently replace an unfinished first batch.
            decoder.feed(b"\x02\x64def")
    recorder = await Recorder(Malformed(), output).start()
    await asyncio.wait_for(recorder.wait(), 3)
    assert recorder.state == "failed" and "fragmented" in recorder.error
    assert not recorder.store.counts
    return {"malformed_stream_stopped": True, "fabricated_samples": 0, "reason": recorder.error}


async def remembered_settings(output: Path) -> dict:
    from unittest.mock import AsyncMock, patch
    from .sensor import BleSource
    from .settings import read_settings, save_settings
    output.mkdir(parents=True)
    path = output / "settings.json"
    devices = [{"address": "NEW", "name": "Movesense ABC", "family": "movesense"},
               {"address": "OTHER", "name": "Movesense XYZ", "family": "movesense"}]
    save_settings(path, sensor={"serial": "ABC", "family": "movesense", "address": "OLD"})
    with patch("ecg_recorder.sensor.discover", AsyncMock(return_value=devices)) as discovery:
        source = BleSource(settings_path=path)
        assert await source._locate() == ("OLD", "ABC")
        discovery.assert_not_awaited()
        assert await source._locate() == ("NEW", "ABC")
        assert await BleSource("XYZ", settings_path=path)._locate() == ("OTHER", "XYZ")
        source.pinned = "XYZ"
        assert await source._locate() == ("OTHER", "XYZ")
        path.write_text("{")
        assert read_settings(path) == {}
        assert await BleSource(settings_path=path)._locate() == ("NEW", "ABC")
    return {"cached_reuse": "PASS", "stale_rediscovery": "PASS", "explicit_selection": "PASS",
            "reconnect_pinned_selection": "PASS", "corrupt_settings_fallback": "PASS",
            "scope": "Selection logic with mocked BLE discovery; physical identity validation remains separate"}


async def corrupt_and_clocks(output: Path) -> dict:
    source = SyntheticSource(.1)
    recorder = await capture(source, output)
    chunk = next(recorder.store.path.glob("native-*.bin"))
    with chunk.open("r+b") as file:
        file.seek(-1, 2)
        byte = file.read(1)
        file.seek(-1, 2)
        file.write(bytes([byte[0] ^ 1]))
    before = file_hash(chunk)
    checked = check_session(recorder.store.path)
    assert checked["file_integrity"] == "FAIL" and checked["valid_prefixes"][chunk.name] < chunk.stat().st_size
    recover(recorder.store.path)
    assert file_hash(chunk) == before
    return {"corruption_detected": "PASS", "original_unchanged": True,
            "valid_prefixes": checked["valid_prefixes"]}


async def clock_changes(output: Path) -> dict:
    class ClockSource(SyntheticSource):
        async def run(self, emit, ready):
            self.connections += 1
            await ready()
            for index, timestamp in enumerate([2**32 - 1, 0, 1000, 1]):
                for key in self.streams:
                    count = 16 if key == "ecg" else 8
                    data = b"\0" * count * (4 if key == "ecg" else 12)
                    batch = Batch.received(key, data, count, timestamp,
                                           "movesense_uptime_ms_batch_first_anchor")
                    emit(replace(batch, utc_ns=batch.utc_ns + (10**12 if index == 2 else 0)))
            self.finished.set()
            await asyncio.Event().wait()
    source = ClockSource()
    recorder = await capture(source, output)
    report = check_session(recorder.store.path)
    assert {item["kind"] for item in report["discontinuities"]} == {"device_timestamp", "host_clock_change"}
    timestamps = []
    for chunk in sorted(recorder.store.path.glob("native-*.bin")):
        with chunk.open("rb") as file:
            timestamps.extend(batch.device_timestamp for _, batch, _ in records(file) if batch.stream == "ecg")
    assert timestamps == [2**32 - 1, 0, 1000, 1], timestamps
    return {"timestamps_preserved": timestamps, "discontinuities": report["discontinuities"]}


def crash_child(output: Path, stage: str) -> None:
    """A real subprocess waits at a known storage boundary for SIGKILL."""
    source = SyntheticSource(20, realtime=True)
    class CrashStore(Store):
        def append(self, batch, generation):
            super().append(batch, generation)
            if stage == "append" and self.sequence == 10:
                (output / "kill-ready").write_text(str(self.path))
                while True:
                    time.sleep(1)

        def commit(self):
            super().commit()
            if stage == "commit" and self.sequence >= 10:
                (output / "kill-ready").write_text(str(self.path))
                while True:
                    time.sleep(1)

        def finalize(self, accounting):
            if stage == "finalization":
                original_write = zipfile.ZipFile.write
                def interrupted_write(archive, *args, **kwargs):
                    result = original_write(archive, *args, **kwargs)
                    archive.fp.flush()
                    os.fsync(archive.fp.fileno())
                    (output / "kill-ready").write_text(str(self.path))
                    while True:
                        time.sleep(1)
                    return result
                zipfile.ZipFile.write = interrupted_write
            return super().finalize(accounting)

    async def run():
        recorder = await Recorder(source, output, logs=True, store_factory=CrashStore).start()
        if stage == "finalization":
            await asyncio.sleep(.2)
            await recorder.stop()
        else:
            await recorder.wait()
    asyncio.run(run())


async def process_death(output: Path) -> dict:
    results = {}
    for stage in ("append", "commit", "finalization"):
        folder = output / stage
        folder.mkdir(parents=True)
        process = subprocess.Popen([sys.executable, "-m", "ecg_recorder.diagnostics", str(folder), stage],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 8
            marker = folder / "kill-ready"
            while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                await asyncio.sleep(.02)
            assert marker.exists(), f"Child did not reach {stage} boundary (exit={process.poll()})"
            path = Path(marker.read_text())
            process.kill()
            await asyncio.to_thread(process.wait, 5)
            assert process.returncode == -signal.SIGKILL
            before = {p.name: file_hash(p) for p in path.glob("native-*.bin")}
            prior_intent = json.loads((path / "intent.json").read_text())
            report = await asyncio.to_thread(recover, path, finalize=True)
            assert report["resumed"] is False
            assert before == {p.name: file_hash(p) for p in path.glob("native-*.bin")}
            assert not json.loads((path / "intent.json").read_text())["desired"]
            if stage == "finalization":
                assert prior_intent["desired"] is False
            results[stage] = {"killed_child": True, "preserved_originals": True,
                              "prior_desired": prior_intent["desired"],
                              "valid_prefixes": report["assessment"]["valid_prefixes"]}
        finally:
            if process.poll() is None:
                process.kill()
                await asyncio.to_thread(process.wait)
            process.stderr.close()
    return results


async def run_diagnostics(output: Path, *, physical_source=None, physical_seconds: float = 10,
                          skip_reason: str | None = None) -> Path:
    if physical_seconds <= 0:
        raise ValueError("Positive physical trial duration required")
    output.mkdir(parents=True, exist_ok=True)
    root = output / f"investigation-{datetime.now().astimezone():%Y%m%dT%H%M%S%z}-{uuid.uuid4().hex[:8]}"
    root.mkdir()
    tracing_started = not tracemalloc.is_tracing()
    if tracing_started:
        tracemalloc.start()
    started, cpu_started = time.monotonic(), time.process_time()
    report = {"environment": {"python": sys.version, "platform": platform.platform(), "bleak": version("bleak")},
              "implementation_sha256": {path.name: file_hash(path) for path in Path(__file__).parent.glob("*.py")},
              "physical_seconds": physical_seconds, "results": [], "overall": "INCOMPLETE"}
    scenarios = [("normal_realtime", lambda path: normal(path, realtime=True)),
                 ("callback_burst", normal),
                 ("storage_pause", lambda path: normal(path, realtime=True, pause=.1)),
                 ("sustained_overload", overload), ("disk_full", storage_failure),
                 ("radio_reconnect", reconnect),
                 ("silent_motion", lambda path: reconnect(path, silent=True)),
                 ("combined_wire_fragments", combined_fragments),
                 ("malformed_packets", malformed_packets), ("remembered_sensor", remembered_settings),
                 ("stop_races", stop_races), ("corrupt_file", corrupt_and_clocks),
                 ("clock_discontinuities", clock_changes), ("process_death", process_death)]
    cancelled = False
    try:
        for name, scenario in scenarios:
            entry = {"name": name, "provenance": "SIMULATED", "status": "INCOMPLETE", "reason": "Started"}
            report["results"].append(entry)
            atomic_json(root / "report.json", report)
            try:
                entry["evidence"] = await scenario(root / name)
                entry.update(status="PASS", reason="Required observations verified")
            except Exception as error:
                entry.update(status="FAIL", reason=f"{type(error).__name__}: {error}")
        physical = {"name": "real_sensor", "provenance": "PHYSICAL", "status": "NOT TESTED",
                    "reason": skip_reason or "No compatible sensor available"}
        report["results"].append(physical)
        if skip_reason is None:
            from .sensor import BleSource, discover
            try:
                devices = await discover()
                compatible = [device for device in devices if physical_source is None
                              or (physical_source.selection and physical_source.requested_family is None)
                              or device["family"] == physical_source.sensor_family]
                if physical_source is not None and physical_source.selection:
                    compatible = [device for device in compatible if physical_source.selection in
                                  {device["address"], device["name"], device["name"].split()[-1]}]
                if compatible:
                    physical_source = physical_source or BleSource(remember=False)
                    physical.update(status="INCOMPLETE", reason="Physical recording started")
                    physical["configuration"] = {"selection": physical_source.selection,
                                                 "ecg_rate": physical_source.ecg_rate,
                                                 "motion_rate": physical_source.motion_rate}
                    recorder = await Recorder(physical_source, root / "physical", logs=True).start()
                    began = None
                    deadline = time.monotonic() + 30 + physical_seconds
                    try:
                        while time.monotonic() < deadline and not recorder.task.done():
                            if (recorder.state == "recording" and began is None
                                    and all(recorder.accepted.get(key, 0) > 0 for key in physical_source.streams)):
                                began = time.monotonic()
                            if began is not None and time.monotonic() - began >= physical_seconds:
                                break
                            await asyncio.sleep(.05)
                    finally:
                        await recorder.stop()
                    result = check_session(recorder.store.path)
                    if recorder.error or began is None:
                        physical.update(status="FAIL", reason=recorder.error or "Connection/stream deadline exceeded")
                    elif time.monotonic() - began < physical_seconds:
                        physical.update(status="INCOMPLETE", reason="Trial stopped early")
                    elif (result["file_integrity"] != "PASS" or recorder.gaps
                          or result["discontinuities"]
                          or any(result["counts"].get(key, 0) < spec.rate * physical_seconds * .8
                                 for key, spec in physical_source.streams.items())):
                        physical.update(status="FAIL", reason="Integrity, enabled-stream coverage or continuity failed")
                    else:
                        physical.update(status="PASS", reason="Short host-path trial only; rates/overnight are not qualified")
                    physical["evidence"] = result
            except Exception as error:
                physical.update(status="FAIL", reason=f"Hardware access failed: {type(error).__name__}: {error}")
    except asyncio.CancelledError:
        cancelled = True
        if report["results"] and report["results"][-1]["status"] == "INCOMPLETE":
            report["results"][-1]["reason"] = "Diagnostics cancelled"
    finally:
        planned = {name: "SIMULATED" for name, _ in scenarios} | {"real_sensor": "PHYSICAL"}
        existing = {entry["name"] for entry in report["results"]}
        for name, provenance in planned.items():
            if name not in existing:
                report["results"].append({"name": name, "provenance": provenance, "status": "INCOMPLETE",
                                          "reason": "Diagnostics cancelled before stage"})
        statuses = {entry["status"] for entry in report["results"]}
        report["overall"] = "INCOMPLETE" if cancelled else "FAIL" if "FAIL" in statuses else "NOT TESTED" if "NOT TESTED" in statuses else "PASS"
        current, peak = tracemalloc.get_traced_memory()
        report["measurements"] = {"elapsed_seconds": time.monotonic() - started,
                                   "cpu_seconds": time.process_time() - cpu_started,
                                   "python_current_bytes": current, "python_peak_bytes": peak,
                                   "scope": "This diagnostic process only; includes reporting overhead"}
        if tracing_started:
            tracemalloc.stop()
        atomic_json(root / "report.json", report)
        files = sorted(path for path in root.rglob("*") if path.is_file() and not path.name.endswith(".partial"))
        manifest = {str(path.relative_to(root)): {"length": path.stat().st_size, "sha256": file_hash(path)} for path in files}
        atomic_json(root / "manifest.json", {"format": 1, "complete": True, "files": manifest})
        target = root.with_suffix(".zip")
        partial = target.with_suffix(".zip.partial")
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
            for path in files + [root / "manifest.json"]:
                archive.write(path, str(path.relative_to(root)))
        with partial.open("rb") as file:
            os.fsync(file.fileno())
        assert check_bundle(partial)["archive_integrity"] == "PASS"
        os.replace(partial, target)
        sync_directory(output)
    return target


if __name__ == "__main__":
    crash_child(Path(sys.argv[1]), sys.argv[2])
