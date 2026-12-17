"""Immutable native measurements; receipt clocks never stand in for device time."""

from dataclasses import dataclass
import time


@dataclass(frozen=True)
class Stream:
    rate: int
    encoding: str
    units: str
    axes: int = 1

    def __post_init__(self) -> None:
        if (type(self.rate) is not int or not 1 <= self.rate <= 65535
                or self.encoding not in WIDTHS or self.axes not in (1, 3) or not self.units):
            raise ValueError("Invalid native stream settings")


WIDTHS = {"int8": 1, "int16le": 2, "int24le": 3, "int32le": 4, "float32le": 4}


@dataclass(frozen=True)
class Batch:
    stream: str
    data: bytes
    count: int
    device_timestamp: int
    timestamp_provenance: str
    monotonic_ns: int
    utc_ns: int
    protocol: bytes = b""

    @classmethod
    def received(cls, stream: str, data: bytes, count: int, timestamp: int,
                 provenance: str, protocol: bytes = b"") -> "Batch":
        return cls(stream, bytes(data), count, timestamp, provenance,
                   time.monotonic_ns(), time.time_ns(), bytes(protocol))

    def validate(self, streams: dict[str, Stream]) -> None:
        spec = streams[self.stream]
        if (type(self.data) is not bytes or type(self.protocol) is not bytes
                or type(self.count) is not int or not 1 <= self.count <= 4096
                or len(self.data) != self.count * spec.axes * WIDTHS[spec.encoding]
                or len(self.data) > 65536 or len(self.protocol) > 65536
                or type(self.device_timestamp) is not int or not 0 <= self.device_timestamp < 2**64
                or type(self.monotonic_ns) is not int or type(self.utc_ns) is not int
                or not 0 < len(self.timestamp_provenance) <= 256):
            raise ValueError("Invalid native batch")
