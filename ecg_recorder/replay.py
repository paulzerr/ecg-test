"""Deterministic callback workload and native-file replay through the real engine."""

import asyncio
from collections import Counter
import hashlib
from pathlib import Path
import struct
import time

from .checker import records
from .model import Batch, Stream


class SyntheticSource:
    label = "synthetic"
    provenance = "SIMULATED"

    def __init__(self, seconds: float = 1, *, realtime: bool = False, motion_rate: int = 1666):
        if seconds <= 0 or motion_rate < 1:
            raise ValueError("Positive duration and rate required")
        self.seconds, self.realtime = seconds, realtime
        self.streams = {"ecg": Stream(512, "int32le", "ADC counts")}
        self.streams.update({key: Stream(motion_rate, "float32le", unit, 3)
                             for key, unit in [("acc", "m/s^2"), ("gyro", "degrees/s"), ("magn", "uT")]})
        self.identity = {"family": "synthetic", "serial": "known-input", "model": "fixture", "firmware": "1"}
        self.finished = asyncio.Event()
        self.counts, self.batches, self.hashes = Counter(), Counter(), {}
        self.connections = 0

    async def run(self, emit, ready) -> None:
        self.connections += 1
        await ready()
        origin = time.monotonic()
        positions = dict.fromkeys(self.streams, 0)
        limits = {key: round(spec.rate * self.seconds) for key, spec in self.streams.items()}
        packets = 0
        while any(positions[key] < limits[key] for key in positions):
            key = min((key for key in positions if positions[key] < limits[key]),
                      key=lambda key: positions[key] / self.streams[key].rate)
            spec, start = self.streams[key], positions[key]
            count = min(16 if key == "ecg" else 8, limits[key] - start)
            if self.realtime:
                await asyncio.sleep(max(0, origin + start / spec.rate - time.monotonic()))
            if key == "ecg":
                data = struct.pack(f"<{count}i", *(i % 8192 - 4096 for i in range(start, start + count)))
            else:
                # Integer words preserve float32 payloads without round trips.
                data = struct.pack(f"<{count * 3}I", *((0x3f000000 + i) for i in range(start * 3, (start + count) * 3)))
            batch = Batch.received(key, data, count, round(start * 1000 / spec.rate),
                                   "movesense_uptime_ms_batch_first_anchor")
            self.counts[key] += count
            self.batches[key] += 1
            self.hashes.setdefault(key, hashlib.sha256()).update(data)
            emit(batch)
            positions[key] += count
            packets += 1
            if packets % 32 == 0:
                await asyncio.sleep(0)
        self.finished.set()
        await asyncio.Event().wait()

    def expected(self) -> dict:
        return {"counts": dict(self.counts), "batches": dict(self.batches),
                "sha256": {key: digest.hexdigest() for key, digest in self.hashes.items()}}


class ReplaySource:
    provenance = "SIMULATED"

    def __init__(self, path: Path):
        import json
        self.path, self.label = path, "replay"
        metadata = json.loads((path / "metadata.json").read_text())
        self.streams = {key: Stream(**value) for key, value in metadata["streams"].items()}
        self.identity = {"family": "replay", "serial": metadata["session_id"], "model": "file", "firmware": "1"}
        self.finished = asyncio.Event()

    async def run(self, emit, ready) -> None:
        await ready()
        for path in sorted(self.path.glob("native-*.bin")):
            with path.open("rb") as file:
                for _, batch, _ in records(file):
                    emit(Batch.received(batch.stream, batch.data, batch.count, batch.device_timestamp,
                                        batch.timestamp_provenance, batch.protocol))
                    await asyncio.sleep(0)
        self.finished.set()
        await asyncio.Event().wait()
