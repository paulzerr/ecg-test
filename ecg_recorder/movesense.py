"""Movesense GSP v1. Wire profiles remain provisional until physical validation."""

import asyncio
from collections.abc import Callable
import struct
import time

from .model import Batch, Stream

COMMAND = "34800001-7185-4d5d-b431-630e7050e8f0"
NOTIFY = "34800002-7185-4d5d-b431-630e7050e8f0"


class GspStatusError(ValueError):
    def __init__(self, status: int, code: int | None = None, path: str = ""):
        self.status = status
        super().__init__(f"GSP status {status}; command={code}, resource={path or 'HELLO'}")


def hello(payload: bytes) -> dict:
    if not payload or payload[0] != 1 or not payload.endswith(b"\0"):
        raise ValueError("Unsupported or truncated GSP HELLO")
    fields = payload[1:-1].decode("utf-8").split("\0")
    if len(fields) != 5 or not fields[0]:
        raise ValueError("Incomplete GSP identity")
    return dict(zip(("serial", "model", "dfu_address", "app", "firmware"), fields)) | {
        "family": "movesense", "app_version": fields[4],
        "firmware_provenance": "GSP HELLO AppVersion; core firmware version not independently verified"}


def rates(payload: bytes, offset: int = 0) -> tuple[list[int], int]:
    if len(payload) <= offset:
        raise ValueError("Missing capability array")
    count = payload[offset]
    end = offset + 1 + count * 2
    if not count or len(payload) < end:
        raise ValueError("Truncated capability array")
    values = list(struct.unpack_from(f"<{count}H", payload, offset + 1))
    if not all(values):
        raise ValueError("Zero advertised rate")
    return values, end


class GspFrames:
    """Expected size is explicit. Never infer fragment completion from arrival time."""

    def __init__(self):
        self.profiles: dict[int, tuple[tuple[str, ...], int]] = {}
        self.pending: dict[int, bytes] = {}
        self.receipts: dict[int, tuple[int, int]] = {}

    def feed(self, packet: bytes) -> list[Batch]:
        import time
        if len(packet) < 3 or packet[0] not in (2, 3) or packet[1] not in self.profiles:
            raise ValueError("Unknown/truncated GSP data packet")
        kind, reference = packet[:2]
        channels, count = self.profiles[reference]
        width = 4 if channels == ("ecg",) else 12 * len(channels)
        expected = 4 + count * width
        if kind == 2:
            if reference in self.pending:
                raise ValueError("New DATA before previous fragmented batch completed")
            body = packet[2:]
            self.receipts[reference] = (time.monotonic_ns(), time.time_ns())
        else:
            if reference not in self.pending:
                raise ValueError("Orphan DATA_PART2")
            body = self.pending.pop(reference) + packet[2:]
        if len(body) > expected:
            raise ValueError("GSP data exceeds declared native shape")
        if len(body) < expected:
            self.pending[reference] = body
            return []
        monotonic, utc = self.receipts.pop(reference)
        timestamp = int.from_bytes(body[:4], "little")
        size = count * (4 if channels == ("ecg",) else 12)
        return [Batch(key, body[4 + index * size:4 + (index + 1) * size], count, timestamp,
                      "movesense_uptime_ms_batch_first_anchor", monotonic, utc,
                      bytes([reference]) + body[:4]) for index, key in enumerate(channels)]


class GspLink:
    def __init__(self, client, emit: Callable, *, trace=None, capture_fixture: bool = False):
        self.client, self.emit = client, emit
        self.trace, self.capture_fixture = trace, capture_fixture
        self.frames = GspFrames()
        self.responses: dict[int, asyncio.Future] = {}
        self.reference = 0
        self.lock = asyncio.Lock()
        self.failure = asyncio.get_running_loop().create_future()
        self.capabilities = {}
        self.wire_fixture: list[dict] = []

    def notify(self, sender, raw: bytearray) -> None:
        packet = bytes(raw)
        if self.trace:
            self.trace.emit("notification", source="gsp", raw=packet)
        if self.capture_fixture and len(self.wire_fixture) < 64:
            self.wire_fixture.append({"hex": packet.hex(), "monotonic_ns": time.monotonic_ns(),
                                      "utc_ns": time.time_ns()})
        try:
            if len(packet) < 2:
                raise ValueError("Short GSP packet")
            if packet[0] == 1:
                response = self.responses.get(packet[1])
                if response is None or response.done():
                    raise ValueError("Unmatched GSP response")
                response.set_result(packet[2:])
            else:
                for batch in self.frames.feed(packet):
                    self.emit(batch)
        except Exception as error:
            if not self.failure.done():
                self.failure.set_result(error)

    async def command(self, code: int, path: str = "", reference: int | None = None) -> tuple[int, bytes]:
        # Default Firmware has one pending GET-reference slot. Its /Info paths
        # are HELLO assembly stages and do not clear that slot as ordinary GETs.
        if code == 4 and path.strip("/") in {"Info", "Info/App"}:
            raise ValueError("Unsafe GSP identity GET; use HELLO, which supplies app identity")
        async with self.lock:
            if reference is None:
                self.reference += 1
                reference = self.reference
            if reference > 250:
                raise ValueError("GSP reference budget exhausted")
            future = asyncio.get_running_loop().create_future()
            self.responses[reference] = future
            try:
                packet = bytes([code, reference]) + path.encode()
                if self.trace:
                    self.trace.emit("command", source="gsp", raw=packet, resource=path)
                await self.client.write_gatt_char(COMMAND, packet, response=True)
                payload = await asyncio.wait_for(future, 5)
            except asyncio.TimeoutError as error:
                if self.trace:
                    self.trace.emit("command_timeout", source="gsp", code=code, resource=path,
                                    reference=reference, outcome="unknown")
                raise RuntimeError(f"GSP command {code} {path}: reply timed out; device outcome unknown") from error
            finally:
                self.responses.pop(reference, None)
            if code != 0:
                if len(payload) < 2:
                    raise ValueError("Missing GSP status")
                status = int.from_bytes(payload[:2], "little")
                if status != 200:
                    raise GspStatusError(status, code, path)
                payload = payload[2:]
            if code == 4:
                self.capabilities[path] = payload.hex()
            return reference, payload


async def prepare(link: GspLink, ecg_rate: int | str, motion_rate: int | str | None,
                  motion_channels: tuple[str, ...] = ("acc", "gyro", "magn")) -> tuple[dict, dict, list]:
    _, raw = await link.command(0)
    identity = hello(raw)
    _, raw = await link.command(4, "/Meas/ECG/Info")
    # Current GSP omits CurrentSampleRate; older schemas include its uint16.
    try:
        available, end = rates(raw)
    except ValueError:
        available, end = rates(raw, 2)
    ecg_rate = max(available) if ecg_rate == "max" else ecg_rate
    if ecg_rate not in available or len(raw) < end + 2:
        raise ValueError(f"Requested ECG {ecg_rate} Hz unavailable; advertised {available}")
    count = int.from_bytes(raw[end:end + 2], "little")
    if not 1 <= count <= 4096:
        raise ValueError("Invalid advertised ECG ArraySize")
    streams = {"ecg": Stream(ecg_rate, "int32le", "ADC counts")}
    subscriptions = [(f"/Meas/ECG/{ecg_rate}", ("ecg",), count)]
    unavailable, common, channels = {}, None, []
    if motion_rate is not None:
        for key, resource, unit in [("acc", "Acc", "m/s^2"), ("gyro", "Gyro", "degrees/s"), ("magn", "Magn", "uT")]:
            if key not in motion_channels:
                continue
            try:
                _, raw = await link.command(4, f"/Meas/{resource}/Info")
            except GspStatusError as error:
                if error.status != 404:
                    raise
                unavailable[key] = "Sensor returned 404"
                continue
            advertised, _ = rates(raw)
            common = set(advertised) if common is None else common.intersection(advertised)
            channels.append((key, unit))
        if not channels or not common:
            raise ValueError("No common advertised motion rate")
        if len(channels) > 1:
            _, raw = await link.command(4, "/Meas/IMU/Info")
            imu_rates, _ = rates(raw)
            common.intersection_update(imu_rates)
        chosen = max(common) if motion_rate == "max" and common else motion_rate
        if chosen not in common:
            raise ValueError(f"Requested motion {motion_rate} Hz unavailable; common {sorted(common)}")
        keys = tuple(key for key, _ in channels)
        resource = {("acc",): "Acc", ("gyro",): "Gyro", ("magn",): "Magn",
                    ("acc", "gyro"): "IMU6", ("acc", "magn"): "IMU6m",
                    ("acc", "gyro", "magn"): "IMU9"}.get(keys)
        if resource is None:
            raise ValueError(f"Unsupported combined motion shape {keys}")
        streams.update({key: Stream(chosen, "float32le", unit, 3) for key, unit in channels})
        # Native motion arrays: 1/2/4 vectors at 13/26/52 Hz, then 8.
        subscriptions.append((f"/Meas/{resource}/{chosen}", keys, {13: 1, 26: 2, 52: 4}.get(chosen, 8)))
    identity.update(capabilities=link.capabilities, unavailable=unavailable,
                    wire_profile="GSP native arrays; rate-dependent motion batch size; ECG ArraySize from Info")
    return identity, streams, subscriptions
