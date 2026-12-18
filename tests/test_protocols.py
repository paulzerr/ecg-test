import asyncio
import hashlib
import json
from pathlib import Path
import struct
import unittest

from ecg_recorder.model import Stream
from ecg_recorder.movesense import GspFrames, hello, rates
from ecg_recorder.movesense import prepare
from ecg_recorder.polar import PmdLink, decode, settings


FIXTURE = json.loads((Path(__file__).parent / "fixtures/wire.json").read_text())


class ProtocolTests(unittest.TestCase):
    def test_independent_wire_values(self):
        identity = hello(bytes.fromhex(FIXTURE["gsp_hello"]))
        self.assertEqual((identity["serial"], identity["model"], identity["firmware"]), ("ABC123", "HR2", "2.3.1"))
        frames = GspFrames()
        frames.profiles[100] = (("ecg",), 4)
        batch, = frames.feed(bytes.fromhex(FIXTURE["gsp_ecg"]))
        self.assertEqual(struct.unpack("<4i", batch.data), tuple(FIXTURE["gsp_ecg_values"]))
        self.assertEqual(batch.device_timestamp, FIXTURE["gsp_timestamp_ms"])
        streams = {"ecg": Stream(130, "int24le", "uV"), "acc": Stream(25, "int16le", "millig", 3)}
        for key, width in [("ecg", 3), ("acc", 2)]:
            batch = decode(bytes.fromhex(FIXTURE[f"pmd_{key}"]), streams)
            values = [int.from_bytes(batch.data[index:index + width], "little", signed=True)
                      for index in range(0, len(batch.data), width)]
            self.assertEqual(values, FIXTURE[f"pmd_{key}_values"])

    def test_interleaved_fragments_preserve_float_bits(self):
        frames = GspFrames()
        frames.profiles = {10: (("acc", "gyro", "magn"), 8), 11: (("ecg",), 4)}
        words = [0x80000000, 0x7fc01234, 0x7f800000] + list(range(69))
        payload = struct.pack("<I72I", 2**32 - 1, *words)
        self.assertEqual(frames.feed(b"\x02\x0a" + payload[:100]), [])
        ecg = bytes.fromhex(FIXTURE["gsp_ecg"])
        self.assertEqual(len(frames.feed(ecg[:1] + b"\x0b" + ecg[2:])), 1)
        batches = frames.feed(b"\x03\x0a" + payload[100:])
        self.assertEqual(b"".join(batch.data for batch in batches), payload[4:])
        self.assertEqual([batch.count for batch in batches], [8, 8, 8])
        self.assertFalse(frames.pending)

    def test_malformed_and_orphan_packets(self):
        for payload in [b"", b"\x02", b"\x03\x01x", b"\x09\x01x"]:
            frames = GspFrames()
            frames.profiles[1] = (("ecg",), 4)
            with self.assertRaises(ValueError):
                frames.feed(payload)
        frames = GspFrames()
        frames.profiles[1] = (("ecg",), 4)
        frames.feed(b"\x02\x01abc")
        with self.assertRaises(ValueError):
            frames.feed(b"\x02\x01abc")
        with self.assertRaises(ValueError):
            frames.feed(b"\x03\x01" + b"x" * 100)
        for payload in [b"", b"\x00" * 10, b"\x00" + b"\0" * 8 + b"\x80x"]:
            with self.assertRaises(ValueError):
                decode(payload, {"ecg": Stream(130, "int24le", "uV")})

    def test_capabilities_strict(self):
        self.assertEqual(rates(b"\x02\x00\x02\x00\x01"), ([512, 256], 5))
        self.assertEqual(settings(b"\x00\x01\x82\x00\x01\x01\x0e\x00"), {0: [130], 1: [14]})
        for payload in [b"", b"\x00", b"\x02\x01"]:
            with self.assertRaises(ValueError):
                rates(payload)
        with self.assertRaises(ValueError):
            settings(b"\x00\x02\x01")

    def test_polar_one_byte_channels_followed_by_another_setting(self):
        self.assertEqual(settings(bytes.fromhex("0402010300016400")), {4: [1, 3], 0: [100]})
        for payload in ["040203", "0400", "040103040101", "05010100"]:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                settings(bytes.fromhex(payload))


class CapabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_pmd_overlapping_requests_keep_their_own_response(self):
        class Client:
            async def write_gatt_char(self, uuid, packet, response):
                # Another caller attempts a request while this one awaits its ACK.
                await asyncio.sleep(.01)
                link.control(None, bytearray([0xf0, packet[0], packet[1], 0, 0, packet[1]]))
        link = PmdLink(Client(), lambda _: None)
        self.assertEqual(await asyncio.gather(link.command(1, 0), link.command(1, 2)), [b"\0", b"\x02"])
        self.assertIsNone(link.pending)

    async def test_pmd_cancelled_request_releases_transaction(self):
        sent = asyncio.Event()
        class Client:
            async def write_gatt_char(self, uuid, packet, response):
                if packet[1] == 0:
                    sent.set()
                else:
                    link.control(None, bytearray([0xf0, packet[0], packet[1], 0, 0]))
        link = PmdLink(Client(), lambda _: None)
        pending = asyncio.create_task(link.command(1, 0))
        await sent.wait()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(await asyncio.wait_for(link.command(1, 2), 1), b"")
        self.assertIsNone(link.pending)

    async def test_movesense_rate_profiles_decode_consecutive_fragmented_arrays(self):
        class Link:
            capabilities = {}
            async def command(self, code, path=""):
                payloads = {"": FIXTURE["gsp_hello"],
                    "/Meas/ECG/Info": "077d008000c800fa000001f4010002100003280064009600010000003f",
                    "/Meas/Acc/Info": "080d001a0034006800d000a001410382060402040810",
                    "/Meas/Gyro/Info": "080d001a0034006800d000a001410382060402040810",
                    "/Meas/IMU/Info": "080d001a0034006800d000a001410382060402040810"}
                return 1, bytes.fromhex(payloads[path])
        # 13..833 Hz counts agree with saved physical ACC notifications. Combined
        # and 1666 Hz cases exercise the documented layout, not physical coverage.
        for rate, count in [(13, 1), (26, 2), (52, 4), (104, 8), (208, 8), (416, 8), (833, 8), (1666, 8)]:
            for channels in [("acc",), ("acc", "gyro")]:
                with self.subTest(rate=rate, channels=channels):
                    _, _, subscriptions = await prepare(Link(), "max", rate, channels)
                    frames = GspFrames()
                    frames.profiles[10] = subscriptions[1][1:]
                    data = bytes(range(count * 12 * len(channels)))
                    for timestamp in [100, 200]:
                        payload = struct.pack("<I", timestamp) + data
                        self.assertEqual(frames.feed(b"\x02\x0a" + payload[:11]), [])
                        batches = frames.feed(b"\x03\x0a" + payload[11:])
                        self.assertEqual([batch.count for batch in batches], [count] * len(channels))
                        self.assertEqual(b"".join(batch.data for batch in batches), data)
                        self.assertEqual([batch.device_timestamp for batch in batches], [timestamp] * len(channels))
                    self.assertFalse(frames.pending)

    async def test_observed_movesense_max_ecg_and_acceleration_only(self):
        class Link:
            capabilities = {}
            async def command(self, code, path=""):
                payloads = {"": FIXTURE["gsp_hello"],
                    "/Meas/ECG/Info": "077d008000c800fa000001f4010002100003280064009600010000003f",
                    "/Meas/Acc/Info": "080d001a0034006800d000a001410382060402040810"}
                return 1, bytes.fromhex(payloads[path])
        _, streams, subscriptions = await prepare(Link(), "max", 104, ("acc",))
        self.assertEqual(set(streams), {"ecg", "acc"})
        self.assertEqual((streams["ecg"].rate, streams["acc"].rate), (512, 104))
        self.assertEqual(subscriptions, [("/Meas/ECG/512", ("ecg",), 16),
                                         ("/Meas/Acc/104", ("acc",), 8)])


class CompiledFirmwarePacketTests(unittest.TestCase):
    def test_distributed_packetizer_outputs_match_native_bytes(self):
        fixture = json.loads((Path(__file__).parent / "fixtures/gsp_default_packetizer.json").read_text())
        for case in fixture['results']:
            with self.subTest(channels=case['channels'], count=case['count_each']):
                decoder = GspFrames()
                decoder.profiles[17] = (tuple(case['channels']), case['count_each'])
                batches = []
                for raw in case['packets_hex']:
                    batches.extend(decoder.feed(bytes.fromhex(raw)))
                self.assertEqual(len(batches), len(case['channels']))
                self.assertFalse(decoder.pending)
                for batch in batches:
                    self.assertEqual(batch.count, case['count_each'])
                    self.assertEqual(batch.device_timestamp, case['expected_timestamp'])
                    self.assertEqual(hashlib.sha256(batch.data).hexdigest(), case['native_hashes'][batch.stream])
