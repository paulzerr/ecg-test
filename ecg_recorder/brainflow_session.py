"""Movesense lifecycle and checks; BrainFlow owns measurement files and buffers."""

import asyncio
from collections import Counter
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import struct
import threading
import time
import uuid

from .brainflow_format import (BOARD_ID, COLUMNS, POLAR_BOARD_ID, POLAR_COLUMNS, PRESETS, check_brainflow_session,
                               encode_batch, fingerprint, visible_boundary)
from .model import Batch, Stream
from .sensor import BleSource
from .store import atomic_json, process_context, session_lock, sync_directory
from .trace import DiagnosticLog


class BrainFlowSession:
    def __init__(self, sensor: str | None = None, output: Path = Path("recordings"), *,
                 ecg_rate: int = 512, acc_rate: int | None = 104, logs: bool = False,
                 queue_batches: int = 8192, stall_seconds: float = 10,
                 retry_seconds: float = 1, stop_seconds: float = 30,
                 settings_path: Path | None = Path(".ecg-settings.json"), source=None, sensor_family: str = "movesense"):
        if (type(ecg_rate) is not int or not 1 <= ecg_rate <= 65535
                or (acc_rate is not None and (type(acc_rate) is not int or not 1 <= acc_rate <= 65535))
                or type(queue_batches) is not int or not 1 <= queue_batches <= 1000000
                or any(not math.isfinite(v) for v in (stall_seconds, stop_seconds, retry_seconds))
                or min(stall_seconds, stop_seconds) <= 0 or retry_seconds < 0):
            raise ValueError("Invalid recording settings")
        if sensor_family not in ("movesense", "polar"):
            raise ValueError("Unknown sensor family")
        self.sensor_family = sensor_family
        polar = sensor_family == "polar"
        self.board_id = POLAR_BOARD_ID if polar else BOARD_ID
        self.columns = POLAR_COLUMNS if polar else COLUMNS
        self.output, self.logs = Path(output), logs
        self.ecg_rate, self.acc_rate = ecg_rate, acc_rate
        self.streams = {"ecg": Stream(ecg_rate, "int24le" if polar else "int32le", "uV" if polar else "ADC counts")}
        if acc_rate is not None:
            self.streams["acc"] = Stream(acc_rate, "int16le" if polar else "float32le", "millig" if polar else "m/s^2", 3)
        self.source = source or BleSource(sensor, sensor_family=sensor_family, ecg_rate=ecg_rate,
            motion_rate=acc_rate, motion_channels=("acc",), settings_path=settings_path, scan_seconds=20)
        self.queue = queue.Queue(maxsize=queue_batches)
        self.stall_seconds, self.retry_seconds, self.stop_seconds = stall_seconds, retry_seconds, stop_seconds
        self.lock = threading.Lock()
        self._lifecycle = asyncio.Lock()
        self.done = threading.Event()
        self.received, self.accepted, self.rejected = Counter(), Counter(), Counter()
        self.batches, self.forwarded = Counter(), Counter()
        self.hashes = {key: hashlib.sha256() for key in self.streams}
        self.last_arrival, self.visible = {}, {}
        self.high_water = self.stale_batches = 0
        self.generation, self.active_generation = 0, None
        self.desired, self.state, self.error = False, "stopped", None
        self.task = self.writer = self.board = self.path = self.trace = None
        self.native = None
        self.verification = "NOT_RUN"
        self.segments = []
        self.attempts = []
        self._ready_at = None
        self._ever_recorded = False
        self._owner_started = asyncio.Event()
        self._owner_lock = None

    def _open(self) -> None:
        import brainflow
        from brainflow.board_shim import BoardShim, BrainFlowInputParams
        from importlib.metadata import version

        build_path = Path(brainflow.__file__).parent / "lib/movesense-build.json"
        if version("brainflow") != "5.24.0" or not build_path.exists():
            raise RuntimeError("Build the Movesense driver first: python brainflow_driver/build.py")
        if BoardShim.get_num_rows(self.board_id) != len(self.columns):
            raise RuntimeError("Incompatible Movesense BrainFlow driver")
        self.output.mkdir(parents=True, exist_ok=True)
        name = f"{datetime.now().astimezone():%Y%m%dT%H%M%S%z}_{self.sensor_family}_{uuid.uuid4().hex[:8]}.brainflow"
        self.path = (self.output / name).resolve()
        self.path.mkdir()
        self._owner_lock = session_lock(self.path)
        self.metadata = {"format": f"{self.sensor_family}-brainflow-1", "sensor_family": self.sensor_family, "session_id": str(uuid.uuid4()),
                         "host": process_context(), "provenance": self.source.provenance,
                         "requested_sensor": self.source.label, "columns": self.columns,
                         "streams": {key: asdict(value) for key, value in self.streams.items()},
                         "driver_build": json.loads(build_path.read_text()), "brainflow": version("brainflow"),
                         "timestamp_channel": "host receipt UTC; original device anchor retained separately",
                         "device_timestamp_anchor": "last sample" if self.sensor_family == "polar" else "first sample",
                         "device_timestamp_trust": "PMD original; epoch mapping unverified" if self.sensor_family == "polar" else "original uptime milliseconds",
                         "batch_index": "assigned by this host; not a device packet counter",
                         "ecg_units": self.streams["ecg"].units,
                         "raw_words": "original int32/float32 bits; authoritative for exact reconstruction",
                         "periodic_fsync": False}
        atomic_json(self.path / "metadata.json", self.metadata)
        if self.logs:
            self.trace = DiagnosticLog(self.path / "debug.jsonl")
        self.source.trace = self.trace
        if isinstance(self.source, BleSource):
            self.source.evidence_folder = self.path / "device-before"
        params = BrainFlowInputParams()
        self._board_params(params)
        self.board = BoardShim(self.board_id, params)
        self.board.prepare_session()
        if json.loads(self.board.config_board("status"))["contract"] != 1:
            raise RuntimeError("Incompatible native batch contract")
        self.board.config_board(json.dumps({"ecg_rate": self.ecg_rate, "acc_rate": self._board_acc_rate()}))
        for key in self.streams:
            self.board.add_streamer(f"file://{self.path / (key + '.tsv')}:w", PRESETS[key])
        self.board.start_stream(max(1024, self.ecg_rate * 30, (self.acc_rate or 0) * 30))

    def _board_params(self, params) -> None:
        params.other_info = self.metadata["session_id"]

    def _board_acc_rate(self) -> int:
        return self.acc_rate or 104

    def _fail(self, message: str) -> None:
        self.error = f"{self.error}; {message}" if self.error else message

    def _close_opening(self) -> None:
        if self.board is not None and self.board.is_prepared():
            self.board.release_session()
        self.board = None
        if self.trace:
            self.trace.close()
        if self._owner_lock:
            self._owner_lock.close()

    async def start(self) -> "BrainFlowSession":
        async with self._lifecycle:
            if self.task:
                return self
            self.state, self.error = "connecting", None
            opening = asyncio.create_task(asyncio.to_thread(self._open))
            try:
                await asyncio.shield(opening)
            except BaseException as error:
                self.state, self.error = "failed", f"Opening failed: {type(error).__name__}: {error}"
                await asyncio.gather(opening, return_exceptions=True)
                try:
                    await asyncio.to_thread(self._close_opening)
                except Exception as cleanup_error:
                    self._fail(f"Opening cleanup failed: {cleanup_error}")
                if self.path:
                    try:
                        await asyncio.to_thread(atomic_json, self.path / "completion.json", self.accounting())
                    except OSError as save_error:
                        self._fail(f"Could not save opening failure: {save_error}")
                raise
            self.desired, self.state = True, "connecting"
            self.writer = threading.Thread(target=self._write, name="movesense-brainflow", daemon=True)
            self.writer.start()
            self.task = asyncio.create_task(self._own(), name="movesense-session")
        return self

    def submit(self, batch: Batch, generation: int) -> None:
        with self.lock:
            if not self.desired or generation != self.active_generation:
                self.stale_batches += 1
                return
            self.received[batch.stream] += batch.count
            try:
                if self.error:
                    raise ValueError(self.error)
                batch.validate(self.streams)
                if len(batch.protocol) != (10 if self.sensor_family == "polar" else 5):
                    raise ValueError("Missing original protocol header")
                index, number = self.accepted[batch.stream], self.batches[batch.stream]
                material = fingerprint(batch, index, number, generation)
                self.queue.put_nowait((batch, index, number, generation))
            except (ValueError, KeyError, queue.Full, IndexError, OverflowError, struct.error) as error:
                self.rejected[batch.stream] += batch.count
                self.error = "Intake queue exhausted: software loss" if isinstance(error, queue.Full) else f"Invalid batch: {error}"
                return
            self.hashes[batch.stream].update(material)
            self.accepted[batch.stream] += batch.count
            self.batches[batch.stream] += 1
            self.last_arrival[batch.stream] = time.monotonic()
            self.high_water = max(self.high_water, self.queue.qsize())
        if self.trace:
            self.trace.emit("batch", stream=batch.stream, count=batch.count, generation=generation,
                            device_ms=batch.device_timestamp, monotonic_ns=batch.monotonic_ns)

    def _write(self) -> None:
        import numpy as np
        try:
            while not self.done.is_set() or not self.queue.empty():
                try:
                    batch, index, number, generation = self.queue.get(timeout=.02)
                except queue.Empty:
                    continue
                packet = encode_batch(batch, index, number, generation)
                self.board.config_board_with_bytes(np.frombuffer(packet, dtype=np.uint8))
                with self.lock:
                    self.forwarded[batch.stream] += batch.count
        except Exception as error:
            self.error = f"BrainFlow admission failure: {type(error).__name__}: {error}"
        finally:
            try:
                self.board.stop_stream()
                self.native = json.loads(self.board.config_board("status"))
            except Exception as error:
                self._fail(f"BrainFlow Stop failure: {error}")
            finally:
                try:
                    self.board.release_session()  # Closes stock file streamers.
                    self.board = None
                except Exception as error:
                    self._fail(f"BrainFlow close failure: {error}")
                if self.board is None and self._owner_lock:
                    self._owner_lock.close()

    def _persist_segments(self) -> None:
        atomic_json(self.path / "segments.json", self.segments)
        atomic_json(self.path / "attempts.json", self.attempts)

    async def _ready(self, generation: int) -> None:
        if not self.desired:
            return
        if self.source.streams != self.streams:
            raise ValueError("Connected stream settings differ from requested settings")
        identity = dict(self.source.identity)
        identity_fields = ("family", "serial", "model", "firmware", "app", "app_version")
        if self.segments and any(identity.get(key) != self.segments[0]["identity"].get(key)
                                 for key in identity_fields):
            raise ValueError("Sensor identity/firmware changed during session")
        self.segments.append({"generation": generation, "identity": identity,
                              "started_monotonic_ns": time.monotonic_ns(), "started_utc_ns": time.time_ns(),
                              "sample_start": dict(self.accepted), "sensor_boot_id": None})
        await asyncio.to_thread(self._persist_segments)
        if self.desired:
            self.active_generation, self._ready_at = generation, time.monotonic()
            self.last_arrival = {}
            self.state = "starting"

    def _boundaries(self) -> dict:
        return {key: visible_boundary(self.path / f"{key}.tsv") for key in self.streams}

    async def _attempt(self, generation: int) -> None:
        acquisition = asyncio.create_task(self.source.run(
            lambda batch: self.submit(batch, generation), lambda: self._ready(generation)))
        self._ready_at = None
        reason = "Source ended"
        try:
            while not acquisition.done():
                await asyncio.sleep(.2)
                if self.error:
                    raise RuntimeError(self.error)
                if self._ready_at is None:
                    continue
                now = time.monotonic()
                silent = [key for key in self.streams
                          if now - self.last_arrival.get(key, self._ready_at) > self.stall_seconds]
                if silent:
                    raise ConnectionError("Silent streams: " + ", ".join(silent))
                self.visible = await asyncio.to_thread(self._boundaries)
                fresh = all(boundary is not None and boundary["generation"] == generation
                            and 0 <= time.monotonic_ns() - boundary["monotonic_ns"] < self.stall_seconds * 1e9
                            for boundary in self.visible.values())
                if not fresh and now - self._ready_at > self.stall_seconds:
                    raise RuntimeError("BrainFlow file output stopped progressing; recording incomplete")
                if self.desired:
                    self.state = "recording" if fresh else "starting"
                    self._ever_recorded |= fresh
            await acquisition
            raise ConnectionError("Source stream ended unexpectedly")
        except BaseException as error:
            reason = "Stop requested" if not self.desired else str(error) or type(error).__name__
            raise
        finally:
            with self.lock:
                self.active_generation = None
            acquisition.cancel()
            try:
                await asyncio.wait_for(acquisition, 5)
            except asyncio.CancelledError:
                pass
            finally:
                self.attempts[-1].update(ended_monotonic_ns=time.monotonic_ns(), reason=reason)
                if self.segments and self.segments[-1]["generation"] == generation:
                    self.segments[-1].update(ended_monotonic_ns=time.monotonic_ns(),
                        reason=reason, sample_end=dict(self.accepted))
                await asyncio.to_thread(self._persist_segments)

    async def _own(self) -> None:
        self._owner_started.set()
        failures = 0
        try:
            while self.desired:
                self.generation += 1
                self.state = "reconnecting" if failures else "connecting"
                self.attempts.append({"generation": self.generation, "started_monotonic_ns": time.monotonic_ns(),
                                      "started_utc_ns": time.time_ns()})
                try:
                    await self._attempt(self.generation)
                except ConnectionError:
                    failures += 1
                    self.state = "reconnecting"
                    await asyncio.sleep(min(self.retry_seconds * 2**min(failures - 1, 5), 30))
        except asyncio.CancelledError:
            pass
        except Exception as error:
            self.error = f"{type(error).__name__}: {error}"
        finally:
            self.desired, self.active_generation, self.state = False, None, "stopping"
            self.done.set()
            await asyncio.to_thread(self.writer.join, self.stop_seconds)
            self.state = "failed" if self.error else "stopped"
            if self.writer.is_alive():
                self.error, self.state = "BrainFlow writer Stop deadline exceeded; file not declared closed", "failed"
            if not self._ever_recorded and not self.error:
                self.error, self.state = "Stopped before fresh file output from every enabled stream", "failed"
            if self.trace:
                self.trace.close()
            try:
                await asyncio.to_thread(atomic_json, self.path / "completion.json", self.accounting())
            except OSError as error:
                self.error, self.state = f"Could not save final accounting: {error}", "failed"

    async def wait_ready(self, timeout: float | None = None) -> None:
        async with asyncio.timeout(timeout):
            while self.state != "recording":
                if self.task is None or self.task.done():
                    raise RuntimeError(self.error or "Session is not running")
                await asyncio.sleep(.05)

    async def stop(self) -> Path | None:
        async with self._lifecycle:
            was_desired = self.desired
            with self.lock:
                self.desired, self.active_generation = False, None
            if self.task and was_desired:
                await self._owner_started.wait()
                self.task.cancel()
        if self.task:
            await asyncio.shield(self.task)
        return self.path

    async def wait(self) -> Path | None:
        if self.task:
            await asyncio.shield(self.task)
        return self.path

    def accounting(self) -> dict:
        with self.lock:
            return {"state": self.state, "error": self.error, "received": dict(self.received),
                    "rejected": dict(self.rejected), "forwarded": dict(self.forwarded),
                    "accepted": {key: {"samples": self.accepted[key], "batches": self.batches[key],
                                       "sha256": self.hashes[key].hexdigest()} for key in self.streams},
                    "native": self.native, "generation": self.generation, "queued_batches": self.queue.qsize(),
                    "verification": self.verification,
                    "high_water_batches": self.high_water, "stale_batches_fenced": self.stale_batches,
                    "ever_recorded": self._ever_recorded,
                    "writer_closed": self.board is None and not (self.writer and self.writer.is_alive()),
                    "diagnostics": self.trace.status() if self.trace else {"requested": False}}

    async def check(self) -> dict:
        async with self._lifecycle:
            return await self._check_closed()

    async def _check_closed(self) -> dict:
        if not self.task or not self.task.done() or self.board is not None or (self.writer and self.writer.is_alive()):
            raise RuntimeError("Stop and close the recording before its full file check")
        def verify() -> dict:
            for key in self.streams:
                with (self.path / f"{key}.tsv").open("rb") as file:
                    os.fsync(file.fileno())
            sync_directory(self.path)
            return check_brainflow_session(self.path)
        try:
            result = await asyncio.to_thread(verify)
        except (OSError, ValueError, KeyError) as error:
            self.verification, self.state = "FAIL", "failed"
            self.error = f"Final verification failed: {error}"
            await asyncio.to_thread(atomic_json, self.path / "completion.json", self.accounting())
            raise
        if result["driver_to_file"] != "PASS" or result["completion"] != "stopped":
            self.state, self.error = "failed", self.error or "Recording did not pass final file verification"
            result.update(completion=self.state, error=self.error)
        self.verification = "PASS" if self.state == "stopped" else "FAIL"
        await asyncio.to_thread(atomic_json, self.path / "completion.json", self.accounting())
        result["final_file_sync"] = "PASS"
        await asyncio.to_thread(atomic_json, self.path / "assessment.json", result)
        return result


class MovesenseSession(BrainFlowSession):
    """Movesense ECG512 + ACC104 by default."""


class PolarSession(BrainFlowSession):
    """Polar H10 PMD ECG130 + ACC25 by default; values remain uV and milli-g."""
    def __init__(self, sensor: str | None = None, output: Path = Path("recordings"), *,
                 ecg_rate: int = 130, acc_rate: int | None = 25, **settings):
        super().__init__(sensor, output, ecg_rate=ecg_rate, acc_rate=acc_rate,
                         sensor_family="polar", **settings)
