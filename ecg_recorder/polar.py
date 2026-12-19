"""Direct Polar H10 PMD framing, without SDK-derived sample timestamps."""

import asyncio
import struct
from .model import Batch, Stream

CONTROL = "fb005c81-02e7-f387-1cad-8acd2d8df0c8"
DATA = "fb005c82-02e7-f387-1cad-8acd2d8df0c8"


def decode(packet: bytes, streams: dict[str, Stream]) -> Batch:
    if len(packet) < 11 or packet[0] not in (0, 2):
        raise ValueError("Short/unknown PMD frame")
    kind, frame = packet[0], packet[9]
    key = "ecg" if kind == 0 else "acc"
    if key not in streams:
        raise ValueError("Unrequested PMD stream")
    if (kind == 0 and frame != 0) or (kind == 2 and frame not in (0, 1, 2)):
        raise ValueError(f"Unsupported PMD frame encoding {frame}; compressed data is not guessed")
    width = 3 if kind == 0 else frame + 1
    stride = width * (1 if kind == 0 else 3)
    body = packet[10:]
    if len(body) % stride:
        raise ValueError("Truncated PMD samples")
    expected = "int24le" if kind == 0 else {1: "int8", 2: "int16le", 3: "int24le"}[width]
    if streams[key].encoding != expected:
        raise ValueError("PMD encoding changed from selected settings")
    return Batch.received(key, body, len(body) // stride, int.from_bytes(packet[1:9], "little"),
                          "polar_epoch2000_ns_batch_last_anchor_untrusted", packet[:10])


def settings(payload: bytes) -> dict[int, list[int]]:
    result, offset = {}, 0
    while offset < len(payload):
        if offset + 2 > len(payload):
            raise ValueError("Truncated PMD setting")
        key, count = payload[offset:offset + 2]
        offset += 2
        width = 1 if key == 4 else 2
        if key not in (0, 1, 2, 4) or count == 0 or offset + count * width > len(payload):
            raise ValueError("Unknown/truncated PMD setting layout")
        if key in result:
            raise ValueError("Repeated PMD setting")
        result[key] = list(struct.unpack_from(f"<{count}{'B' if width == 1 else 'H'}", payload, offset))
        offset += count * width
    return result


class PmdLink:
    def __init__(self, client, emit, *, trace=None):
        self.client, self.emit = client, emit
        self.trace = trace
        self.pending = None
        self.lock = asyncio.Lock()
        self.failure = asyncio.get_running_loop().create_future()
        self.streams = {}
        self.parameters = bytearray()

    def control(self, sender, raw: bytearray) -> None:
        packet = bytes(raw)
        if self.trace:
            self.trace.emit("control_response", source="pmd", raw=packet)
        requested = ({0} if "ecg" in self.streams else set()) | ({2} if "acc" in self.streams else set())
        if packet[:1] == b"\x01" and any(kind in packet[1:] for kind in requested):
            if not self.failure.done():
                self.failure.set_result(ConnectionError("Polar ended a requested measurement"))
            return
        if self.pending and not self.pending[2].done():
            code, kind, future = self.pending
            if (len(packet) < 4 or packet[:2] != bytes([0xf0, code])
                    or (kind is not None and packet[2] != kind)):
                future.set_exception(ValueError("Unexpected PMD control response"))
            elif packet[3] != 0:
                future.set_exception(ValueError(f"PMD rejected command: {packet.hex()}"))
            else:
                self.parameters.extend(packet[5:])
                if len(self.parameters) > 65536:
                    future.set_exception(ValueError("PMD control reply exceeds limit"))
                elif len(packet) < 5 or not packet[4]:
                    future.set_result(bytes(self.parameters))

    def notify(self, sender, raw: bytearray) -> None:
        try:
            packet = bytes(raw)
            if self.trace:
                self.trace.emit("notification", source="pmd", raw=packet)
            self.emit(decode(packet, self.streams))
        except Exception as error:
            if not self.failure.done():
                self.failure.set_result(error)

    async def command(self, code: int, kind: int | None, payload: bytes = b"") -> bytes:
        async with self.lock:
            future = asyncio.get_running_loop().create_future()
            self.pending = (code, kind, future)
            self.parameters = bytearray()
            try:
                packet = bytes([code]) + (bytes([kind]) if kind is not None else b"") + payload
                if self.trace:
                    self.trace.emit("command", source="pmd", raw=packet)
                await self.client.write_gatt_char(CONTROL, packet, response=True)
                return await asyncio.wait_for(future, 5)
            finally:
                self.pending = None

    async def prepare(self, ecg_rate: int, motion_rate: int | str | None) -> tuple[dict, list]:
        feature = bytes(await self.client.read_gatt_char(CONTROL))
        if len(feature) < 2 or feature[0] != 15 or not feature[1] & 1:
            raise ValueError("Polar ECG PMD feature not reported")
        streams, commands, capabilities = {}, [], {"features": feature.hex()}
        for kind, requested in [(0, ecg_rate)] + ([(2, motion_rate)] if motion_rate is not None else []):
            if not feature[1] & (1 << kind):
                raise ValueError(f"Requested Polar PMD type {kind} unavailable")
            raw = await self.command(1, kind)
            offered = settings(raw)
            capabilities[str(kind)] = raw.hex()
            rate = max(offered[0]) if requested == "max" else requested
            resolution = 14 if kind == 0 else 16
            if rate not in offered[0] or resolution not in offered[1]:
                raise ValueError(f"Requested Polar rate/resolution unavailable: {offered}")
            chosen = {0: rate, 1: resolution}
            if kind == 2:
                chosen[2] = max(offered[2])
                if 4 in offered:
                    if 3 not in offered[4]:
                        raise ValueError("Polar ACC does not offer three channels")
                    chosen[4] = 3
            payload = b"".join(bytes([key, 1]) + int(value).to_bytes(1 if key == 4 else 2, "little")
                               for key, value in chosen.items())
            streams["ecg" if kind == 0 else "acc"] = Stream(rate, "int24le" if kind == 0 else "int16le",
                                                           "uV" if kind == 0 else "millig", 1 if kind == 0 else 3)
            commands.append((kind, payload))
        self.streams = streams
        return capabilities, commands
