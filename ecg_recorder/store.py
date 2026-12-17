"""One serialized append writer and atomic, read-back-verified local delivery."""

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
import zipfile
import zlib

from .model import Batch, Stream

MAGIC = b"ECGBAT1\n"
_PROCESS_PID = os.getpid()
_PROCESS_ID = str(uuid.uuid4())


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
        global _PROCESS_PID, _PROCESS_ID
        if os.getpid() != _PROCESS_PID:
            _PROCESS_PID, _PROCESS_ID = os.getpid(), str(uuid.uuid4())
        self.host = {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                     "process_id": _PROCESS_ID, "pid": _PROCESS_PID,
                     "monotonic_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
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
        self.log = None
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
        if self.metadata["logs"]:
            if self.log is None:
                self.log = (self.path / "debug.jsonl").open("a", buffering=65536)
            self.log.write(json.dumps(header) + "\n")
        if time.monotonic() - self.last_sync >= self.commit_seconds:
            self.commit()

    def commit(self) -> None:
        if self.file:
            self.file.flush()
            os.fsync(self.file.fileno())
            self.prefixes[Path(self.file.name).name] = self.file.tell()
        for trace in (self.log, self.events):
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
            if self.log:
                self.log.close()

    def finalize(self, accounting: dict) -> Path:
        from .checker import check_session
        try:
            target = self.path.parent / getattr(self, "final_name", self.path.name)
            if target != self.path:
                self.path.rename(target)
                self.path = target
                sync_directory(target.parent)
            atomic_json(self.path / "accounting.json", accounting)
            assessment = check_session(self.path)
            atomic_json(self.path / "assessment.json", assessment)
            return deliver(self.path)
        finally:
            self.owner_lock.close()


def deliver(path: Path) -> Path:
    """Idempotent local delivery. Source session remains available after failure."""
    target = path.with_suffix(".zip")
    receipt = path / "delivery.json"
    if target.exists() and receipt.exists():
        saved = json.loads(receipt.read_text())
        if target.stat().st_size == saved["length"] and file_hash(target) == saved["sha256"]:
            return target
        raise OSError("Existing delivery does not match its receipt")
    if target.exists():
        # A crash can happen after rename but before the delivery receipt. Verify
        # that exact completed snapshot instead of rebuilding a different ZIP.
        from .checker import check_bundle
        if check_bundle(target)["archive_integrity"] != "PASS":
            raise OSError("Unreceipted delivery failed archive verification")
        with zipfile.ZipFile(target) as archive:
            archived = json.loads(archive.read("manifest.json"))
        if archived != json.loads((path / "manifest.json").read_text()):
            raise OSError("Unreceipted delivery differs from retained manifest")
        for name, spec in archived["files"].items():
            if Path(name).name != name:
                raise ValueError("Invalid session manifest path")
            source = path / name
            if source.stat().st_size != spec["length"] or file_hash(source) != spec["sha256"]:
                raise OSError("Unreceipted delivery differs from retained files")
        sync_directory(path.parent)
        atomic_json(receipt, {"file": target.name, "length": target.stat().st_size,
                              "sha256": file_hash(target)})
        return target
    files = sorted(p for p in path.iterdir() if p.is_file()
                   and not p.name.endswith(".partial") and p.name not in {"manifest.json", "delivery.json", ".writer.lock"})
    manifest = {p.name: {"length": p.stat().st_size, "sha256": file_hash(p)} for p in files}
    atomic_json(path / "manifest.json", {"format": 1, "files": manifest, "complete": True})
    partial = target.with_suffix(".zip.partial")
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
        for file in files + [path / "manifest.json"]:
            archive.write(file, file.name)
    with partial.open("rb") as file:
        os.fsync(file.fileno())
    from .checker import check_bundle
    result = check_bundle(partial)
    if result["archive_integrity"] != "PASS":
        raise OSError(f"Bundle verification failed: {result}")
    length, digest = partial.stat().st_size, file_hash(partial)
    if target.exists():
        # A previous process may have died between rename and receipt publication.
        if target.stat().st_size != length or file_hash(target) != digest:
            raise FileExistsError(target)
        partial.unlink()
    else:
        os.replace(partial, target)
        sync_directory(path.parent)
    if target.stat().st_size != length or file_hash(target) != digest:
        raise OSError("Destination readback failed")
    atomic_json(receipt, {"file": target.name, "length": length, "sha256": digest})
    return target
