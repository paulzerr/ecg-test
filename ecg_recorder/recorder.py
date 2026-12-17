"""One acquisition owner, generation fencing and one bounded intake queue."""

import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import queue
import threading
import time

from .model import Batch
from .store import Store


class Recorder:
    def __init__(self, source, output: Path, *, logs: bool = False, queue_batches: int = 8192,
                 stall_seconds: float = 10, retry_seconds: float = 1,
                 stop_seconds: float = 30, store_factory=Store, clock=time.monotonic):
        if queue_batches < 1 or min(stall_seconds, stop_seconds) <= 0 or retry_seconds < 0:
            raise ValueError("Invalid recorder limits")
        self.source, self.output, self.logs = source, Path(output), logs
        self.queue = queue.Queue(maxsize=queue_batches)
        self.stall_seconds, self.retry_seconds = stall_seconds, retry_seconds
        self.stop_seconds, self.store_factory, self.clock = stop_seconds, store_factory, clock
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.desired, self.state = False, "stopped"
        self.generation, self.active_generation = 0, None
        self.error = None
        self.received, self.accepted, self.rejected = Counter(), Counter(), Counter()
        self.last_arrival: dict[str, float] = {}
        self._last_receipt_ns: dict[str, int] = {}
        self.queued_bytes, self.high_water_batches, self.high_water_bytes = 0, 0, 0
        self.stale_batches = 0
        self.gaps: list[dict] = []
        self.task = None
        self.store = None
        self.session = None
        self._events = None
        self._event_count = 0
        self._owner_started = False
        self._first_streams: set[str] = set()
        self._lifecycle_lock = asyncio.Lock()
        self._writer_finished, self._abandoned = False, False
        self._inflight = 0
        self._pending_batches = 0
        self._generation_started = 0.0
        self._segment_generation = None
        self._healthy_since = None
        self._last_anchors = {}
        self._timing_reported: set[str] = set()
        self.timing_warnings: Counter = Counter()

    async def start(self) -> "Recorder":
        async with self._lifecycle_lock:
            if self.task:
                return self
            self.store = await asyncio.to_thread(self.store_factory, self.output, self.source.label,
                                                 self.source.streams, logs=self.logs,
                                                 provenance=self.source.provenance)
            self.source.trace = self.store.trace
            self.desired, self.state = True, "connecting"
            self._events = queue.Queue(maxsize=256)
            self.writer = threading.Thread(target=self._write, name="ecg-writer", daemon=True)
            self.writer.start()
            self.task = asyncio.create_task(self._own(), name="ecg-acquisition")
        return self

    def event(self, kind: str, **fields: object) -> None:
        record = {"kind": kind, "monotonic_ns": time.monotonic_ns(), "utc_ns": time.time_ns(), **fields}
        try:
            self._events.put_nowait(record)
        except queue.Full:
            self.error = "Essential event buffer exhausted"
        self._event_count += 1
        self.diagnostic("event", event=record)

    def diagnostic(self, kind: str, **fields: object) -> None:
        if self.store.trace:
            self.store.trace.emit(kind, **fields)

    def submit(self, batch: Batch, generation: int) -> None:
        """Synchronous callback entry; safe from a host callback thread."""
        with self.lock:
            if not self.desired or generation != self.active_generation:
                self.stale_batches += 1
                return
            self.received[batch.stream] += batch.count
            if self.error:
                self.rejected[batch.stream] += batch.count
                return
            try:
                batch.validate(self.source.streams)
            except (ValueError, KeyError) as error:
                self.rejected[batch.stream] += batch.count
                self.error = f"Invalid data: {error}"
                return
            try:
                self.queue.put_nowait((batch, generation))
            except queue.Full:
                self.rejected[batch.stream] += batch.count
                self.error = "Intake queue exhausted: software loss"
                return
            self.accepted[batch.stream] += batch.count
            self._pending_batches += 1
            self.queued_bytes += len(batch.data) + len(batch.protocol)
            self.high_water_batches = max(self.high_water_batches, self._pending_batches)
            self.high_water_bytes = max(self.high_water_bytes, self.queued_bytes)
            self.last_arrival[batch.stream] = self.clock()
            self._last_receipt_ns[batch.stream] = batch.monotonic_ns
            previous = self._last_anchors.get(batch.stream)
            if previous is not None:
                old_anchor, old_count = previous
                units = 1_000_000 if "uptime_ms" in batch.timestamp_provenance else 1
                delta = (batch.device_timestamp - old_anchor) * units
                count = batch.count if "batch_last_anchor" in batch.timestamp_provenance else old_count
                expected = count * 1e9 / self.source.streams[batch.stream].rate
                if delta <= 0 or abs(delta - expected) > max(2e6, expected * .2):
                    self.timing_warnings[batch.stream] += 1
                    if batch.stream not in self._timing_reported:
                        self._timing_reported.add(batch.stream)
                        self.event("timing_warning", stream=batch.stream, generation=generation,
                                   device_timestamp=batch.device_timestamp, missing_samples=None)
            self._last_anchors[batch.stream] = (batch.device_timestamp, batch.count)
            if batch.stream in self._first_streams:
                self._first_streams.remove(batch.stream)
                self.event("first_data", stream=batch.stream, generation=generation,
                           receipt_monotonic_ns=batch.monotonic_ns, device_timestamp=batch.device_timestamp)

    def _write(self) -> None:
        try:
            with (self.store.path / "events.jsonl").open("a", buffering=65536) as events:
                self.store.events = events
                while not self.done.is_set() or not self.queue.empty() or not self._events.empty():
                    # A bounded control drain prevents repeated reconnects starving data.
                    for _ in range(32):
                        try:
                            event = self._events.get_nowait()
                        except queue.Empty:
                            break
                        events.write(json.dumps(event) + "\n")
                    try:
                        batch, generation = self.queue.get(timeout=0.02)
                    except queue.Empty:
                        batch = None
                    if batch is not None:
                        with self.lock:
                            self._inflight = 1
                        self.store.append(batch, generation)
                        with self.lock:
                            self.queued_bytes -= len(batch.data) + len(batch.protocol)
                            self._pending_batches -= 1
                            self._inflight = 0
                        self.queue.task_done()
                    if time.monotonic() - self.store.last_sync >= self.store.commit_seconds:
                        events.flush()
                        os.fsync(events.fileno())
                        self.store.commit()
                events.flush()
                os.fsync(events.fileno())
            self.store.close()
        except Exception as error:
            # Filesystem faults must disarm acquisition and preserve source files.
            self.error = f"Storage failure: {type(error).__name__}: {error}"
            if self.store.file:
                try:
                    self.store.file.close()
                except OSError:
                    pass
        finally:
            if self.store.trace:
                self.store.trace.close()
            with self.lock:
                self._writer_finished = True
                if self._abandoned:
                    self.store.owner_lock.close()

    async def _ready(self, generation: int) -> None:
        if not self.desired or generation != self.generation:
            raise asyncio.CancelledError()
        identity = self.source.identity
        if hasattr(self, "identity"):
            keys = ("serial", "family", "model", "firmware")
            if (any(identity.get(key) != self.identity.get(key) for key in keys)
                    or self.source.streams != self.pinned_streams):
                raise ValueError("Sensor identity, firmware or settings changed across reconnect")
        else:
            self.identity = dict(identity)
            self.pinned_streams = dict(self.source.streams)
            # A cancelled asyncio await cannot stop a filesystem worker. Join this
            # short metadata operation before the owner can finalize the session.
            configured = asyncio.create_task(asyncio.to_thread(self.store.configure, identity, self.pinned_streams))
            try:
                await asyncio.shield(configured)
            except asyncio.CancelledError:
                await configured
                raise
        if not self.desired:
            raise asyncio.CancelledError()
        with self.lock:
            if not self.desired or generation != self.generation:
                raise asyncio.CancelledError()
            self.last_arrival = {}
            self._last_anchors = {}
            self._timing_reported = set()
            self._generation_started = self.clock()
            self._first_streams = set(self.source.streams)
            self.active_generation = generation
            self._segment_generation = generation
            self._healthy_since = None
            self.state = "starting"
        self.event("segment_start", generation=generation,
                   segment_id=f"{self.store.session_id}:{generation}", host=self.store.host,
                   accepted=dict(self.accepted))
        self.event("connected", generation=generation, identity=identity)

    async def _attempt(self, generation: int) -> None:
        self._healthy_since = None
        acquisition = asyncio.create_task(self.source.run(
            lambda batch: self.submit(batch, generation), lambda: self._ready(generation)))
        reason = "Source stream ended"
        try:
            while not acquisition.done():
                await asyncio.sleep(0.02)
                if self.error:
                    raise RuntimeError(self.error)
                if self.state in {"starting", "recording"}:
                    now = self.clock()
                    silent = [key for key in self.source.streams
                              if now - self.last_arrival.get(key, self._generation_started) > self.stall_seconds]
                    if silent:
                        raise ConnectionError("Silent streams: " + ", ".join(silent))
                    durable = self.store.snapshot()["stream_boundaries"]
                    fresh = all(key in durable and durable[key]["generation"] == generation
                                and 0 <= time.monotonic_ns() - durable[key]["receipt_monotonic_ns"]
                                < self.stall_seconds * 1e9 for key in self.source.streams)
                    if self.desired and self.active_generation == generation:
                        self.state = "recording" if fresh else "starting"
                        self._healthy_since = (self._healthy_since or now) if fresh else None
            await acquisition
            raise ConnectionError("Source stream ended unexpectedly")
        except BaseException as error:
            reason = "Stop requested" if not self.desired else str(error) or type(error).__name__
            raise
        finally:
            with self.lock:
                self.active_generation = None
            if self._segment_generation == generation:
                self.event("segment_end", generation=generation,
                           segment_id=f"{self.store.session_id}:{generation}", reason=reason,
                           accepted=dict(self.accepted), last_arrivals=dict(self.last_arrival))
                self._segment_generation = None
            acquisition.cancel()
            try:
                await asyncio.wait_for(acquisition, timeout=5)
            except asyncio.CancelledError:
                pass

    async def _own(self) -> None:
        self._owner_started = True
        failures = 0
        try:
            while self.desired:
                self.generation += 1
                self.state = "reconnecting" if failures else "connecting"
                try:
                    await self._attempt(self.generation)
                except ConnectionError as error:
                    failures = (1 if self._healthy_since is not None
                                and self.clock() - self._healthy_since >= self.stall_seconds
                                else failures + 1)
                    if not self.desired:
                        break
                    self.state = "reconnecting"
                    self.event("gap_start", reason=str(error), generation=self.generation,
                               last_arrivals=self.last_arrival, missing_samples=None)
                    # Detailed boundaries are streamed; the summary is bounded in RAM.
                    if len(self.gaps) < 100:
                        self.gaps.append({"generation": self.generation, "reason": str(error)})
                    await asyncio.sleep(min(self.retry_seconds * 2**min(failures - 1, 5), 30))
        except asyncio.CancelledError:
            pass
        except Exception as error:
            self.error = f"{type(error).__name__}: {error}"
        finally:
            with self.lock:
                self.desired, self.active_generation = False, None
            self.state = "stopping"
            try:
                await asyncio.to_thread(self.store.intent, False, self.state, self.error)
            except OSError as error:
                self.error = f"Could not persist Stop: {error}"
            self.event("stopped_intent", error=self.error)
            self.done.set()
            await asyncio.to_thread(self.writer.join, self.stop_seconds)
            if self.writer.is_alive():
                self.error = "Writer stop deadline exceeded; storage not declared flushed"
                self.state = "failed"
                with self.lock:
                    self._abandoned = True
                    if self._writer_finished:
                        self.store.owner_lock.close()
                return
            self.state = "failed" if self.error else "stopped"
            try:
                await asyncio.to_thread(self.store.intent, False, self.state, self.error)
                self.session = await asyncio.to_thread(self.store.finalize, self.accounting())
            except Exception as error:
                self.error = f"Finalization failure: {type(error).__name__}: {error}"
                self.state = "failed"
                try:
                    await asyncio.to_thread(self.store.intent, False, self.state, self.error)
                except OSError:
                    pass

    async def stop(self) -> Path | None:
        async with self._lifecycle_lock:
            with self.lock:
                self.desired, self.active_generation = False, None
            if self.task and self.state not in {"stopping", "stopped", "failed"}:
                self.state = "stopping"
                if self._owner_started:
                    self.task.cancel()
        if self.task:
            await asyncio.shield(self.task)
        return self.session

    async def wait(self) -> Path | None:
        if self.task:
            await asyncio.shield(self.task)
        return self.session

    def accounting(self) -> dict:
        with self.lock:
            durable = self.store.snapshot()
            return {"received": dict(self.received), "accepted": dict(self.accepted),
                    "rejected": dict(self.rejected), "queued_bytes": self.queued_bytes,
                    "queued_batches": self._pending_batches,
                    "inflight_batches": self._inflight, "written": durable["written"],
                    "committed": durable["counts"], "error": self.error,
                    "state": self.state, "provenance": self.source.provenance,
                    "high_water_batches": self.high_water_batches,
                    "high_water_bytes": self.high_water_bytes,
                    "stale_batches_fenced": self.stale_batches,
                    "last_arrivals": dict(self.last_arrival),
                    "last_commit_ns": durable["last_commit_ns"],
                    "durable_boundaries": durable["stream_boundaries"],
                    "timing_warnings": dict(self.timing_warnings),
                    "uncommitted_samples": {key: count - durable["counts"].get(key, 0)
                                            for key, count in self.accepted.items()},
                    "durable_age_seconds": {key: max(0, (time.monotonic_ns() - v["receipt_monotonic_ns"]) / 1e9)
                                            for key, v in durable["stream_boundaries"].items()},
                    "durable_lag_seconds": {key: max(0, (receipt - durable["stream_boundaries"][key]["receipt_monotonic_ns"]) / 1e9)
                                            if key in durable["stream_boundaries"] else None
                                            for key, receipt in self._last_receipt_ns.items()},
                    "max_commit_latency_ns": self.store.max_commit_latency_ns,
                    "gaps": list(self.gaps), "essential_events": self._event_count,
                    "diagnostics": self.store.trace.status() if self.store.trace else {"requested": False}}
