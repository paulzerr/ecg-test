"""Small command-line entry points for the SDK."""

import argparse
import asyncio
import json
from pathlib import Path
import signal

from .checker import check_bundle, check_session
from .diagnostics import run_qualification
from .recorder import Recorder
from .recovery import recover
from .replay import ReplaySource, SyntheticSource
from .sensor import BleSource, discover
from .settings import read_settings, save_settings


def rate(value: str) -> int | str | None:
    if value == "off":
        return None
    if value in ("max", "default"):
        return value
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("Rate must be positive, default, max or off")
    return result


def ecg_rate(value: str) -> int | str:
    result = rate(value)
    if result is None or result == "default":
        raise argparse.ArgumentTypeError("ECG rate must be positive or max")
    return result


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Native ECG and chest-motion recorder")
    root.add_argument("--settings", type=Path, default=Path(".ecg-settings.json"), help="Local settings record")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("scan", help="Discover supported sensor advertisements")
    for name in ("record", "diagnostics", "qualify"):
        command = commands.add_parser(name)
        command.add_argument("--output", type=Path)
        command.add_argument("--sensor", help="Exact serial, full advertised name or Bluetooth address")
        command.add_argument("--family", choices=("movesense", "polar"))
        command.add_argument("--ecg-rate", type=ecg_rate)
        command.add_argument("--motion-rate", type=rate, default="default",
                             help="Motion Hz, max or off; default: Movesense 52, Polar 25")
        command.add_argument("--motion-channels", nargs="+", choices=("acc", "gyro", "magn"),
                             default=("acc", "gyro", "magn"))
        command.add_argument("--seconds", type=float, default=None if name == "record" else 10)
        if name != "qualify":
            command.add_argument("--synthetic", action="store_true", help="Clearly labelled simulated recording")
            command.add_argument("--replay", type=Path, help="Replay a native .session folder")
            command.add_argument("--logs", action="store_true", help="Detailed logs; off by default")
        else:
            command.add_argument("--skip-physical", metavar="REASON", help="Keep the physical stage visible as NOT TESTED")
    command = commands.add_parser("check")
    command.add_argument("path", type=Path)
    command.add_argument("--expected", type=Path, help="Independent input counts and native-byte hashes")
    command = commands.add_parser("recover")
    command.add_argument("path", type=Path)
    command.add_argument("--finalize", action="store_true", help="Disarm interrupted capture; preserve native files")
    return root


async def execute(args) -> int:
    if args.command == "scan":
        print(json.dumps(await discover(), indent=2))
        return 0
    if args.command == "check":
        expected = json.loads(args.expected.read_text()) if args.expected else None
        result = check_session(args.path, expected) if args.path.is_dir() else check_bundle(args.path)
        print(json.dumps(result, indent=2))
        return 1 if "FAIL" in (result["file_integrity"], result.get("acquisition_quality")) else 0
    if args.command == "recover":
        print(json.dumps(await asyncio.to_thread(recover, args.path, finalize=args.finalize), indent=2))
        return 0
    settings = read_settings(args.settings)
    output = args.output or Path(settings.get("output", "recordings"))
    if args.seconds is not None and args.seconds <= 0:
        raise ValueError("Positive duration required")
    if args.command == "qualify":
        # Isolated diagnostics never update connection or output preferences.
        source = BleSource(args.sensor, sensor_family=args.family, ecg_rate=args.ecg_rate,
                           motion_rate=args.motion_rate, remember=False, motion_channels=tuple(args.motion_channels))
        folder = await run_qualification(output, physical_source=source, physical_seconds=args.seconds,
                                         skip_reason=args.skip_physical)
        print(folder)
        report_path = folder / "report.json"
        report = json.loads(report_path.read_text())
        print(json.dumps({entry["name"]: entry["status"] for entry in report["results"]}, indent=2))
        return 0 if report["overall"] == "PASS" else 2
    if args.synthetic and args.replay:
        raise ValueError("Choose synthetic or replay")
    seconds = args.seconds
    if args.synthetic:
        source = SyntheticSource(seconds or 10, realtime=True)
    elif args.replay:
        source = ReplaySource(args.replay)
    else:
        source = BleSource(args.sensor, sensor_family=args.family, ecg_rate=args.ecg_rate,
                           motion_rate=args.motion_rate,
                           settings_path=args.settings if args.command == "record" else None,
                           remember=args.command == "record",
                           motion_channels=tuple(args.motion_channels))
    recorder = await Recorder(source, output, logs=args.command == "diagnostics" or args.logs).start()
    if args.command == "record" and not (args.synthetic or args.replay):
        await asyncio.to_thread(save_settings, args.settings, output=str(output.resolve()))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    requested_stop = asyncio.create_task(stop.wait())
    finished = asyncio.create_task(source.finished.wait()) if hasattr(source, "finished") else None
    try:
        print(f"Session: {recorder.store.path}", flush=True)
        waiters = [recorder.task, requested_stop] + ([finished] if finished else [])
        await asyncio.wait(waiters, timeout=None if args.synthetic else seconds,
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        requested_stop.cancel()
        if finished:
            finished.cancel()
        await recorder.stop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
    print(json.dumps({"state": recorder.state, "error": recorder.error,
                      "session": str(recorder.session) if recorder.session else None,
                      "native_files": [str(p) for p in recorder.store.path.glob("native-*.bin")],
                      "diagnostics": recorder.accounting()["diagnostics"]}, indent=2))
    return 1 if recorder.error else 0


def main() -> None:
    args = parser().parse_args()
    try:
        code = asyncio.run(execute(args))
    except (OSError, ValueError, RuntimeError) as error:
        print(f"{type(error).__name__}: {error}")
        code = 1
    raise SystemExit(code)
