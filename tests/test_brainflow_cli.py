"""Manual startup may outlast short-test deadlines; Stop remains responsive."""
import asyncio
from contextlib import redirect_stdout
import io
from pathlib import Path
import signal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ecg_recorder import brainflow_cli as cli


class Session:
    def __init__(self):
        self.path = Path("simulated-startup.brainflow")
        self.state, self.error = "connecting", None
        self.task = asyncio.get_running_loop().create_future()
        self.stopped = self.checked = False

    async def start(self):
        return self

    async def stop(self):
        self.stopped, self.state = True, "stopped"
        self.task.set_result(None)

    async def check(self):
        self.checked = True
        return {"driver_to_file": "PASS", "completion": "stopped"}


class BrainFlowCliTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, *, transport="python", startup_timeout=None, cancel=False):
        session, output = Session(), io.StringIO()
        handlers, removed = {}, []
        elapsed, sleeps = 0, 0

        async def sleep(_):
            nonlocal elapsed, sleeps
            elapsed += 61
            sleeps += 1
            if sleeps == 3:
                if cancel:
                    handlers[signal.SIGINT]()
                else:
                    session.state = "recording"

        def remove(sig):
            removed.append(sig)
            handlers.pop(sig)

        loop = SimpleNamespace(add_signal_handler=lambda sig, callback: handlers.update({sig: callback}),
                               remove_signal_handler=remove)
        runtime = SimpleNamespace(Event=asyncio.Event, get_running_loop=lambda: loop, sleep=sleep)
        try:
            with (patch.object(cli, "asyncio", runtime),
                  patch.object(cli, "time", SimpleNamespace(monotonic=lambda: elapsed)),
                  patch.object(cli, "MovesenseSession", return_value=session),
                  patch.object(cli, "NativeMovesenseSession", return_value=session),
                  redirect_stdout(output)):
                result = await cli.record("fixture", seconds=1, transport=transport,
                                          startup_timeout=startup_timeout)
        finally:
            self.assertTrue(session.stopped)
            self.assertTrue(session.checked)
            self.assertCountEqual(removed, (signal.SIGINT, signal.SIGTERM))
            self.output = output.getvalue()
        return result, elapsed

    async def test_manual_startup_continues_past_two_minutes_before_duration_begins(self):
        for transport in ("python", "native"):
            with self.subTest(transport=transport):
                path, elapsed = await self.exercise(transport=transport)
                self.assertEqual(path, Path("simulated-startup.brainflow"))
                self.assertEqual(elapsed, 244)
                self.assertEqual(self.output.count("Recording:"), 1)

    async def test_startup_timeout_is_enforced_only_when_requested(self):
        for transport in ("python", "native"):
            with self.subTest(transport=transport), self.assertRaisesRegex(TimeoutError, "120 seconds"):
                await self.exercise(transport=transport, startup_timeout=120)
            self.assertNotIn("Recording:", self.output)

    async def test_ctrl_c_still_stops_while_waiting_after_two_minutes(self):
        _, elapsed = await self.exercise(cancel=True)
        self.assertEqual(elapsed, 183)
        self.assertNotIn("Recording:", self.output)

    async def test_invalid_startup_limits_are_rejected_before_connection(self):
        for timeout in (0, -1, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "Startup timeout"):
                await cli.record("fixture", startup_timeout=timeout)

    async def test_invalid_arguments_never_install_signal_handlers(self):
        for options in ({"seconds": float("nan")}, {"seconds": float("inf")},
                        {"family": "unknown"}, {"transport": "unknown"}, {"ecg_rate": 0}):
            with self.subTest(options=options), patch.object(cli, "asyncio") as runtime:
                with self.assertRaises(ValueError):
                    await cli.record("fixture", **options)
                runtime.get_running_loop.return_value.add_signal_handler.assert_not_called()

    async def test_stop_failure_still_removes_signal_handlers(self):
        from unittest.mock import AsyncMock
        session = Session()
        session.start = AsyncMock(side_effect=RuntimeError("opening failed"))
        session.stop = AsyncMock(side_effect=RuntimeError("stop failed"))
        loop = SimpleNamespace(add_signal_handler=lambda *_: None, remove_signal_handler=lambda sig: removed.append(sig))
        removed = []
        with (patch.object(cli, "MovesenseSession", return_value=session),
              patch.object(cli.asyncio, "get_running_loop", return_value=loop),
              self.assertRaisesRegex(RuntimeError, "opening failed; Stop failed: stop failed")):
            await cli.record("fixture")
        self.assertCountEqual(removed, (signal.SIGINT, signal.SIGTERM))
