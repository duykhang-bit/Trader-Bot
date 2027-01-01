"""Atomic durable ownership for automated entry orders."""
from __future__ import annotations

import json
import os
import threading
from typing import Any

_LOCK = threading.RLock()
_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "managed_entry_orders.json")
_REQUIRED = {"symbol", "side", "client_order_id", "qty", "sl", "tp", "timestamp", "strategy"}


def _valid(record: Any) -> bool:
    if not isinstance(record, dict) or not _REQUIRED.issubset(record):
        return False
    try:
        qty = float(record["qty"])
        sl = float(record["sl"])
        tp = float(record["tp"])
        timestamp = float(record["timestamp"])
        tp_only_without_sl = record.get("tp_only") is True and sl == 0
        return (
            bool(str(record["symbol"]))
            and str(record["side"]).upper() in {"LONG", "SHORT"}
            and bool(str(record["client_order_id"]))
            and qty > 0 and (sl > 0 or tp_only_without_sl) and tp > 0 and timestamp > 0
            and all(value < float("inf") for value in (qty, sl, tp, timestamp))
            and bool(str(record["strategy"]))
        )
    except (TypeError, ValueError):
        return False


def load_records() -> dict[str, dict]:
    """Load complete ownership state; reject an existing invalid sidecar."""
    with _LOCK:
        try:
            with open(_PATH, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            return {}
        if not isinstance(raw, dict):
            raise ValueError("managed entry ownership must be an object")
        invalid = [str(key) for key, value in raw.items() if not _valid(value)]
        if invalid:
            raise ValueError(
                "managed entry ownership contains invalid records: "
                + ", ".join(invalid)
            )
        return {str(key): dict(value) for key, value in raw.items()}


def save_records(records: dict[str, dict]) -> None:
    """Validate and atomically replace the ownership sidecar."""
    clean = {str(key): dict(value) for key, value in records.items() if _valid(value)}
    if len(clean) != len(records):
        raise ValueError("managed entry ownership contains an invalid record")
    tmp = f"{_PATH}.tmp"
    with _LOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(clean, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, _PATH)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def path() -> str:
    return _PATH
