"""Record native ECG at the maximum advertised rate and acceleration at 104 Hz.

Run from the project directory:
    python -m examples.record_movesense --sensor 234130000644 --seconds 30
"""

import argparse
import asyncio
import json
from pathlib import Path
import signal
import time

from ecg_recorder import Recorder
from ecg_recorder.checker import check_bundle, check_session
from ecg_recorder.sensor import BleSource
from ecg_recorder.store import atomic_json


async def record(sensor: str | None, seconds: float, output: Path) -> None:
    if seconds <= 0:
        raise ValueError("Recording duration must be positive")
    evidence = output / f"movesense-evidence-{time.time_ns()}"
    source = BleSource(sensor, sensor_family="movesense", ecg_rate="max",
                       motion_rate=104, motion_channels=("acc",),
                       settings_path=Path(".ecg-settings.json"), evidence_folder=evidence)
    recorder = await Recorder(source, output).start()
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopped.set)
    started: float | None = None
    deadline = time.monotonic() + 45 + seconds
    try:
        while not stopped.is_set() and not recorder.task.done():
            now = time.monotonic()
            if started is None and all(recorder.accepted.get(key, 0) > 0 for key in ("ecg", "acc")):
                started = now
                print(f"Recording {source.identity['serial']}: ECG {source.streams['ecg'].rate} Hz, "
                      f"acceleration {source.streams['acc'].rate} Hz for {seconds:g} seconds", flush=True)
            if started is not None and now - started >= seconds:
                break
            if now >= deadline:
                raise TimeoutError("Sensor did not deliver both requested streams before the deadline")
            await asyncio.sleep(.05)
    finally:
        await recorder.stop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
        if evidence.exists():
            atomic_json(evidence / "wire-fixture.json", source.last_wire_fixture)
    if recorder.error:
        raise RuntimeError(recorder.error)
    if started is None:
        raise RuntimeError("Stopped before both streams produced samples")
    assessment = check_session(recorder.store.path)
    print(json.dumps({"bundle": str(recorder.bundle), "evidence": str(evidence),
                      "assessment": assessment, "accounting": recorder.accounting(),
                      "archive": check_bundle(recorder.bundle)}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sensor", help="Movesense serial, advertised name or address")
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--output", type=Path, default=Path("recordings"))
    args = parser.parse_args()
    asyncio.run(record(args.sensor, args.seconds, args.output))


if __name__ == "__main__":
    main()
