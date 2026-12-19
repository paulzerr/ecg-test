import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from ecg_recorder import movesense, polar
from ecg_recorder.recorder import Recorder
from ecg_recorder.sensor import BleSource


FIXTURE = json.loads((Path(__file__).parent / "fixtures/wire.json").read_text())


class Client:
    """BLE transport double; protocol preparation and lifecycle stay real."""

    def __init__(self, address, disconnected_callback, **kwargs):
        self.callback = disconnected_callback
        self.is_connected = False
        self.notifications = {}
        self.commands = []
        self.started = asyncio.Event()
        self.stale_disconnect = False
        self.connected_on_enter = True
        self.reject_acc = False
        self.withhold_acc_ack = False
        self.fail_stop = False
        self.withhold_stop_ack = False
        self.measurement_status = b"\x00\x02"

    async def __aenter__(self):
        if self.stale_disconnect:
            self.callback(self)
        self.is_connected = self.connected_on_enter
        return self

    async def __aexit__(self, *args):
        self.is_connected = False
        self.callback(self)

    async def start_notify(self, uuid, callback):
        self.notifications[uuid] = callback

    async def read_gatt_char(self, uuid):
        return {polar.CONTROL: b"\x0f\x05",
                "00002a25-0000-1000-8000-00805f9b34fb": b"ABC123",
                "00002a24-0000-1000-8000-00805f9b34fb": b"Polar H10",
                "00002a26-0000-1000-8000-00805f9b34fb": b"fixture"}[uuid]

    async def write_gatt_char(self, uuid, packet, response):
        self.commands.append(bytes(packet))
        code = packet[0]
        kind = packet[1] if len(packet) > 1 else 255
        if uuid == polar.CONTROL:
            status, payload = 0, b""
            if code == 1:
                payload = bytes.fromhex("0001820001010e00" if kind == 0 else "000119000101100002010800040103")
            elif code == 5:
                payload = self.measurement_status
            elif code == 2 and kind == 2:
                if self.reject_acc:
                    status = 1
                self.started.set()
                if self.withhold_acc_ack:
                    return
            elif code == 3 and self.fail_stop:
                status = 1
            elif code == 3 and self.withhold_stop_ack:
                return
            self.notifications[polar.CONTROL](None, bytearray([0xf0, code, kind, status, 0]) + payload)
        else:
            payload = {b"": bytes.fromhex(FIXTURE["gsp_hello"]),
                       b"/Meas/ECG/Info": bytes.fromhex("077d008000c800fa000001f4010002100003280064009600010000003f"),
                       b"/Meas/Acc/Info": bytes.fromhex("080d001a0034006800d000a001410382060402040810")}.get(packet[2:], b"")
            self.notifications[movesense.NOTIFY](None, bytearray([1, kind]) + (b"\xc8\0" if code else b"") + payload)
            if code == 1 and packet[2:].startswith(b"/Meas/Acc/"):
                self.started.set()


class SensorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = Client("test", lambda _: None)
        self.ready = AsyncMock()

    def source(self, family):
        source = BleSource(sensor_family=family, motion_channels=("acc",), remember=False)
        source._locate = AsyncMock(return_value=("test", None))
        return source

    def connect(self, address, disconnected_callback, **kwargs):
        self.client.callback = disconnected_callback
        return self.client

    async def test_polar_saves_original_status_and_notifications_before_start(self):
        descriptor = SimpleNamespace(uuid="00002902-0000-1000-8000-00805f9b34fb", handle=7)
        self.client.services = SimpleNamespace(get_characteristic=lambda _: SimpleNamespace(descriptors=[descriptor]))
        self.client.read_gatt_descriptor = AsyncMock(return_value=b"\0\0")
        with tempfile.TemporaryDirectory() as output:
            source = self.source("polar")
            source.evidence_folder = Path(output)
            with patch("ecg_recorder.sensor.BleakClient", self.connect):
                task = asyncio.create_task(source.run(lambda _: None, self.ready))
                await asyncio.wait_for(self.client.started.wait(), 2)
                snapshot = json.loads(next(Path(output).glob("polar-sensor-before-*.json")).read_text())
                self.assertEqual(snapshot["original_measurement_status_hex"], "0002")
                self.assertEqual(len(snapshot["planned_commands"]), 2)
                self.assertEqual(self.client.commands[2], b"\x05")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_polar_refuses_to_replace_an_active_measurement(self):
        descriptor = SimpleNamespace(uuid="00002902-0000-1000-8000-00805f9b34fb", handle=7)
        self.client.services = SimpleNamespace(get_characteristic=lambda _: SimpleNamespace(descriptors=[descriptor]))
        self.client.read_gatt_descriptor = AsyncMock(return_value=b"\0\0")
        self.client.measurement_status = b"\x40\x02"
        with tempfile.TemporaryDirectory() as output:
            source = self.source("polar")
            source.evidence_folder = Path(output)
            with patch("ecg_recorder.sensor.BleakClient", self.connect), self.assertRaisesRegex(ValueError, "already active"):
                await source.run(lambda _: None, self.ready)
        self.assertFalse(any(packet[0] == 2 for packet in self.client.commands))

    async def test_discovered_device_is_reused_without_an_implicit_second_scan(self):
        device = SimpleNamespace(address="test", name="Movesense ABC123")
        source = BleSource("ABC123", sensor_family="movesense", motion_channels=("acc",), remember=False)
        targets = []
        def connect(target, **kwargs):
            targets.append(target)
            return self.connect(target, **kwargs)
        with patch("ecg_recorder.sensor.BleakScanner.discover", AsyncMock(return_value=[device])), \
                patch("ecg_recorder.sensor.BleakClient", connect):
            task = asyncio.create_task(source.run(lambda _: None, self.ready))
            await asyncio.wait_for(self.client.started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(targets, [device])

    async def test_internal_retry_disconnect_does_not_end_successful_connection(self):
        for family in ("movesense", "polar"):
            with self.subTest(family=family):
                self.client = Client("test", lambda _: None)
                self.client.stale_disconnect = True
                source = self.source(family)
                with patch("ecg_recorder.sensor.BleakClient", self.connect):
                    task = asyncio.create_task(source.run(lambda _: None, self.ready))
                    try:
                        await asyncio.wait_for(self.client.started.wait(), 1)
                        await asyncio.sleep(.01)
                        self.assertFalse(task.done())
                        self.assertTrue(self.client.is_connected)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                self.assertFalse(self.client.is_connected)
                if family == "polar":
                    self.assertEqual(self.client.commands[-2:], [b"\x03\x02", b"\x03\0"])

    async def test_real_disconnect_is_still_reported_without_sending_stop(self):
        source = self.source("polar")
        with patch("ecg_recorder.sensor.BleakClient", self.connect):
            task = asyncio.create_task(source.run(lambda _: None, self.ready))
            await asyncio.wait_for(self.client.started.wait(), 1)
            self.client.is_connected = False
            self.client.callback(self.client)
            with self.assertRaisesRegex(ConnectionError, "Bluetooth link disconnected"):
                await asyncio.wait_for(task, 1)
        self.assertFalse(any(packet[0] == 3 for packet in self.client.commands))

    async def test_disconnected_client_cannot_be_declared_ready(self):
        self.client.connected_on_enter = False
        with patch("ecg_recorder.sensor.BleakClient", self.connect):
            with self.assertRaisesRegex(ConnectionError, "during connection"):
                await self.source("polar").run(lambda _: None, self.ready)
        self.ready.assert_not_awaited()

    async def test_partial_polar_start_stops_the_stream_that_did_start(self):
        self.client.reject_acc = True
        with patch("ecg_recorder.sensor.BleakClient", self.connect):
            with self.assertRaisesRegex(ValueError, "PMD rejected"):
                await self.source("polar").run(lambda _: None, self.ready)
        self.assertEqual(self.client.commands[-1], b"\x03\0")
        self.assertFalse(self.client.is_connected)

    async def test_recorder_surfaces_failed_polar_stop_and_retains_files(self):
        self.client.fail_stop = True
        with tempfile.TemporaryDirectory() as output, patch("ecg_recorder.sensor.BleakClient", self.connect):
            recorder = await Recorder(self.source("polar"), Path(output)).start()
            await asyncio.wait_for(self.client.started.wait(), 1)
            await recorder.stop()
            self.assertEqual(recorder.state, "failed")
            self.assertIn("Polar stream cleanup failed", recorder.error)
            self.assertFalse(self.client.is_connected)
            self.assertTrue(recorder.session.exists())

    async def test_cancellation_during_partial_start_stops_acknowledged_stream(self):
        self.client.withhold_acc_ack = True
        with patch("ecg_recorder.sensor.BleakClient", self.connect):
            task = asyncio.create_task(self.source("polar").run(lambda _: None, self.ready))
            await asyncio.wait_for(self.client.started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.client.commands[-1], b"\x03\0")
        self.assertFalse(self.client.is_connected)

    async def test_missing_stop_ack_reaches_deadline_and_disconnects(self):
        self.client.withhold_stop_ack = True
        timeout = asyncio.timeout
        with patch("ecg_recorder.sensor.BleakClient", self.connect), \
                patch("ecg_recorder.sensor.asyncio.timeout", side_effect=lambda _: timeout(.02)):
            task = asyncio.create_task(self.source("polar").run(lambda _: None, self.ready))
            await asyncio.wait_for(self.client.started.wait(), 1)
            task.cancel()
            with self.assertRaisesRegex(RuntimeError, "Polar stream cleanup failed"):
                await asyncio.wait_for(task, 1)
        self.assertFalse(self.client.is_connected)

    async def test_recorder_normal_polar_stop_acknowledges_both_streams(self):
        with tempfile.TemporaryDirectory() as output, patch("ecg_recorder.sensor.BleakClient", self.connect):
            recorder = await Recorder(self.source("polar"), Path(output)).start()
            await asyncio.wait_for(self.client.started.wait(), 1)
            await recorder.stop()
            self.assertEqual(recorder.state, "stopped")
            self.assertIsNone(recorder.error)
            self.assertEqual(self.client.commands[-2:], [b"\x03\x02", b"\x03\0"])

