"""Independent checks of synthetic data recorded through the actual Android app.

The oracle is the test acquisition input ledger, not the app's completion totals.
This verifies the Android service/file path; it does not qualify Bluetooth, the
native GSP connector, physiological accuracy, or real firmware behavior.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ecg_recorder.brainflow_format import check_brainflow_session
from ecg_recorder.store import atomic_json

REQUIRED_SCENARIOS = {"normal", "disconnect", "gap", "missing_acc", "wrap", "reset", "utc_step",
    "malformed", "duplicate", "burst", "diagnostics_fail", "counter_mismatch", "file_corruption", "delayed_start"}


def integer(value, label):
    if not math.isfinite(value) or value != int(value):
        raise ValueError(f"Noninteger {label}: {value}")
    return int(value)


def check_stream(path, batches, stream, *, injected_first_byte=False):
    """Literal 19-column parser, independently checked against pre-intake bytes."""
    width = 1 if stream == "ecg" else 3
    index = count_batches = 0
    digest = hashlib.sha256()
    first_mono = last_mono = None
    generations = set()
    with path.open() as handle:
        for batch in batches:
            count = batch["count"]
            raw = bytes.fromhex(batch["raw_hex"])
            if len(raw) != count * width * 4 or batch["index"] != index or batch["number"] != count_batches:
                raise ValueError("Invalid source ledger sequence or raw byte length")
            digest.update(struct.pack("<QQIIIIQQ", index, count_batches, batch["generation"],
                batch["anchor"], count, batch["reference"], batch["mono"], batch["utc"]) + raw)
            for offset in range(count):
                line = handle.readline()
                if not line:
                    raise ValueError(f"Missing {stream} sample {index + offset}")
                if injected_first_byte and index + offset == 0:
                    if not line.startswith("9.000000\t"):
                        raise ValueError("The deliberate first-byte corruption is missing or differs from the injected fault")
                    line = "0" + line[1:]
                values = [float(item) for item in line.split()]
                if len(values) != 19:
                    raise ValueError(f"Incorrect TSV column count: {len(values)}")
                expected = {0: index + offset, 7: batch["anchor"], 8: offset, 9: count,
                    10: count_batches, 11: batch["generation"], 12: batch["reference"],
                    13: batch["mono"] & 0xffffffff, 14: batch["mono"] >> 32,
                    15: batch["utc"] & 0xffffffff, 16: batch["utc"] >> 32, 18: 0}
                for column, value in expected.items():
                    if integer(values[column], f"column {column}") != value:
                        raise ValueError(f"{stream} row {index + offset}: column {column} differs from input")
                for axis in range(width):
                    position = (offset * width + axis) * 4
                    word = struct.unpack_from("<I", raw, position)[0]
                    if integer(values[4 + axis], "raw word") != word:
                        raise ValueError(f"{stream} raw sample differs from input")
                    value = struct.unpack_from("<i" if width == 1 else "<f", raw, position)[0]
                    # The stock text writer rounds display values to six decimal
                    # places. Raw integer words above must still match exactly.
                    if not math.isfinite(values[1 + axis]) or abs(values[1 + axis] - value) > 0.000000501:
                        raise ValueError(f"{stream} display value differs from input")
                if abs(values[17] - batch["utc"] / 1e9) > 0.000001:
                    raise ValueError("Displayed receipt UTC differs from original words")
            index += count; count_batches += 1
            generations.add(batch["generation"])
            if first_mono is None:
                first_mono = batch["mono"]
            last_mono = batch["mono"]
        if handle.readline():
            raise ValueError(f"Unexpected extra {stream} samples")
    return {"samples": index, "batches": count_batches, "sha256": digest.hexdigest(),
            "generations": sorted(generations), "first_receipt_monotonic_ns": first_mono,
            "last_receipt_monotonic_ns": last_mono, "raw_bytes_and_clocks": "PASS"}


def check_capture(folder):
    expected = json.loads((folder / "expected.json").read_text())
    paths = sorted(folder.glob("*_session.json"))
    if len(paths) != 1:
        raise ValueError(f"Expected exactly one session JSON in {folder}")
    session = json.loads(paths[0].read_text())
    if expected.get("provenance") != "SIMULATED" or session["metadata"].get("provenance") != "SIMULATED":
        raise ValueError("Replay must be labelled SIMULATED in both oracle and app metadata")
    name = session["name"]
    if Path(name).name != name or paths[0].name != name + "_session.json":
        raise ValueError("Invalid capture basename")
    if session["completion"]["state"] != expected["expected_state"]:
        raise ValueError("App completion state differs from scenario expectation")
    if session["assessment"]["driver_to_file"] != expected["expected_assessment"]:
        raise ValueError("App verification assessment differs from scenario expectation")
    grouped = {key: [] for key in session["metadata"]["streams"]}
    for batch in expected["batches"]:
        if batch["stream"] not in grouped:
            raise ValueError("Source emitted an unconfigured stream")
        grouped[batch["stream"]].append(batch)
    results = {key: check_stream(folder / f"{name}_{key}.tsv", batches, key,
        injected_first_byte=expected["scenario"] == "file_corruption" and key == "ecg") for key, batches in grouped.items()}
    allowed = {"expected.json", paths[0].name, *[name + "_" + key + ".tsv" for key in grouped]}
    if {p.name for p in folder.iterdir()} != allowed:
        raise ValueError("Capture contains an incomplete or unexpected file inventory")
    # Check the app's source totals against the independent input ledger, except
    # in the one intentional accounting-corruption scenario. Raw files must
    # match the ledger in that scenario too: a FAIL may never excuse file loss.
    if expected["scenario"] != "counter_mismatch":
        for key, observed in results.items():
            accepted = session["completion"]["accepted"][key]
            for field in ("samples", "batches", "sha256"):
                if accepted[field] != observed[field]:
                    raise ValueError(f"App accounting differs from input ledger: {key}/{field}")
    independent = check_brainflow_session(paths[0])
    if expected["scenario"] in ("counter_mismatch", "file_corruption"):
        if independent["driver_to_file"] != "FAIL" or not session["completion"].get("error"):
            raise ValueError("Intentional corruption did not produce an independent failure")
    elif expected["scenario"] == "missing_acc":
        if results["acc"]["samples"] != 0 or results["ecg"]["samples"] == 0 or independent["file_integrity"] != "PASS":
            raise ValueError("Missing-stream cancellation did not preserve the exact partial capture")
    elif independent["driver_to_file"] not in ("PASS", "NO_DATA"):
        raise ValueError("Independent file integrity checker rejected preserved data")
    for key, assertions in expected.get("expected_quality", {}).items():
        quality = session["assessment"]["streams"][key]["quality"]
        for field, value in assertions.items():
            if field.startswith("minimum_"):
                if quality[field.removeprefix("minimum_")] < value:
                    raise ValueError(f"Quality below expected minimum: {key}/{field}")
            elif quality[field] != value:
                raise ValueError(f"Unexpected quantified quality: {key}/{field}")
    assertions = expected.get("assertions", {})
    qualities = session["assessment"].get("streams", {})
    if "segments" in assertions and len(session["segments"]) != assertions["segments"]:
        raise ValueError("App did not retain the expected recording segments")
    for key in grouped:
        for field in ("gap_count", "missing_estimate", "samples"):
            token = key + "_" + field
            measured = (results[key]["samples"] if field == "samples" else
                qualities[key]["quality"]["missing_samples_estimated_from_gaps" if field == "missing_estimate" else field]) if token in assertions else None
            if token in assertions and measured != assertions[token]:
                raise ValueError(f"App did not quantify injected fault correctly: {token}")
        for field in ("gap_count", "samples"):
            token = "minimum_" + key + "_" + field
            if token in assertions:
                measured = results[key]["samples"] if field == "samples" else qualities[key]["quality"][field]
                if measured < assertions[token]:
                    raise ValueError(f"App result below expected minimum: {token}")
    for field in ("rejected_malformed_test_batches",):
        if field in assertions and session["completion"]["native"]["source"].get(field) != assertions[field]:
            raise ValueError(f"Rejected input not reported: {field}")
    ecg = grouped["ecg"]
    if assertions.get("device_clock_wrap") and not any(a["anchor"] > 0xf0000000 and b["anchor"] < 0x0fffffff
            and a["generation"] == b["generation"] for a, b in zip(ecg, ecg[1:])):
        raise ValueError("The claimed device clock rollover never occurred")
    if assertions.get("device_clock_reset") and not any(a["anchor"] > b["anchor"] and a["generation"] < b["generation"]
            for a, b in zip(ecg, ecg[1:])):
        raise ValueError("The claimed clock reset/new generation never occurred")
    if "utc_step_ns" in assertions and not any(abs((b["utc"] - a["utc"]) - (b["mono"] - a["mono"]) - assertions["utc_step_ns"]) < 20_000_000
            for a, b in zip(ecg, ecg[1:])):
        raise ValueError("The claimed wall-clock step never occurred")
    if assertions.get("diagnostics_failure"):
        diagnostics = session["completion"]["diagnostics"]
        if diagnostics["complete"] or diagnostics["unwritten_records"] != 1:
            raise ValueError("Optional diagnostics failure disappeared from the saved report")
    if assertions.get("claimed_unwritten_ecg_samples"):
        if session["completion"]["accepted"]["ecg"]["samples"] - results["ecg"]["samples"] != assertions["claimed_unwritten_ecg_samples"]:
            raise ValueError("Incorrect injected accounting difference")
    if assertions.get("never_ready") and session["completion"].get("ever_recorded"):
        raise ValueError("The app declared recording while an enabled stream was missing")
    if assertions.get("startup_cancel") and (session["completion"].get("ever_recorded") or
            any(value["samples"] for value in results.values())):
        raise ValueError("Startup cancellation admitted data or declared recording")
    if "burst_pause_ms" in assertions:
        if not any((b["mono"] - a["mono"]) / 1e6 >= assertions["burst_pause_ms"] - 50 and
                ((b["anchor"] - a["anchor"]) & 0xffffffff) < 40 for a, b in zip(ecg, ecg[1:])):
            raise ValueError("The claimed delayed/burst delivery did not occur")
    return {"scenario": expected["scenario"], "state": session["completion"]["state"],
            "assessment": session["assessment"]["driver_to_file"], "streams": results,
            "independent_driver_to_file": independent["driver_to_file"], "passed": True}


def check(root, *, required=None):
    root = Path(root)
    paths = sorted(root.rglob("expected.json"))
    reports = {}; errors = []
    for path in paths:
        try:
            reports[str(path.parent.relative_to(root))] = check_capture(path.parent)
        except Exception as failure:
            errors.append({"capture": str(path.parent.relative_to(root)), "error": f"{type(failure).__name__}: {failure}"})
    observed = Counter(value["scenario"] for value in reports.values())
    for incomplete in root.rglob("incomplete.json"):
        errors.append({"capture": str(incomplete.relative_to(root)), "error": "Android test did not export a complete capture"})
    if not paths:
        errors.append({"error": "No Android replay evidence was collected"})
    if required:
        missing = set(required) - set(observed)
        if missing:
            errors.append({"error": f"Missing scenario evidence: {sorted(missing)}"})
        expected_counts = Counter({name: 2 if name in ("normal", "delayed_start") else 1 for name in required})
        if observed != expected_counts:
            errors.append({"error": f"Incomplete/extra capture inventory: expected={dict(expected_counts)}, observed={dict(observed)}"})
    return {"schema": "android-app-fault-checks-1", "provenance": "SIMULATED", "passed": not errors,
        "captures": reports, "scenarios": dict(observed), "errors": errors,
        "coverage": "Android controls/service + checked native intake/writer + SAF files; radio/firmware not simulated",
        "physical_qualified": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = check(args.root, required=REQUIRED_SCENARIOS)
    atomic_json(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != "captures"}, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
