"""Python session/file supervision around C++ Movesense GSP acquisition."""
import asyncio
from collections import Counter
import json
import math
from pathlib import Path
from types import SimpleNamespace
import time

from .brainflow_session import BrainFlowSession
from .brainflow_format import PRESETS
from .store import atomic_json

NATIVE_BOARD_ID = 1003


class NativeMovesenseSession(BrainFlowSession):
    """The native driver owns BLE, GSP, queueing and reconnects; no Bleak frontend."""
    def __init__(self, sensor: str | None = None, output: Path = Path("recordings"), *,
                 ecg_rate: int = 512, acc_rate: int | None = 104, adapter_index: int = 0,
                 logs: bool = False, queue_batches: int = 8192, scan_seconds: float = 20, **settings):
        if type(adapter_index) is not int or adapter_index < 0:
            raise ValueError("Invalid Bluetooth adapter index")
        if not math.isfinite(scan_seconds) or scan_seconds <= 0:
            raise ValueError("Scan duration must be a positive finite number")
        source = SimpleNamespace(provenance="PHYSICAL", label=sensor or "movesense", trace=None)
        super().__init__(sensor, output, ecg_rate=ecg_rate, acc_rate=acc_rate,
                         source=source, queue_batches=queue_batches, **settings)
        self.board_id = NATIVE_BOARD_ID
        self.native_logs = logs
        self.sensor, self.adapter_index, self.queue_batches = sensor, adapter_index, queue_batches
        self.scan_seconds = scan_seconds
        self._native_status = None

    def _board_params(self, params) -> None:
        evidence = self.path / "device-before"
        evidence.mkdir()
        if self.sensor and ":" in self.sensor:
            params.mac_address = self.sensor.strip().upper()
        else:
            params.serial_number = self.sensor.split()[-1] if self.sensor else ""
        params.other_info = json.dumps({"evidence_folder": str(evidence),
            "adapter_index": self.adapter_index, "queue_batches": self.queue_batches,
            "scan_seconds": self.scan_seconds,
            "stall_seconds": self.stall_seconds,
            "diagnostics_path": str(self.path / "debug.jsonl") if self.native_logs else ""})
        self.metadata["acquisition"] = "native C++ GSP; no Python BLE frontend"
        atomic_json(self.path / "metadata.json", self.metadata)

    def _board_acc_rate(self) -> int:
        return self.acc_rate or 0

    def _status(self) -> dict:
        status = json.loads(self.board.config_board("status"))
        for name, entries in (("segment", self.segments), ("attempt", self.attempts)):
            count = status[f"{name}_count"]
            # Refresh the last entry too: its end boundary may just have closed.
            for index in range(max(0, len(entries) - 1), count):
                entry = json.loads(self.board.config_board(f"{name}:{index}"))
                if index == len(entries):
                    entries.append(entry)
                else:
                    entries[index] = entry
        self._native_status = status
        self.generation = status["generation"]
        self.received = Counter(status["source"]["received"])
        self.rejected = Counter(status["source"]["rejected"])
        self.high_water = status["source"]["high_water_batches"]
        self.accepted = Counter({k: v["samples"] for k, v in status["source"]["accepted"].items()})
        return status

    def _write(self) -> None:
        # BrainFlow's C++ worker writes directly; this thread owns bounded Stop
        # supervision so a stuck native call cannot be declared closed.
        self.done.wait()
        try:
            self.board.stop_stream()
            self.native = self._status()
            self.error = self.error or self.native["error"]
        except Exception as error:
            self._fail(f"Native Stop failure: {error}")
        finally:
            try:
                self.board.release_session()
                self.board = None
            except Exception as error:
                self._fail(f"Native close failure: {error}")
            if self.board is None and self._owner_lock:
                self._owner_lock.close()

    async def _own(self) -> None:
        self._owner_started.set()
        generation_seen, stalled_since = 0, None
        history = None
        try:
            while self.desired:
                polling = asyncio.create_task(asyncio.to_thread(self._status))
                try:
                    status = await asyncio.shield(polling)
                except asyncio.CancelledError:
                    await polling
                    raise
                if status["error"]:
                    raise RuntimeError(status["error"])
                if status["state"] == "stopped":
                    raise RuntimeError("Native acquisition stopped unexpectedly")
                if self.generation != generation_seen:
                    generation_seen, stalled_since = self.generation, None
                self.visible = await asyncio.to_thread(self._boundaries)
                now = time.monotonic_ns()
                fresh = all(v is not None and v["generation"] == self.generation
                            and 0 <= now - v["monotonic_ns"] < self.stall_seconds * 1e9
                            for v in self.visible.values())
                if status["state"] == "recording":
                    input_fresh = all(0 <= now - status["last_arrival_ns"][key] < self.stall_seconds * 1e9
                                      for key in self.streams)
                    if fresh or not input_fresh:
                        stalled_since = None
                    elif stalled_since is None:
                        stalled_since = time.monotonic()
                    if stalled_since is not None and time.monotonic() - stalled_since > self.stall_seconds:
                        raise RuntimeError("Native input continues but BrainFlow file output stopped progressing")
                    self.state = "recording" if fresh else "starting"
                    self._ever_recorded |= fresh
                else:
                    self.state = status["state"]
                updated = json.dumps([self.segments, self.attempts], sort_keys=True)
                if updated != history:
                    await asyncio.to_thread(self._persist_segments)
                    history = updated
                await asyncio.sleep(.2)
        except asyncio.CancelledError:
            pass
        except Exception as error:
            self.error = f"{type(error).__name__}: {error}"
        finally:
            self.desired, self.state = False, "stopping"
            self.done.set()
            await asyncio.to_thread(self.writer.join, self.stop_seconds)
            if self.writer.is_alive():
                self.error = "Native writer Stop deadline exceeded; file not declared closed"
            if not self._ever_recorded and not self.error:
                self.error = "Stopped before fresh file output from every enabled stream"
            self.state = "failed" if self.error else "stopped"
            await asyncio.to_thread(self._persist_segments)
            await asyncio.to_thread(atomic_json, self.path / "completion.json", self.accounting())

    def accounting(self) -> dict:
        status = self._native_status
        if status is None:
            return super().accounting()
        source = status["source"]
        return {"state": self.state, "error": self.error, "verification": self.verification,
            "received": source["received"], "accepted": source["accepted"], "rejected": source["rejected"],
            "forwarded": {key: status["samples"][PRESETS[key]] for key in self.streams},
            "native": status, "generation": status["generation"],
            "queued_batches": status["queued_batches"], "high_water_batches": source["high_water_batches"],
            "stale_notifications_fenced": source["fenced_notifications"],
            "writer_closed": self.board is None and not (self.writer and self.writer.is_alive()),
            "ever_recorded": self._ever_recorded, "diagnostics": status["diagnostics"]}
