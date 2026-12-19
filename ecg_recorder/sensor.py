"""Discovery, verified identity, capabilities and subscription lifetime."""

import asyncio
from pathlib import Path
import time
from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

from .model import Stream
from . import movesense, polar
from .settings import read_settings, save_settings
from .store import atomic_json


def family(name: str) -> str | None:
    if name.startswith("Movesense"):
        return "movesense"
    if name.startswith("Polar H10"):
        return "polar"
    return None


async def discover(seconds: float = 5, *, include_devices: bool = False) -> list[dict]:
    devices = await BleakScanner.discover(timeout=seconds)
    return [{"address": device.address, "name": device.name, "family": family(device.name or ""),
             **({"device": device} if include_devices else {})}
            for device in devices if family(device.name or "")]


class BleSource:
    provenance = "PHYSICAL"

    def __init__(self, selection: str | None = None, *, sensor_family: str | None = None,
                 ecg_rate: int | str | None = None, motion_rate: int | str | None = "default",
                 settings_path: Path | None = None, remember: bool = True,
                 motion_channels: tuple[str, ...] = ("acc", "gyro", "magn"),
                 evidence_folder: Path | None = None, scan_seconds: float = 5):
        saved = read_settings(settings_path).get("sensor", {}) if settings_path else {}
        if not isinstance(saved, dict):
            saved = {}
        self.requested_family, self.requested_ecg_rate = sensor_family, ecg_rate
        remembered_family = saved.get("family")
        sensor_family = sensor_family or (remembered_family if remembered_family in ("movesense", "polar") else "movesense")
        if sensor_family not in {"movesense", "polar"}:
            raise ValueError("Unknown sensor family")
        self.selection, self.sensor_family = selection, sensor_family
        self.ecg_rate = ecg_rate if ecg_rate is not None else 512 if sensor_family == "movesense" else 130
        self.requested_motion_rate = motion_rate
        self.motion_rate = (52 if sensor_family == "movesense" else 25) if motion_rate == "default" else motion_rate
        self.settings_path, self.remember = settings_path, remember
        if not motion_channels or not set(motion_channels) <= {"acc", "gyro", "magn"}:
            raise ValueError("Invalid motion channel selection")
        self.motion_channels = motion_channels
        self.evidence_folder = evidence_folder
        self.scan_seconds, self._device = scan_seconds, None
        self.last_wire_fixture: list[dict] = []
        self.trace = None
        self.label = selection or sensor_family
        self.streams = {"ecg": Stream(512 if self.ecg_rate == "max" else self.ecg_rate, "int32le" if sensor_family == "movesense" else "int24le",
                                       "ADC counts" if sensor_family == "movesense" else "uV")}
        self.identity = {}
        self.pinned = None
        self.address = None
        self._used_cached = False

    async def _locate(self) -> tuple[str, str | None]:
        if self.address:
            return self.address, self.pinned
        saved = read_settings(self.settings_path).get("sensor", {}) if self.settings_path else {}
        if not isinstance(saved, dict):
            saved = {}
        if (not self.selection and not self._used_cached and saved.get("family") == self.sensor_family
                and saved.get("address") and saved.get("serial")):
            self._used_cached = True
            return saved["address"], saved["serial"]
        devices = await discover(self.scan_seconds, include_devices=True)
        for device in devices:
            if (device["family"] != self.sensor_family
                    and (self.requested_family is not None or not self.selection)):
                continue
            if self.pinned and not device["name"].endswith(self.pinned):
                continue
            if self.selection and self.selection not in {device["address"], device["name"], device["name"].split()[-1]}:
                continue
            if self.selection and self.requested_family is None:
                self.sensor_family = device["family"]
                if self.requested_ecg_rate is None:
                    self.ecg_rate = 512 if self.sensor_family == "movesense" else 130
                if self.requested_motion_rate == "default":
                    self.motion_rate = 52 if self.sensor_family == "movesense" else 25
            self._device = device.get("device")
            return device["address"], self.pinned or device["name"].split()[-1]
        raise ConnectionError("Selected compatible sensor not found")

    async def run(self, emit, ready) -> None:
        disconnected = asyncio.Event()
        try:
            address, expected = await self._locate()
            target = self._device if self._device is not None and self._device.address == address else address
            async with BleakClient(target, disconnected_callback=lambda _: disconnected.set(), timeout=10) as client:
                # Bleak can report a failed internal connect attempt before succeeding.
                disconnected.clear()
                if not client.is_connected:
                    raise ConnectionError("Bluetooth link disconnected during connection")
                if self.sensor_family == "movesense":
                    link = movesense.GspLink(client, emit, trace=self.trace,
                                             capture_fixture=self.evidence_folder is not None)
                    if self.evidence_folder:
                        self.evidence_folder.mkdir(parents=True, exist_ok=True)
                        descriptor = next(d for d in client.services.get_characteristic(movesense.NOTIFY).descriptors
                                          if d.uuid.startswith("00002902"))
                        before = bytes(await client.read_gatt_descriptor(descriptor.handle)).hex()
                        snapshot = self.evidence_folder / f"notifications-before-{time.time_ns()}.json"
                        await asyncio.to_thread(atomic_json, snapshot, {"address": address,
                            "cccd_handle": descriptor.handle, "original": before, "planned": "0100"})
                        print(f"Saved {snapshot}: notifications {before} -> 0100", flush=True)
                    await client.start_notify(movesense.NOTIFY, link.notify)
                    identity, streams, subscriptions = await movesense.prepare(link, self.ecg_rate, self.motion_rate,
                                                                              self.motion_channels)
                else:
                    link = polar.PmdLink(client, emit, trace=self.trace)
                    if self.evidence_folder:
                        self.evidence_folder.mkdir(parents=True, exist_ok=True)
                        original = {}
                        for uuid in (polar.CONTROL, polar.DATA):
                            descriptor = next(d for d in client.services.get_characteristic(uuid).descriptors
                                              if d.uuid.startswith("00002902"))
                            original[uuid] = {"handle": descriptor.handle,
                                "value_hex": bytes(await client.read_gatt_descriptor(descriptor.handle)).hex()}
                        snapshot = self.evidence_folder / f"polar-notifications-before-{time.time_ns()}.json"
                        await asyncio.to_thread(atomic_json, snapshot, {"address": address,
                            "original": original, "planned": {polar.CONTROL: "notify/indicate", polar.DATA: "notify"}})
                        print(f"Saved {snapshot}; will enable Polar control/data notifications", flush=True)
                    await client.start_notify(polar.CONTROL, link.control)
                    capabilities, subscriptions = await link.prepare(self.ecg_rate, self.motion_rate)
                    streams = link.streams
                    async def read(uuid: str) -> str:
                        return bytes(await client.read_gatt_char(f"0000{uuid}-0000-1000-8000-00805f9b34fb")).decode().strip("\0")
                    identity = {"family": "polar", "serial": await read("2a25"), "model": await read("2a24"),
                                "firmware": await read("2a26"), "capabilities": capabilities,
                                "unavailable": {"gyro": "H10 PMD has no gyroscope", "magn": "H10 PMD has no magnetometer"}}
                    if self.evidence_folder:
                        # Do not stop or replace a measurement owned by another connection.
                        status = await link.command(5, None)
                        snapshot = self.evidence_folder / f"polar-sensor-before-{time.time_ns()}.json"
                        plan = [{"start_hex": (bytes([2, kind]) + payload).hex(),
                                 "stop_hex": bytes([3, kind]).hex()} for kind, payload in subscriptions]
                        await asyncio.to_thread(atomic_json, snapshot, {"identity": identity,
                            "original_measurement_status_hex": status.hex(), "planned_commands": plan})
                        if any((value & 0x3f) in {kind for kind, _ in subscriptions} and value & 0xc0 for value in status):
                            raise ValueError("Requested Polar measurement is already active; refusing to replace it")
                        print(f"Saved {snapshot}; will start requested Polar measurements", flush=True)
                if expected and identity["serial"] != expected:
                    if not self.pinned and not self.selection:
                        self.address = None
                        raise ConnectionError("Stale cached identity; rediscovering verified sensor")
                    raise ValueError("Connected sensor identity differs from selected/saved identity")
                if self.pinned and identity["serial"] != self.pinned:
                    self.address = None
                    raise ConnectionError("Stale address; rediscovering the pinned sensor")
                self.identity, self.streams = identity, streams
                self.pinned, self.address = identity["serial"], address
                if self.sensor_family == "movesense" and self.evidence_folder:
                    for resource in ["ECG"] + (["Acc"] if "acc" in streams else []):
                        await link.command(4, f"/Meas/{resource}/Config")
                    plan = [{"path": path, "reference": link.reference + index + 1,
                             "subscribe_hex": (bytes([1, link.reference + index + 1]) + path.encode()).hex(),
                             "unsubscribe_hex": bytes([2, link.reference + index + 1]).hex()}
                            for index, (path, _, _) in enumerate(subscriptions)]
                    snapshot = self.evidence_folder / f"sensor-before-{time.time_ns()}.json"
                    await asyncio.to_thread(atomic_json, snapshot, {"identity": identity,
                        "original_responses": dict(link.capabilities), "connection_owned_subscriptions": [],
                        "planned_subscriptions": plan})
                    print(f"Saved {snapshot}; will subscribe: {[item['path'] for item in plan]}", flush=True)
                if self.settings_path and self.remember:
                    await asyncio.to_thread(save_settings, self.settings_path, sensor={
                        "serial": self.pinned, "family": self.sensor_family, "address": address})
                await ready()
                self.last_wire_fixture = link.wire_fixture if self.sensor_family == "movesense" else []
                started: list[int] = []
                lost = None
                try:
                    if self.sensor_family == "movesense":
                        for path, channels, count in subscriptions:
                            reference = link.reference + 1
                            link.frames.profiles[reference] = (channels, count)
                            await link.command(1, path)
                    else:
                        await client.start_notify(polar.DATA, link.notify)
                        for kind, payload in subscriptions:
                            await link.command(2, kind, payload)
                            started.append(kind)
                    lost = asyncio.create_task(disconnected.wait())
                    done, _ = await asyncio.wait([lost, link.failure], return_when=asyncio.FIRST_COMPLETED)
                    if link.failure in done:
                        raise link.failure.result()
                    raise ConnectionError("Bluetooth link disconnected")
                finally:
                    if lost is not None:
                        lost.cancel()
                        await asyncio.gather(lost, return_exceptions=True)
                    if self.sensor_family == "polar" and started and client.is_connected:
                        try:
                            # Leave time for disconnect within the recorder's 5 s cleanup budget.
                            async with asyncio.timeout(4):
                                for kind in reversed(started):
                                    await link.command(3, kind)
                        except (BleakError, OSError, asyncio.TimeoutError, ValueError) as error:
                            raise RuntimeError(f"Polar stream cleanup failed: {error}") from error
                    # The connection context also disposes partially started subscriptions.
        except (BleakError, OSError, asyncio.TimeoutError) as error:
            self.address = None  # Rediscovery is still pinned to the same serial.
            self._device = None
            raise ConnectionError(str(error)) from error
