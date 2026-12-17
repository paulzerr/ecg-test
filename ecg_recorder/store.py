"""One serialized native writer with atomic durable progress."""

from collections import Counter
from dataclasses import asdict
from datetime import datetime
import hashlib
import fcntl
from importlib.metadata import version
import json
import os
from pathlib import Path
import re
import struct
import threading
import time
import uuid
import zlib

from .model import Batch, Stream
from .trace import DiagnosticLog

MAGIC = b"ECGBAT1\n"
_PROCESS_PID = os.getpid()
_PROCESS_ID = str(uuid.uuid4())


def process_context() -> dict:
    global _PROCESS_PID, _PROCESS_ID
    if os.getpid() != _PROCESS_PID:
        _PROCESS_PID, _PROCESS_ID = os.getpid(), str(uuid.uuid4())
    return {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "process_id": _PROCESS_ID, "pid": _PROCESS_PID,
            "monotonic_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(path.suffix + ".partial")
    with temporary.open("w") as file:
        json.dump(value, file, indent=2, allow_nan=False)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)
    sync_directory(path.parent)


def file_hash(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def session_lock(path: Path):
    file = (path / ".writer.lock").open("a+b")
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        file.close()
        raise RuntimeError("Session has an active writer/finalizer") from None
    return file


class Store:
    def __init__(self, output: Path, sensor: str, streams: dict[str, Stream], *,
                 logs: bool = False, rotate_bytes: int = 16 * 1024 * 1024,
                 commit_seconds: float = 1.0, provenance: str = "PHYSICAL"):
        if rotate_bytes < 1024 or commit_seconds <= 0:
            raise ValueError("Invalid storage policy")
        if not streams or not set(streams) <= {"ecg", "acc", "gyro", "magn"}:
            raise ValueError("Unknown recording streams")
        output.mkdir(parents=True, exist_ok=True)
        self.session_id = str(uuid.uuid4())
        self.host = process_context()
        self._snapshot_lock = threading.Lock()
        self._written: dict = {}
        self._durable: dict = {"counts": {}, "stream_boundaries": {}, "last_commit_ns": 0}
        label = re.sub(r"[^A-Za-z0-9_-]", "_", sensor)[:48] or "sensor"
        rates = "_".join(f"{key}{value.rate}" for key, value in streams.items())
        name = f"{datetime.now().astimezone():%Y%m%dT%H%M%S%z}_{label}_{rates}_{self.session_id[:8]}"
        self.path = output / (name + ".session")
        self.path.mkdir()
        self.owner_lock = session_lock(self.path)
        sync_directory(output)
        self.metadata = {"format": 1, "session_id": self.session_id,
                         "started": datetime.now().astimezone().isoformat(),
                         "requested_sensor": sensor, "streams": {k: asdict(v) for k, v in streams.items()},
                         "logs": logs, "provenance": provenance, "host": self.host,
                         "runtime": {"bleak": version("bleak"), "dbus-fast": version("dbus-fast")},
                         "commit_seconds": commit_seconds, "rotate_bytes": rotate_bytes}
        atomic_json(self.path / "metadata.json", self.metadata)
        self.rotate_bytes = rotate_bytes
        self.commit_seconds = commit_seconds
        self.file = None
        self.chunk = 0
        self.sequence = 0
        self.counts: Counter = Counter()
        self.batches: Counter = Counter()
        self.prefixes: dict[str, int] = {}
        self.committed: dict[str, int] = {}
        self.last_commit_ns = 0
        self.max_commit_latency_ns = 0
        self.last_receipt_ns = 0
        self.oldest_uncommitted_ns = 0
        self.last_sync = time.monotonic()
        self.boundaries = {}
        self.trace = DiagnosticLog(self.path / "debug.jsonl") if logs else None
        self.events = None
        self.intent(True, "connecting")

    def intent(self, desired: bool, observed: str, reason: str | None = None) -> None:
        atomic_json(self.path / "intent.json", {"desired": desired, "observed": observed,
                    "reason": reason, "utc_ns": time.time_ns()})

    def configure(self, identity: dict, streams: dict[str, Stream]) -> None:
        if self.sequence:
            raise RuntimeError("Settings cannot change during capture")
        self.metadata.update(sensor=identity, streams={k: asdict(v) for k, v in streams.items()})
        label = re.sub(r"[^A-Za-z0-9_-]", "_", identity["serial"])[:48]
        rates = "_".join(f"{key}{value.rate}" for key, value in streams.items())
        name = f"{datetime.fromisoformat(self.metadata['started']):%Y%m%dT%H%M%S%z}_{label}_{rates}_{self.session_id[:8]}.session"
        self.final_name = name
        atomic_json(self.path / "metadata.json", self.metadata)

    def append(self, batch: Batch, generation: int) -> None:
        header = {"sequence": self.sequence, "sample_index": self.counts[batch.stream],
                  "session_id": self.session_id, "generation": generation,
                  "segment_id": f"{self.session_id}:{generation}",
                  "stream": batch.stream, "count": batch.count,
                  "device_timestamp": batch.device_timestamp,
                  "timestamp_provenance": batch.timestamp_provenance,
                  "monotonic_ns": batch.monotonic_ns, "utc_ns": batch.utc_ns,
                  "data_length": len(batch.data), "protocol_length": len(batch.protocol)}
        encoded = json.dumps(header, separators=(",", ":")).encode()
        length = 12 + len(encoded) + len(batch.data) + len(batch.protocol)
        body = struct.pack("<II", length, len(encoded)) + encoded + batch.data + batch.protocol
        record = body + struct.pack("<I", zlib.crc32(body))
        if self.file is None or self.file.tell() + length > self.rotate_bytes:
            self.commit()
            if self.file:
                self.file.close()
            self.chunk += 1
            self.file = (self.path / f"native-{self.chunk:06d}.bin").open("xb", buffering=65536)
            self.file.write(MAGIC)
            sync_directory(self.path)
        self.file.write(record)
        self.sequence += 1
        self.counts[batch.stream] += batch.count
        self.batches[batch.stream] += 1
        self.last_receipt_ns = batch.monotonic_ns
        if not self.oldest_uncommitted_ns:
            self.oldest_uncommitted_ns = batch.monotonic_ns
        self.boundaries[batch.stream] = {"device_timestamp": batch.device_timestamp,
                                         "receipt_monotonic_ns": batch.monotonic_ns,
                                         "generation": generation, "sequence": self.sequence - 1,
                                         "sample_count": self.counts[batch.stream],
                                         "segment_id": header["segment_id"]}
        with self._snapshot_lock:
            self._written = dict(self.counts)
        if self.trace:
            self.trace.emit("native_batch", **header)
        if time.monotonic() - self.last_sync >= self.commit_seconds:
            self.commit()

    def commit(self) -> None:
        if self.file:
            self.file.flush()
            os.fsync(self.file.fileno())
            self.prefixes[Path(self.file.name).name] = self.file.tell()
        for trace in (self.events,):
            if trace and not trace.closed:
                trace.flush()
                os.fsync(trace.fileno())
        now = time.monotonic_ns()
        latency = now - self.oldest_uncommitted_ns if self.oldest_uncommitted_ns else 0
        self.max_commit_latency_ns = max(self.max_commit_latency_ns, latency)
        progress = {"counts": dict(self.counts),
                    "batches": dict(self.batches), "records": self.sequence,
                    "prefixes": dict(self.prefixes), "last_commit_ns": now,
                    "last_receipt_ns": self.last_receipt_ns,
                    "stream_boundaries": dict(self.boundaries),
                    "max_commit_latency_ns": self.max_commit_latency_ns}
        atomic_json(self.path / "progress.json", progress)
        with self._snapshot_lock:
            self.committed = dict(self.counts)
            self._durable = progress
        self.last_commit_ns = time.monotonic_ns()
        if self.oldest_uncommitted_ns:
            self.max_commit_latency_ns = max(self.max_commit_latency_ns, self.last_commit_ns - self.oldest_uncommitted_ns)
        self.oldest_uncommitted_ns = 0
        self.last_sync = time.monotonic()

    def snapshot(self) -> dict:
        """Publish only after progress replacement succeeds; never hold across I/O."""
        with self._snapshot_lock:
            return {"written": dict(self._written), **self._durable,
                    "counts": dict(self._durable["counts"]),
                    "stream_boundaries": {k: dict(v) for k, v in self._durable["stream_boundaries"].items()}}

    def close(self) -> None:
        try:
            self.commit()
        finally:
            if self.file:
                self.file.close()
                self.file = None
            if self.trace:
                self.trace.close()

    def finalize(self, accounting: dict) -> Path:
        """Publish completion without rereading, hashing or packaging native data."""
        try:
            target = self.path.parent / getattr(self, "final_name", self.path.name)
            if target != self.path:
                self.path.rename(target)
                self.path = target
                sync_directory(target.parent)
            atomic_json(self.path / "accounting.json", accounting)
            atomic_json(self.path / "completion.json", {
                "session_id": self.session_id, "state": accounting["state"],
                "error": accounting["error"], "counts": dict(self.committed),
                "records": self.sequence, "utc_ns": time.time_ns()})
            return self.path
        finally:
            self.owner_lock.close()
