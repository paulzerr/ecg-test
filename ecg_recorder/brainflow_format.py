"""Lossless native words and batch timing inside BrainFlow's text recordings."""

from collections import Counter
from contextlib import nullcontext
import hashlib
import json
import math
from pathlib import Path
import struct

from .model import Batch, Stream
from .store import session_lock

BOARD_ID = 1001
POLAR_BOARD_ID = 1002
PRESETS = {"ecg": 0, "acc": 1}
COLUMNS = ["sample_index", "value_x", "value_y", "value_z", "raw_x", "raw_y", "raw_z",
           "device_ms", "batch_offset", "batch_count", "batch_index", "generation", "gsp_reference",
           "monotonic_low32", "monotonic_high32", "utc_low32", "utc_high32",
           "receipt_unix_seconds", "marker"]

POLAR_COLUMNS = COLUMNS[:19] + ["device_ns_high32", "pmd_header0", "pmd_header1", "pmd_header2"]
POLAR_COLUMNS[7], POLAR_COLUMNS[12] = "device_ns_low32", "pmd_frame_type"


def is_polar(batch: Batch) -> bool:
    return batch.timestamp_provenance == "polar_epoch2000_ns_batch_last_anchor_untrusted"


def fingerprint(batch: Batch, sample_index: int, batch_index: int, generation: int) -> bytes:
    if is_polar(batch):
        return struct.pack("<QQIQIQQ", sample_index, batch_index, generation,
                           batch.device_timestamp, batch.count, batch.monotonic_ns, batch.utc_ns) + batch.protocol + batch.data
    return struct.pack("<QQIIIIQQ", sample_index, batch_index, generation,
                       batch.device_timestamp, batch.count, batch.protocol[0],
                       batch.monotonic_ns, batch.utc_ns) + batch.data


def encode_batch(batch: Batch, sample_index: int, batch_index: int, generation: int) -> bytes:
    polar = is_polar(batch)
    if (batch.stream not in PRESETS or not 1 <= generation < 2**32
            or not 0 <= sample_index < 2**53 - batch.count or not 0 <= batch_index < 2**53):
        raise ValueError("Invalid BrainFlow batch contract")
    if polar:
        kind, frame = (0, 0) if batch.stream == "ecg" else (2, 1)
        if batch.protocol != bytes([kind]) + struct.pack("<Q", batch.device_timestamp) + bytes([frame]):
            raise ValueError("Invalid Polar PMD batch contract")
        width = 3 if kind == 0 else 2
        raw = [int.from_bytes(batch.data[i:i+width], "little") for i in range(0,len(batch.data),width)]
        values = [int.from_bytes(batch.data[i:i+width], "little", signed=True) for i in range(0,len(batch.data),width)]
        extra = [batch.device_timestamp >> 32, *struct.unpack("<III", batch.protocol + b"\0\0")]
        reference, anchor = frame, batch.device_timestamp & 0xffffffff
    else:
        if (len(batch.protocol) != 5 or batch.protocol[1:] != struct.pack("<I", batch.device_timestamp)
                or batch.timestamp_provenance != "movesense_uptime_ms_batch_first_anchor"
                or not 1 <= batch.protocol[0] <= 250):
            raise ValueError("Invalid Movesense BrainFlow batch contract")
        axes = 1 if batch.stream == "ecg" else 3
        raw = struct.unpack(f"<{batch.count * axes}I", batch.data)
        values = struct.unpack(f"<{batch.count * axes}{'i' if axes == 1 else 'f'}", batch.data)
        extra, reference, anchor = [], batch.protocol[0], batch.device_timestamp
    axes = 1 if batch.stream == "ecg" else 3
    rows = []
    for offset in range(batch.count):
        start = offset * axes
        signal = list(values[start:start + axes]) + [0] * (3 - axes)
        words = list(raw[start:start + axes]) + [0] * (3 - axes)
        rows.extend([sample_index + offset, *signal, *words, anchor,
                     offset, batch.count, batch_index, generation, reference,
                     batch.monotonic_ns & 0xffffffff, batch.monotonic_ns >> 32,
                     batch.utc_ns & 0xffffffff, batch.utc_ns >> 32, batch.utc_ns / 1e9, 0, *extra])
    return struct.pack("<II", PRESETS[batch.stream], batch.count) + struct.pack(f"<{len(rows)}d", *rows)


def parse_row(line: str) -> list[float]:
    if not line.endswith("\n"):
        raise ValueError("Partial final file row")
    row = [float(value) for value in line.split()]
    if len(row) not in (len(COLUMNS), len(POLAR_COLUMNS)) or not all(math.isfinite(value) for i, value in enumerate(row)
                                         if i not in (1, 2, 3)):
        raise ValueError("Invalid BrainFlow file row")
    for index in [0, *range(4, 17), *range(19, len(row))]:
        if not 0 <= row[index] < 2**53 or int(row[index]) != row[index]:
            raise ValueError(f"Invalid integer column {index}")
    for index in [4, 5, 6, 7, 13, 14, 15, 16, *range(19,len(row))]:
        if row[index] >= 2**32:
            raise ValueError(f"Out-of-range column {index}")
    return row


def file_batches(path: Path, stream: str, family: str = "movesense"):
    """Stream the file; reconstruct original batch bytes without loading it into RAM."""
    axes = 1 if stream == "ecg" else 3
    polar = family == "polar"
    width = (3 if stream == "ecg" else 2) if polar else 4
    with path.open() as file:
        expected_index = expected_batch = 0
        previous_generation = 0
        while line := file.readline():
            first = parse_row(line)
            if len(first) != (23 if polar else 19):
                raise ValueError("Incorrect device column count")
            count, generation = int(first[9]), int(first[11])
            if not 1 <= count <= 4096 or not previous_generation <= generation < 2**32 or generation < 1:
                raise ValueError("Invalid batch count/generation")
            if (first[0] != expected_index or first[10] != expected_batch
                    or (not polar and not 1 <= first[12] <= 250)):
                raise ValueError("Sample/batch sequence or GSP reference mismatch")
            raw = bytearray()
            for offset in range(count):
                row = first if offset == 0 else parse_row(file.readline())
                if (row[0] != expected_index + offset or row[8] != offset
                        or len(row) != len(first) or row[7] != first[7] or row[9:] != first[9:]):
                    raise ValueError("Inconsistent batch metadata/order")
                words = [int(value) for value in row[4:4 + axes]]
                payload = b"".join(word.to_bytes(width,"little") for word in words)
                values = ([int.from_bytes(payload[i:i+width],"little",signed=True) for i in range(0,len(payload),width)]
                          if polar else struct.unpack(f"<{axes}{'i' if axes == 1 else 'f'}", payload))
                if not all(row[1 + axis] == value or (math.isnan(row[1 + axis]) and math.isnan(value))
                           or (math.isfinite(value) and abs(row[1 + axis] - value) <= 0.000000501)
                           for axis, value in enumerate(values)):
                    raise ValueError("Signal column differs from original native word")
                if axes == 1 and (row[2:4] != [0, 0] or row[5:7] != [0, 0]):
                    raise ValueError("Unexpected unused ECG columns")
                raw.extend(payload)
            anchor = int(first[7]) | (int(first[19]) << 32 if polar else 0)
            mono = int(first[13]) | int(first[14]) << 32
            utc = int(first[15]) | int(first[16]) << 32
            if abs(first[17] - utc / 1e9) > 0.000001:
                raise ValueError("Receipt timestamp differs from original clock words")
            if polar:
                protocol = struct.pack("<III", *map(int, first[20:23]))
                kind, frame = (0,0) if stream == "ecg" else (2,1)
                if (protocol[10:] != b"\0\0" or protocol[:10] != bytes([kind]) + struct.pack("<Q", anchor) + bytes([frame])
                        or first[12] != frame):
                    raise ValueError("PMD header differs from original timestamp/encoding")
                protocol, provenance = protocol[:10], "polar_epoch2000_ns_batch_last_anchor_untrusted"
            else:
                protocol, provenance = bytes([int(first[12])]) + struct.pack("<I", anchor), "movesense_uptime_ms_batch_first_anchor"
            batch = Batch(stream, bytes(raw), count, anchor, provenance, mono, utc, protocol)
            yield batch, expected_index, expected_batch, generation
            expected_index += count
            expected_batch += 1
            previous_generation = generation


def visible_boundary(path: Path) -> dict | None:
    """Last complete row only, for cheap live freshness checks (not durability)."""
    if not path.exists():
        return None
    with path.open("rb") as file:
        file.seek(0, 2)
        length = file.tell()
        start = max(0, length - 16384)
        file.seek(start)
        lines = file.read().split(b"\n")
    for line in reversed(lines[1 if start else 0:-1]):
        if line:
            row = parse_row(line.decode() + "\n")
            return {"sample_index": int(row[0]), "generation": int(row[11]),
                    "monotonic_ns": int(row[13]) | int(row[14]) << 32}
    return None


def check_brainflow_session(path: Path) -> dict:
    with nullcontext() if Path(path).is_file() else session_lock(Path(path)):
        return _check_brainflow_session(Path(path))


def _check_brainflow_session(path: Path) -> dict:
    """Compare saved native bytes AND metadata with independent driver hashes/totals."""
    path = Path(path)
    prefix = ""
    if path.is_file():
        report = json.loads(path.read_text())
        if report.get("format") != "ecg-home-session-1":raise ValueError("Unknown recording JSON format")
        name = report["name"]
        if not name or Path(name).name != name:raise ValueError("Invalid recording basename")
        prefix = name + "_"
        metadata, completion = report["metadata"], report.get("completion")
        path = path.parent
    else:
        metadata = json.loads((path / "metadata.json").read_text())
        completion = json.loads((path / "completion.json").read_text()) if (path / "completion.json").exists() else None
    family = metadata.get("sensor_family", "movesense")
    clock_to_ms = 1e-6 if family == "polar" else 1
    streams = {}
    for key, settings in metadata["streams"].items():
        samples = batches = 0
        digest = hashlib.sha256()
        events = Counter(dict.fromkeys(("segments", "device_clock_wraps", "device_anchor_irregularities",
            "host_monotonic_reversals", "host_wall_clock_steps_over_5ms", "clock_comparisons",
            "clock_or_delivery_disagreements"), 0))
        clock_window, clock_examples = None, []
        max_clock_difference_ms = 0.0
        previous = first = last = None
        delta_min = delta_max = None
        max_residual = 0.0
        max_phase_error = segment_elapsed_ms = 0.0
        segment_clock_valid = True
        nonfinite = 0
        segment_rates = []
        error = None
        try:
            for batch, index, number, generation in file_batches(path / f"{prefix}{key}.tsv", key, family):
                batch.validate({key: Stream(**settings)})
                digest.update(fingerprint(batch, index, number, generation))
                if settings["encoding"] == "float32le":
                    nonfinite += sum(not math.isfinite(value) for value in
                                     struct.unpack(f"<{batch.count * 3}f", batch.data))
                current = (batch, index, generation)
                if previous is not None and previous[2] == generation:
                    old = previous[0]
                    delta = batch.device_timestamp - old.device_timestamp
                    if family == "movesense" and old.device_timestamp > 0xf0000000 and batch.device_timestamp < 0x0fffffff:
                        delta += 2**32
                        events["device_clock_wraps"] += 1
                    delta *= clock_to_ms
                    segment_elapsed_ms += delta
                    segment_clock_valid &= delta > 0
                    max_phase_error = max(max_phase_error, abs(segment_elapsed_ms -
                        (index - first[1] + (batch.count - first[0].count if family == "polar" else 0)) * 1000 / settings["rate"]))
                    expected = (batch.count if family == "polar" else old.count) * 1000 / settings["rate"]
                    delta_min = delta if delta_min is None else min(delta_min, delta)
                    delta_max = delta if delta_max is None else max(delta_max, delta)
                    max_residual = max(max_residual, abs(delta - expected))
                    if delta <= 0 or abs(delta - expected) > max(2, expected * .2):
                        events["device_anchor_irregularities"] += 1
                    if batch.monotonic_ns < old.monotonic_ns:
                        events["host_monotonic_reversals"] += 1
                    if abs((batch.utc_ns - old.utc_ns) - (batch.monotonic_ns - old.monotonic_ns)) > 5_000_000:
                        events["host_wall_clock_steps_over_5ms"] += 1
                else:
                    if first and last and segment_clock_valid and segment_elapsed_ms > 0:
                        segment_rates.append((last[1] - first[1] + (last[0].count - first[0].count if family == "polar" else 0)) * 1000 / segment_elapsed_ms)
                    first = current
                    segment_elapsed_ms, segment_clock_valid = 0.0, True
                    events["segments"] += 1
                previous = last = current
                # Same 10-second host/device elapsed-clock check as the native
                # recorder. It flags clock/delivery disagreement, not proven loss.
                if metadata.get("provenance") == "PHYSICAL":
                    if (clock_window is None or clock_window[2] != generation
                            or batch.device_timestamp <= clock_window[0].device_timestamp
                            or batch.monotonic_ns <= clock_window[0].monotonic_ns):
                        clock_window = current
                    elif batch.monotonic_ns - clock_window[0].monotonic_ns >= 10_000_000_000:
                        host_ms = (batch.monotonic_ns - clock_window[0].monotonic_ns) / 1e6
                        device_ms = (batch.device_timestamp - clock_window[0].device_timestamp) * clock_to_ms
                        difference = device_ms - host_ms
                        events["clock_comparisons"] += 1
                        max_clock_difference_ms = max(max_clock_difference_ms, abs(difference))
                        if abs(difference) > max(500, host_ms * .02):
                            events["clock_or_delivery_disagreements"] += 1
                            if len(clock_examples) < 100:
                                clock_examples.append({"sample_index": index, "generation": generation,
                                    "host_ms": host_ms, "device_ms": device_ms, "difference_ms": difference})
                        clock_window = current
                samples += batch.count
                batches += 1
        except (OSError, ValueError, KeyError, OverflowError, struct.error) as failure:
            error = str(failure)
        if first and last and segment_clock_valid and segment_elapsed_ms > 0:
            segment_rates.append((last[1] - first[1] + (last[0].count - first[0].count if family == "polar" else 0)) * 1000 / segment_elapsed_ms)
        expected = completion.get("accepted", {}).get(key) if completion else None
        observed = {"samples": samples, "batches": batches, "sha256": digest.hexdigest()}
        equal = completion is not None and observed == expected and not error
        native = (completion.get("native") or {}) if completion else {}
        native_count = native.get("samples", [None, None])[PRESETS[key]]
        native_batches = native.get("batches", [None, None])[PRESETS[key]]
        received = completion.get("received", {}).get(key, 0) if completion else None
        rejected = completion.get("rejected", {}).get(key, 0) if completion else None
        forwarded = completion.get("forwarded", {}).get(key, 0) if completion else None
        cancelled_before_acquisition = (completion is not None and completion.get("state") == "cancelled"
                                       and completion.get("acquisition_started") is False and samples == 0
                                       and batches == 0 and equal)
        reconciled = (equal and ((native_count == samples and native_batches == batches)
                                or cancelled_before_acquisition)
                      and received == samples and forwarded == samples and rejected == 0)
        streams[key] = {**observed, "file_integrity": "FAIL" if error else "PASS",
                        "driver_to_file": ("PASS" if reconciled else "FAIL") if completion else "UNKNOWN",
                        "expected": expected, "native_samples": native_count, "native_batches": native_batches,
                        "error": error, "nonfinite_scalar_values": nonfinite,
                        "timing": {**events, "batch_delta_ms_min": delta_min, "batch_delta_ms_max": delta_max,
                                   "max_nominal_batch_residual_ms": max_residual,
                                   "max_nominal_cumulative_phase_error_ms": max_phase_error,
                                   "segment_observed_rates_hz": segment_rates,
                                   "max_host_device_window_difference_ms": max_clock_difference_ms,
                                   "clock_disagreement_examples": clock_examples},
                        "upstream_sample_loss": "UNKNOWN"}
    passed = bool(streams) and all(value["driver_to_file"] == "PASS" and value["samples"] > 0
                                   for value in streams.values())
    no_data = (completion is not None and completion.get("state") == "cancelled" and bool(streams)
               and all(v["driver_to_file"] == "PASS" and v["samples"] == 0 for v in streams.values()))
    return {"file_integrity": "PASS" if all(v["file_integrity"] == "PASS" for v in streams.values()) else "FAIL",
            "driver_to_file": "UNKNOWN" if completion is None else "PASS" if passed else "NO_DATA" if no_data else "FAIL",
            "completion": "UNKNOWN" if completion is None else completion["state"],
            "error": None if completion is None else completion["error"], "streams": streams,
            "upstream_sample_loss": "UNKNOWN", "durability": "No periodic fsync guarantee from stock BrainFlow writer"}
