"""Independent streaming reader. Does not import writer framing or counters."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import struct
import zipfile
import zlib

from .model import Batch, Stream


def records(file):
    if file.read(8) != b"ECGBAT1\n":
        raise ValueError("Invalid chunk magic")
    while raw := file.read(4):
        if len(raw) != 4:
            raise ValueError("Truncated record length")
        length = int.from_bytes(raw, "little")
        if not 12 <= length <= 140000:
            raise ValueError("Invalid record length")
        rest = file.read(length - 4)
        if len(rest) != length - 4:
            raise ValueError("Truncated record")
        body = raw + rest[:-4]
        if zlib.crc32(body) != int.from_bytes(rest[-4:], "little"):
            raise ValueError("CRC mismatch")
        size = int.from_bytes(rest[:4], "little")
        if not 2 <= size <= 8192 or size + 8 > len(body):
            raise ValueError("Invalid metadata length")
        header = json.loads(rest[4:4 + size])
        data_size, protocol_size = header["data_length"], header["protocol_length"]
        if data_size < 0 or protocol_size < 0 or 12 + size + data_size + protocol_size != length:
            raise ValueError("Inconsistent native lengths")
        payload = rest[4 + size:-4]
        batch = Batch(header["stream"], payload[:data_size], header["count"],
                      header["device_timestamp"], header["timestamp_provenance"],
                      header["monotonic_ns"], header["utc_ns"], payload[data_size:])
        yield header, batch, file.tell()


def check_session(path: Path, expected: dict | None = None) -> dict:
    counts, batches = Counter(), Counter()
    hashes: dict = {}
    issues, discontinuities = [], []
    prefixes, previous = {}, {}
    streams = {}
    total, discontinuity_count = 0, 0
    clock_windows, clock_warnings = {}, []
    clock_comparisons = clock_warning_count = 0
    try:
        metadata = json.loads((path / "metadata.json").read_text())
        streams = {key: Stream(**value) for key, value in metadata["streams"].items()}
        for chunk in sorted(path.glob("native-*.bin")):
            prefixes[chunk.name] = 0
            with chunk.open("rb") as file:
                for header, batch, offset in records(file):
                    batch.validate(streams)
                    if (header["sequence"] != total or header["sample_index"] != counts[batch.stream]
                            or header["session_id"] != metadata["session_id"]
                            or not isinstance(header["generation"], int) or header["generation"] < 1):
                        raise ValueError("Record ordering/session mismatch")
                    segment = f"{metadata['session_id']}:{header['generation']}"
                    if header.get("segment_id", segment) != segment:
                        raise ValueError("Record segment/generation mismatch")
                    if batch.stream in previous:
                        old, old_generation, old_mono, old_utc, old_count = previous[batch.stream]
                        units = 1_000_000 if "uptime_ms" in batch.timestamp_provenance else 1
                        delta = (batch.device_timestamp - old) * units
                        # The distance between last-sample anchors spans the new batch.
                        anchor_count = batch.count if "batch_last_anchor" in batch.timestamp_provenance else old_count
                        expected_delta = anchor_count * 1e9 / streams[batch.stream].rate
                        if delta <= 0 or abs(delta - expected_delta) > max(2e6, expected_delta * 0.2):
                            discontinuity_count += 1
                            if len(discontinuities) < 100:
                                discontinuities.append({"stream": batch.stream, "sequence": total,
                                                    "kind": "device_timestamp", "cause": "unknown",
                                                    "missing_samples": None})
                        if abs((batch.utc_ns - old_utc) - (batch.monotonic_ns - old_mono)) > 2e9:
                            discontinuity_count += 1
                            if len(discontinuities) < 100:
                                discontinuities.append({"sequence": total, "kind": "host_clock_change"})
                        if header["generation"] < old_generation:
                            raise ValueError("Connection generation regressed")
                    previous[batch.stream] = (batch.device_timestamp, header["generation"],
                                             batch.monotonic_ns, batch.utc_ns, batch.count)
                    # Receipt time is independent elapsed-delivery evidence, not
                    # proof of conversion time. A growing backlog can also disagree.
                    if metadata.get("provenance") == "PHYSICAL":
                        window = clock_windows.get(batch.stream)
                        units = 1_000_000 if "uptime_ms" in batch.timestamp_provenance else 1
                        if (window is None or window[0] != header["generation"]
                                or batch.device_timestamp <= window[1]
                                or batch.monotonic_ns <= window[2]):
                            clock_windows[batch.stream] = (header["generation"], batch.device_timestamp, batch.monotonic_ns)
                        elif batch.monotonic_ns - window[2] >= 10e9:
                            device_seconds = (batch.device_timestamp - window[1]) * units / 1e9
                            host_seconds = (batch.monotonic_ns - window[2]) / 1e9
                            clock_comparisons += 1
                            if abs(device_seconds - host_seconds) > max(.5, host_seconds * .02):
                                clock_warning_count += 1
                                if len(clock_warnings) < 100:
                                    clock_warnings.append({"stream": batch.stream, "sequence": total,
                                        "device_seconds": device_seconds, "host_seconds": host_seconds,
                                        "kind": "clock_or_delivery_disagreement", "cause": "unknown",
                                        "missing_samples": None})
                            clock_windows[batch.stream] = (header["generation"], batch.device_timestamp, batch.monotonic_ns)
                    counts[batch.stream] += batch.count
                    batches[batch.stream] += 1
                    hashes.setdefault(batch.stream, hashlib.sha256()).update(batch.data)
                    total += 1
                    prefixes[chunk.name] = offset
                if prefixes[chunk.name] == 0:
                    prefixes[chunk.name] = 8
        progress = json.loads((path / "progress.json").read_text())
        for name, boundary in progress["prefixes"].items():
            if name not in prefixes or boundary > prefixes[name]:
                issues.append("Committed boundary exceeds valid retained prefix")
        if (progress["counts"] != dict(counts) or progress["records"] != total
                or progress["batches"] != dict(batches) or progress["prefixes"] != prefixes):
            issues.append("Progress does not match retained data (possible crash)")
    except (OSError, ValueError, KeyError, TypeError, struct.error) as error:
        issues.append(str(error))
    digests = {key: value.hexdigest() for key, value in hashes.items()}
    acquisition = "UNKNOWN"
    reasons = []
    account_path = path / "accounting.json"
    if account_path.exists():
        try:
            account = json.loads(account_path.read_text())
            if (account.get("error") or any(account["rejected"].values())
                    or account["received"] != dict(counts) or account["accepted"] != dict(counts)):
                acquisition = "FAIL"
                reasons.append("Software failure, rejection or received/saved count mismatch")
            elif any(counts.get(key, 0) == 0 for key in streams):
                acquisition = "INCOMPLETE"
                reasons.append("An enabled stream has no samples")
            elif account.get("gaps") or discontinuities or clock_warning_count:
                acquisition = "UNKNOWN"
                reasons.append("Continuity/loss location is unknown")
            else:
                acquisition = "PASS" if account.get("provenance") == "SIMULATED" else "UNKNOWN"
                reasons.append("Host accounting reconciles; radio/device loss is not fully observable")
        except (OSError, ValueError, KeyError, TypeError) as error:
            reasons.append(f"Invalid accounting: {error}")
    if expected is not None:
        if (expected.get("counts") != dict(counts) or expected.get("sha256") != digests
                or expected.get("batches") != dict(batches)):
            acquisition = "FAIL"
            reasons.append("Independent known input differs from retained output")
    if issues:
        acquisition = "FAIL"
    completion = "INCOMPLETE"
    if (path / "completion.json").exists():
        try:
            saved = json.loads((path / "completion.json").read_text())
            completion = ("PASS" if not issues and saved["session_id"] == metadata["session_id"]
                          and saved["counts"] == dict(counts) and saved["records"] == total
                          and saved["state"] == "stopped" and not saved["error"] else "FAIL")
        except (OSError, ValueError, KeyError, TypeError):
            completion = "FAIL"
    delivery = "INCOMPLETE"
    if (path / "delivery.json").exists():
        try:
            receipt = json.loads((path / "delivery.json").read_text())
            target = path.parent / receipt["file"]
            with target.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            delivery = "PASS" if target.stat().st_size == receipt["length"] and digest == receipt["sha256"] else "FAIL"
        except (OSError, ValueError, KeyError):
            delivery = "FAIL"
    return {"file_integrity": "FAIL" if issues else "PASS", "acquisition_quality": acquisition,
            "recording_completion": completion, "delivery_completion": delivery,
            "counts": dict(counts), "batches": dict(batches),
            "sha256": digests, "valid_prefixes": prefixes, "records": total,
            "issues": issues, "reasons": reasons, "discontinuities": discontinuities,
            "discontinuity_count": discontinuity_count,
            "timing_consistency": ("SUSPECT" if discontinuity_count or clock_warning_count else
                                   "CONSISTENT" if clock_comparisons else "NOT_ASSESSED"),
            "clock_comparisons": clock_comparisons, "clock_warning_count": clock_warning_count,
            "clock_warnings": clock_warnings,
            "confirmed_device_loss": None, "unknown_missing_samples": None}


def check_bundle(path: Path) -> dict:
    issues = []
    native_issues, acquisition = [], "UNKNOWN"
    counts, batches, digests = Counter(), Counter(), {}
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise ValueError("Duplicate archive members")
            manifest = json.loads(archive.read("manifest.json"))
            if not manifest["complete"] or set(names) != set(manifest["files"]) | {"manifest.json"}:
                raise ValueError("Manifest membership mismatch")
            for name, spec in manifest["files"].items():
                digest, length = hashlib.sha256(), 0
                with archive.open(name) as file:
                    while block := file.read(65536):
                        length += len(block)
                        digest.update(block)
                if length != spec["length"] or digest.hexdigest() != spec["sha256"]:
                    issues.append(f"Hash/length mismatch: {name}")
            if "metadata.json" in names:
                try:
                    metadata = json.loads(archive.read("metadata.json"))
                    streams = {key: Stream(**value) for key, value in metadata["streams"].items()}
                    sequence = 0
                    for name in sorted(name for name in names if name.startswith("native-") and name.endswith(".bin")):
                        with archive.open(name) as file:
                            for header, batch, _ in records(file):
                                batch.validate(streams)
                                if (header["sequence"] != sequence or header["sample_index"] != counts[batch.stream]
                                        or header["session_id"] != metadata["session_id"]):
                                    raise ValueError("Native archive ordering/session mismatch")
                                sequence += 1
                                counts[batch.stream] += batch.count
                                batches[batch.stream] += 1
                                digests.setdefault(batch.stream, hashlib.sha256()).update(batch.data)
                    assessment = json.loads(archive.read("assessment.json"))
                    acquisition = assessment["acquisition_quality"]
                    if assessment["counts"] != dict(counts):
                        raise ValueError("Archive assessment counts differ from native data")
                    progress = json.loads(archive.read("progress.json"))
                    if progress["counts"] != dict(counts) or progress["records"] != sequence:
                        raise ValueError("Archive progress differs from native data")
                except (ValueError, KeyError, TypeError) as error:
                    native_issues.append(str(error))
                    acquisition = "FAIL"
            elif "report.json" not in names:
                raise ValueError("Unrecognized bundle contents")
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        issues.append(str(error))
    return {"archive_integrity": "FAIL" if issues else "PASS",
            "file_integrity": "FAIL" if issues or native_issues else "PASS",
            "acquisition_quality": acquisition, "counts": dict(counts), "batches": dict(batches),
            "sha256": {key: digest.hexdigest() for key, digest in digests.items()},
            "issues": issues + native_issues,
            "delivery_completion": "INCOMPLETE" if path.name.endswith(".partial") else "PASS" if not issues else "FAIL"}
