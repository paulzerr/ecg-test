"""Explicit finalization after interruption; damaged originals stay untouched."""

import json
from pathlib import Path
from contextlib import nullcontext
from .checker import check_session
from .store import atomic_json, session_lock


def recover(path: Path, *, finalize: bool = False) -> dict:
    with session_lock(path) if finalize else nullcontext():
        return _recover(path, finalize=finalize)


def _recover(path: Path, *, finalize: bool) -> dict:
    intent = json.loads((path / "intent.json").read_text())
    assessment = check_session(path)
    result = {"prior_intent": intent, "assessment": assessment,
              "action": "inspection only", "resumed": False,
              "saved_host": json.loads((path / "metadata.json").read_text()).get("host"),
              "current_boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
              "loss_after_last_durable_boundary": "unknown"}
    if not finalize:
        return result
    if assessment["recording_completion"] == "PASS":
        return result | {"action": "already completed; originals unchanged", "session": str(path)}
    # Explicit finalization disarms; it never guesses whether the user meant Resume.
    atomic_json(path / "intent.json", {"desired": False, "observed": "stopped",
                                       "reason": "Explicit interrupted-session finalization"})
    result["action"] = "finalized retained evidence; originals unchanged"
    atomic_json(path / "recovery.json", result)
    assessment["acquisition_quality"] = "UNKNOWN"
    assessment["reasons"].append("Interrupted process; in-flight and unsynced loss is unknown")
    atomic_json(path / "assessment.json", assessment)
    result["session"] = str(path)
    return result
