import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from ecg_recorder.sensor import BleSource
from ecg_recorder.settings import read_settings, save_settings
from ecg_recorder.store import atomic_json


class SettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "settings.json"
        self.devices = [{"address": "NEW", "name": "Movesense ABC", "family": "movesense"},
                        {"address": "OTHER", "name": "Movesense XYZ", "family": "movesense"}]

    def tearDown(self):
        self.temporary.cleanup()

    async def test_saved_sensor_survives_new_source_and_skips_discovery(self):
        save_settings(self.path, sensor={"serial": "ABC", "family": "movesense", "address": "OLD"}, output="folder")
        with patch("ecg_recorder.sensor.discover", AsyncMock(return_value=self.devices)) as discovery:
            source = BleSource(settings_path=self.path)
            self.assertEqual(await source._locate(), ("OLD", "ABC"))
            discovery.assert_not_awaited()
            # A failed cached attempt falls back to discovery.
            self.assertEqual(await source._locate(), ("NEW", "ABC"))
        self.assertEqual(read_settings(self.path)["output"], "folder")

    async def test_explicit_selection_wins(self):
        save_settings(self.path, sensor={"serial": "ABC", "family": "movesense", "address": "OLD"})
        with patch("ecg_recorder.sensor.discover", AsyncMock(return_value=self.devices)):
            source = BleSource("XYZ", settings_path=self.path)
            self.assertEqual(await source._locate(), ("OTHER", "XYZ"))

    async def test_missing_corrupt_wrong_shape_and_pinned_rediscovery(self):
        for contents in (None, "{", "[]", '{"sensor": null}'):
            if contents is not None:
                self.path.write_text(contents)
            with patch("ecg_recorder.sensor.discover", AsyncMock(return_value=self.devices)):
                source = BleSource(settings_path=self.path)
                self.assertEqual(await source._locate(), ("NEW", "ABC"))
                source.pinned = "XYZ"
                self.assertEqual(await source._locate(), ("OTHER", "XYZ"))
                source.pinned = "ABSENT"
                with self.assertRaises(ConnectionError):
                    await source._locate()

    async def test_default_family_uses_last_success(self):
        save_settings(self.path, sensor={"serial": "123", "family": "polar", "address": "ADDR"})
        source = BleSource(settings_path=self.path)
        self.assertEqual(source.sensor_family, "polar")
        self.assertEqual(source.ecg_rate, 130)
        self.assertEqual(source.motion_rate, 25)

    async def test_explicit_sensor_can_override_remembered_family(self):
        save_settings(self.path, sensor={"serial": "ABC", "family": "movesense", "address": "OLD"})
        devices = self.devices + [{"address": "POLAR", "name": "Polar H10 H10SER", "family": "polar"}]
        with patch("ecg_recorder.sensor.discover", AsyncMock(return_value=devices)):
            source = BleSource("H10SER", settings_path=self.path)
            self.assertEqual(await source._locate(), ("POLAR", "H10SER"))
            self.assertEqual((source.sensor_family, source.ecg_rate), ("polar", 130))
            self.assertEqual(source.motion_rate, 25)

    async def test_family_default_does_not_override_explicit_motion_settings(self):
        for requested in [None, 52, "max"]:
            with self.subTest(requested=requested):
                source = BleSource(sensor_family="polar", motion_rate=requested)
                self.assertEqual(source.motion_rate, requested)
        self.assertEqual(BleSource(sensor_family="movesense").motion_rate, 52)

    async def test_cli_preserves_family_default_and_motion_off(self):
        from ecg_recorder.cli import parser
        for arguments, expected in [(["record", "--family", "polar"], 25),
                                    (["record", "--family", "movesense"], 52),
                                    (["record", "--family", "polar", "--motion-rate", "off"], None)]:
            args = parser().parse_args(arguments)
            source = BleSource(sensor_family=args.family, motion_rate=args.motion_rate)
            self.assertEqual(source.motion_rate, expected)
