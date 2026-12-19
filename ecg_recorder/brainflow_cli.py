"""Record Movesense or Polar ECG + acceleration directly through BrainFlow.

    python -m examples.record_movesense_brainflow --sensor 234130000644 --seconds 60
"""

import argparse
import asyncio
import json
import math
from pathlib import Path
import signal
import time

from ecg_recorder.brainflow_session import MovesenseSession, PolarSession
from ecg_recorder.native_session import NativeMovesenseSession
from ecg_recorder.brainflow_format import check_brainflow_session


async def record(sensor: str | None, seconds: float | None = None, *,
                 ecg_rate: int | None = None, acc_rate: int | None | str = "default",
                 output: Path = Path("recordings"), diagnostics: bool = False,
                 family: str = "movesense", transport: str = "python",
                 startup_timeout: float | None = None) -> Path:
    if seconds is not None and (not math.isfinite(seconds) or seconds <= 0):
        raise ValueError("Duration must be a positive finite number")
    if startup_timeout is not None and (not math.isfinite(startup_timeout) or startup_timeout <= 0):
        raise ValueError("Startup timeout must be a positive finite number")
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    if family not in ("movesense", "polar"):
        raise ValueError("Unknown sensor family")
    if transport not in ("python", "native") or (family == "polar" and transport == "native"):
        raise ValueError("Native acquisition currently supports Movesense only")
    ecg_rate = ecg_rate if ecg_rate is not None else (130 if family == "polar" else 512)
    acc_rate = (25 if family == "polar" else 104) if acc_rate == "default" else acc_rate
    constructor = PolarSession if family == "polar" else NativeMovesenseSession if transport == "native" else MovesenseSession
    session = constructor(sensor, output, ecg_rate=ecg_rate, acc_rate=acc_rate, logs=diagnostics)
    failure = None
    handlers = []
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stopped.set)
            handlers.append(sig)
        await session.start()
        print(f"Connecting; session: {session.path}", flush=True)
        ready_at = None
        began = time.monotonic()
        while not stopped.is_set() and not session.task.done():
            now = time.monotonic()
            if ready_at is None and session.state == "recording":
                ready_at = now
                print(f"Recording: ECG {ecg_rate} Hz, ACC {acc_rate if acc_rate else 'off'}", flush=True)
            if ready_at is None and startup_timeout is not None and now - began > startup_timeout:
                raise TimeoutError(f"All enabled streams did not reach the recording files within {startup_timeout:g} seconds")
            if ready_at is not None and seconds is not None and now - ready_at >= seconds:
                break
            await asyncio.sleep(.1)
    except Exception as error:
        failure = error
    finally:
        try:
            await session.stop()
        except Exception as stop_error:
            if failure:
                raise RuntimeError(f"{failure}; Stop failed: {stop_error}") from failure
            raise
        finally:
            for sig in handlers:
                loop.remove_signal_handler(sig)
    if session.task is None:
        raise failure or RuntimeError("Recording could not be opened")
    result = await session.check()
    print(json.dumps({"session": str(session.path), "assessment": result}, indent=2))
    if failure:
        raise failure
    if session.error:
        raise RuntimeError(session.error)
    return session.path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sensor", help="Serial, advertised name or Bluetooth address")
    parser.add_argument("--family", choices=("movesense", "polar"), default="movesense")
    parser.add_argument("--transport", choices=("python", "native"), default="python",
                        help="Native C++ GSP acquisition is available for Movesense")
    parser.add_argument("--seconds", type=float, help="Duration after fresh file output; omit to record until Ctrl-C")
    parser.add_argument("--startup-timeout", type=float, metavar="SECONDS",
                        help="Optional startup limit; by default retry temporary connection failures until Ctrl-C")
    parser.add_argument("--ecg-rate", type=int, help="Default: Movesense 512, Polar 130")
    parser.add_argument("--acc-rate", type=int, help="Default: Movesense 104, Polar 25; 0 disables acceleration")
    parser.add_argument("--output", type=Path, default=Path("recordings"))
    parser.add_argument("--diagnostics", action="store_true", help="Also record detailed protocol logs")
    parser.add_argument("--check", type=Path, metavar="SESSION", help="Only verify an existing recording")
    args = parser.parse_args()
    if args.check:
        result = check_brainflow_session(args.check)
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if result["driver_to_file"] == "PASS" and result["completion"] == "stopped" else 1)
    from brainflow.board_shim import BoardShim
    if not args.diagnostics:
        BoardShim.disable_board_logger()
    asyncio.run(record(args.sensor, args.seconds, ecg_rate=args.ecg_rate,
                       acc_rate="default" if args.acc_rate is None else args.acc_rate or None,
                       output=args.output, diagnostics=args.diagnostics, family=args.family, transport=args.transport,
                       startup_timeout=args.startup_timeout))


if __name__ == "__main__":
    main()
