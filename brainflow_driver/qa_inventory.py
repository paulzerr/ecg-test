"""Check that independent QA examines every file produced by a physical case."""
import json
from pathlib import Path
import re


BASE = re.compile(r"movesense_hr2_\d{8}_\d{6}_\d{3}")
# Data captures, startup cancellations, ECG-only captures. Other captures use ACC.
EXPECTED = {
    "physical": (9, 1, 1),
    "physical.a": (1, 0, 0),
    "physical.b": (1, 0, 0),
    "physical.c": (2, 0, 1),
    "physical.d": (1, 0, 0),
    "physical.e": (2, 0, 0),
    "physical.f": (1, 1, 0),
    "physical.g": (0, 0, 0),
    "physical.h": (1, 0, 0),
    "endurance": (1, 0, 0),
}


def verify_inventory(recordings_path, case_id=None):
    """Validate file ownership and the exact expected physical-case inventory.

    This checks the inventory only. The independent stream checker must still
    validate counts, raw values, timing and cancellation's zero-data claim.
    ``case_id=None`` checks file completeness without claiming case coverage.
    """
    root = Path(recordings_path)
    if not root.is_dir():
        raise ValueError(f"Recording directory is missing: {root}")
    if case_id is not None and case_id not in EXPECTED:
        raise ValueError(f"Unknown physical inventory case: {case_id}")
    actual = set()
    for path in root.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Unexpected recording entry: {path.name}")
        actual.add(path.name)
    expected_files, sessions = set(), []
    data_count = cancelled_count = ecg_only_count = 0
    for filename in sorted(actual):
        if not filename.endswith("_session.json"):
            continue
        base = filename.removesuffix("_session.json")
        if not BASE.fullmatch(base):
            raise ValueError(f"Unexpected session filename: {filename}")
        report = json.loads((root / filename).read_text())
        if report.get("name") != base:
            raise ValueError(f"Session filename/name mismatch: {filename}")
        streams = report.get("metadata", {}).get("streams")
        if not isinstance(streams, dict) or set(streams) not in ({"ecg"}, {"ecg", "acc"}):
            raise ValueError(f"Unexpected stream profile: {filename}")
        state = report.get("completion", {}).get("state")
        if state == "stopped":
            data_count += 1
        elif state == "cancelled":
            cancelled_count += 1
        else:
            raise ValueError(f"Unsuccessful recording state {state!r}: {filename}")
        ecg_only_count += set(streams) == {"ecg"}
        expected_files.add(filename)
        expected_files.update(f"{base}_{stream}.tsv" for stream in streams)
        sessions.append(filename)
    missing, extra = expected_files - actual, actual - expected_files
    if missing or extra:
        raise ValueError(f"Recording inventory mismatch: missing={sorted(missing)}; "
                         f"orphan_or_unexpected={sorted(extra)}")
    observed = (data_count, cancelled_count, ecg_only_count)
    expected = EXPECTED.get(case_id)
    if expected is not None and observed != expected:
        raise ValueError(f"Incomplete {case_id} capture inventory: "
                         f"expected data/cancelled/ECG-only={expected}; observed={observed}")
    return {"case_id": case_id, "data_recordings": data_count,
            "cancelled_recordings": cancelled_count, "ecg_only_recordings": ecg_only_count,
            "files": len(actual), "session_files": sessions,
            "control_only": case_id == "physical.g",
            "expected_counts": list(expected) if expected is not None else None}
