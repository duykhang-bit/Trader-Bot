"""Durable per-symbol exit policy and evidence-backed close attribution."""
import json
import logging
import os
import threading
import time
import uuid

logger = logging.getLogger(__name__)
STATE_FILE = os.path.join(os.path.dirname(__file__), "logs", "exit_controls.json")

# "TP-only" (hold to TP): SL and max-loss keep working; only early exits are off.
_ALLOWED_TP_ONLY_SOURCES = {
    "manual", "manual_web", "manual_ios", "liquidation", "exchange_reconcile",
    "bot_sl", "generic_stop", "max_loss", "emergency_exit",
}
_SOURCE_LABELS = {
    "bot_sl": "Bot stop loss",
    "final_tp": "Final take profit",
    "copy_leader_request": "Copy leader requested close",
    "strategy_time_exit": "Strategy time exit",
    "manual": "Manual exchange close",
    "manual_web": "Manual web close",
    "manual_ios": "Manual/iOS exchange action",
    "liquidation": "Exchange liquidation",
    "max_loss": "Bot max-loss exit",
    "profit_lock": "Bot profit protection exit",
    "trailing": "Bot trailing exit",
    "partial_tp": "Bot partial take profit",
    "pump_exit": "Bot pump strategy exit",
    "autopilot_exit": "AutoPilot strategy exit",
    "emergency_exit": "Bot emergency exit",
    "generic_stop": "Bot stop loss",
    "strategy_exit": "Bot strategy exit",
    "unknown": "Unknown exchange close",
}
_PREFIX_SOURCES = {
    "sl_": "bot_sl", "tp_": "final_tp", "copyclose_": "copy_leader_request",
    "timeexit_": "strategy_time_exit", "manual_": "manual",
    "webclose_": "manual_web", "maxloss_": "max_loss",
    "profit_": "profit_lock", "trail_": "trailing", "partial_": "partial_tp",
    "pumpclose_": "pump_exit", "apclose_": "autopilot_exit",
    "emergency_": "emergency_exit", "strategy_": "strategy_exit",
    "ios_": "manual_ios",
}
_SOURCE_PREFIXES = {
    "bot_sl": "sl_", "generic_stop": "sl_", "final_tp": "tp_",
    "copy_leader_request": "copyclose_", "strategy_time_exit": "timeexit_",
    "manual": "manual_", "manual_web": "webclose_", "max_loss": "maxloss_",
    "profit_lock": "profit_", "trailing": "trail_", "partial_tp": "partial_",
    "pump_exit": "pumpclose_", "autopilot_exit": "apclose_",
    "emergency_exit": "emergency_", "strategy_exit": "strategy_",
}


def normalize_symbol(symbol):
    value = str(symbol or "").strip().upper()
    if not value or not value.replace("_", "").isalnum():
        raise ValueError("invalid symbol")
    return value


class ExitControlStore:
    """Thread-safe JSON store. Missing policy records retain legacy behavior."""
    def __init__(self, path=STATE_FILE):
        self.path = path
        self._lock = threading.RLock()
        self._data = {"version": 1, "policies": {}, "accepted_exits": []}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                saved = json.load(handle)
        except FileNotFoundError:
            return
        if not isinstance(saved, dict) or saved.get("version") != 1:
            raise ValueError("invalid exit control state schema")
        policies = saved.get("policies")
        exits = saved.get("accepted_exits")
        if not isinstance(policies, dict) or not isinstance(exits, list):
            raise ValueError("invalid exit control state schema")
        normalized = {}
        for key, value in policies.items():
            if not isinstance(value, dict) or value.get("tp_only_exit") is not True:
                raise ValueError("invalid exit control policy")
            normalized[normalize_symbol(key)] = {"tp_only_exit": True}
        if any(not isinstance(record, dict) for record in exits):
            raise ValueError("invalid accepted exit record")
        self._data["policies"] = normalized
        self._data["accepted_exits"] = [dict(record) for record in exits[-1000:]]

    def _persist_locked(self):
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self._data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    def policy(self, symbol):
        symbol = normalize_symbol(symbol)
        with self._lock:
            return {"tp_only_exit": bool(
                (self._data["policies"].get(symbol) or {}).get("tp_only_exit", False)
            )}

    def policies(self):
        with self._lock:
            return {key: dict(value) for key, value in self._data["policies"].items()}

    def set_tp_only(self, symbol, enabled):
        if not isinstance(enabled, bool):
            raise ValueError("tp_only_exit must be boolean")
        symbol = normalize_symbol(symbol)
        with self._lock:
            previous = self._data["policies"].get(symbol)
            if enabled:
                self._data["policies"][symbol] = {"tp_only_exit": True}
            else:
                self._data["policies"].pop(symbol, None)
            try:
                self._persist_locked()
            except Exception:
                if previous is None:
                    self._data["policies"].pop(symbol, None)
                else:
                    self._data["policies"][symbol] = previous
                raise
        return self.policy(symbol)

    def register(self, symbol, source, result=None, reason="", client_id=""):
        symbol = normalize_symbol(symbol)
        result = result if isinstance(result, dict) else {}
        record = {
            "symbol": symbol,
            "source": str(source or "unknown"),
            "reason": str(reason or ""),
            "ts": time.time(),
            "order_id": str(result.get("orderId") or ""),
            "algo_id": str(result.get("algoId") or ""),
            "client_id": str(client_id or result.get("clientOrderId")
                             or result.get("origClientOrderId")
                             or result.get("clientAlgoId") or ""),
        }
        with self._lock:
            self._data["accepted_exits"].append(record)
            self._data["accepted_exits"] = self._data["accepted_exits"][-1000:]
            try:
                self._persist_locked()
            except Exception as exc:
                logger.warning("[ExitControls] accepted-exit persist failed: %s", exc)
        return record

    def find(self, symbol, *, order_id="", algo_id="", client_id=""):
        symbol = normalize_symbol(symbol)
        needles = {str(x) for x in (order_id, algo_id, client_id) if str(x)}
        if not needles:
            return None
        with self._lock:
            for record in reversed(self._data["accepted_exits"]):
                if record.get("symbol") != symbol:
                    continue
                values = {str(record.get(key) or "") for key in ("order_id", "algo_id", "client_id")}
                if needles & values:
                    return dict(record)
        return None


_store = ExitControlStore()
_locks_guard = threading.Lock()
_symbol_locks = {}


def configure_store(path):
    """Replace the process store, primarily for isolated tests."""
    global _store
    _store = ExitControlStore(path)
    return _store


def symbol_close_lock(symbol):
    symbol = normalize_symbol(symbol)
    with _locks_guard:
        return _symbol_locks.setdefault(symbol, threading.RLock())


def get_policy(symbol):
    return _store.policy(symbol)


def all_policies():
    return _store.policies()


def set_tp_only_exit(symbol, enabled):
    return _store.set_tp_only(symbol, enabled)


def is_tp_only(symbol):
    return get_policy(symbol)["tp_only_exit"]


def authorize_bot_exit(symbol, source, *, conditional_kind="market"):
    """Return whether this bot action may reduce a position under its policy."""
    if not is_tp_only(symbol):
        return True
    source = str(source or "unknown")
    if conditional_kind == "take_profit":
        return source == "final_tp"
    return source in _ALLOWED_TP_ONLY_SOURCES


def require_authorized_exit(symbol, source, *, conditional_kind="market"):
    if not authorize_bot_exit(symbol, source, conditional_kind=conditional_kind):
        raise PermissionError(
            f"TP-only exit policy blocked {source or 'unknown'} for {normalize_symbol(symbol)}"
        )


def make_client_id(source):
    prefix = _SOURCE_PREFIXES.get(str(source or ""), "strategy_")
    return (prefix + uuid.uuid4().hex)[:36]


def register_accepted_exit(symbol, source, result=None, reason="", client_id=""):
    return _store.register(symbol, source, result, reason, client_id)


def _source_from_client_id(client_id):
    client_id = str(client_id or "").lower()
    for prefix, source in _PREFIX_SOURCES.items():
        if client_id.startswith(prefix):
            return source
    return ""


def source_label(source):
    return _SOURCE_LABELS.get(source, _SOURCE_LABELS["unknown"])


def resolve_close_source(exchange, symbol, since_ms=0, *, fills=None, orders=None, income=None):
    """Resolve a vanished position from durable ownership and exchange evidence."""
    symbol = normalize_symbol(symbol)
    params = {"symbol": symbol, "limit": 100}
    if since_ms:
        params["startTime"] = int(since_ms)
    if fills is None:
        try:
            fills = exchange._get("/fapi/v1/userTrades", params, signed=True)
        except Exception:
            fills = []
    if orders is None:
        try:
            orders = exchange._get("/fapi/v1/allOrders", params, signed=True)
        except Exception:
            orders = []
    if income is None:
        try:
            income = exchange._get("/fapi/v1/income", {
                "symbol": symbol, "startTime": int(since_ms or max(0, int(time.time() * 1000) - 86400000)),
                "limit": 100,
            }, signed=True)
        except Exception:
            income = []
    for row in income or []:
        kind = str(row.get("incomeType") or "").upper()
        if "LIQUIDATION" in kind or kind in {"INSURANCE_CLEAR", "ADL"}:
            return {"source": "liquidation", "reason": source_label("liquidation"),
                    "evidence": kind}
    order_by_id = {str(row.get("orderId")): row for row in orders or [] if row.get("orderId") is not None}
    candidates = sorted(fills or [], key=lambda row: int(row.get("time") or 0), reverse=True)
    for fill in candidates:
        order_id = str(fill.get("orderId") or "")
        order = order_by_id.get(order_id, {})
        client_id = str(order.get("clientOrderId") or order.get("origClientOrderId")
                        or fill.get("clientOrderId") or "")
        owned = _store.find(symbol, order_id=order_id, client_id=client_id)
        source = (owned or {}).get("source") or _source_from_client_id(client_id)
        if source:
            return {
                "source": source,
                "reason": (owned or {}).get("reason") or source_label(source),
                "order_id": order_id,
                "client_id": client_id,
                "evidence": "accepted_exit" if owned else "exchange_order",
            }
    return {"source": "unknown", "reason": source_label("unknown"), "evidence": "none"}
