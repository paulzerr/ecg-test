"""One small local settings record; notification handlers never call this module."""

import json
from pathlib import Path
from .store import atomic_json


def read_settings(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(path: Path, **changes: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, read_settings(path) | changes)
