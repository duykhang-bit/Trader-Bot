"""Validated atomic persistence for dashboard-controlled trading settings."""
from __future__ import annotations

import json
import os
import threading
from typing import Any

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime_settings.json")
_LOCK = threading.RLock()
_SCHEMA = {
    "ENTRY_OFFSET_ENABLED": (bool, None, None),
    "ENTRY_OFFSET_PCT": (float, 0.001, 0.05),
    "PUMP_AUTO_SHORT": (bool, None, None),
    "PUMP_AUTO_SHORT_SOFT": (bool, None, None),
    "PUMP_TOP_MIN_SCORE": (int, 30, 90),
    "PUMP_NHE_AUTO_SHORT": (bool, None, None),
}


def _validate(values: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(values, dict):
        raise ValueError("runtime settings must be an object")
    clean: dict[str, Any] = {}
    for key, value in values.items():
        if key not in _SCHEMA:
            raise ValueError(f"unsupported runtime setting: {key}")
        expected, minimum, maximum = _SCHEMA[key]
        if expected is bool:
            if type(value) is not bool:
                raise ValueError(f"{key} must be boolean")
            clean[key] = value
        else:
            if isinstance(value, bool):
                raise ValueError(f"{key} must be numeric")
            converted = expected(value)
            if converted < minimum or converted > maximum:
                raise ValueError(f"{key} outside [{minimum}, {maximum}]")
            clean[key] = converted
    return clean


def load() -> dict[str, Any]:
    with _LOCK:
        try:
            with open(PATH, "r", encoding="utf-8") as handle:
                return _validate(json.load(handle))
        except FileNotFoundError:
            return {}


def save_updates(updates: dict[str, Any]) -> dict[str, Any]:
    """Merge validated values and atomically fsync+replace the sidecar."""
    updates = _validate(updates)
    tmp = f"{PATH}.tmp"
    with _LOCK:
        current = load()
        current.update(updates)
        current = _validate(current)
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(current, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, PATH)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return current


def apply(module, values: dict[str, Any] | None = None) -> dict[str, Any]:
    values = load() if values is None else _validate(values)
    for key, value in values.items():
        setattr(module, key, value)
    return values
