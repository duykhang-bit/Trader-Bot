"""Fixed 8-hour cross-sectional momentum service for Binance futures.

The service evaluates only closed 1-hour candles at UTC 00:00, 08:00 and
16:00 boundaries. It keeps one paper/REAL position at a time and closes it
exactly eight hours after entry (or as soon as the worker runs thereafter).
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import threading
import time
from typing import Any, Mapping, Sequence

import numpy as np

from overext_filter import extreme_distances

logger = logging.getLogger(__name__)

PERSISTENCE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "logs", "cross_sectional.json"
)
UNIVERSE = (
    "XRPUSDT", "TRXUSDT", "ADAUSDT", "BNBUSDT", "DOGEUSDT",
    "DOTUSDT", "SOLUSDT", "UNIUSDT", "AVAXUSDT", "SUIUSDT",
    "NEARUSDT", "APTUSDT", "ARBUSDT", "OPUSDT", "1000PEPEUSDT",
)
BTC_SYMBOL = "BTCUSDT"
DECISION_SECONDS = 8 * 60 * 60
DECISION_GRACE_SECONDS = 5 * 60
DISPERSION_MIN = 1.105862
STRUCTURAL_LOW_WINDOW = 6
# Selected by TRAIN return/drawdown before the sealed 2025-07-01 OOS split.
STRUCTURAL_LOW_ATR = 0.75
TOTAL_TRADE_COST_RATE = 0.0013
MAX_HISTORY = 1000
MAX_EVENTS = 200
MAX_ERRORS = 50


def _finite(value: Any) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("non-finite numeric value")
    return value


def ema(values: Sequence[float], period: int) -> float:
    """Return the standard recursively seeded EMA of finite values."""
    if period < 1 or len(values) < period:
        raise ValueError("insufficient values for EMA")
    clean = [_finite(value) for value in values]
    result = clean[0]
    alpha = 2.0 / (period + 1.0)
    for value in clean[1:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def atr14(rows: Sequence[Sequence[Any]]) -> float:
    """Return Wilder ATR14 from kline-shaped rows."""
    if len(rows) < 15:
        raise ValueError("ATR14 requires at least 15 bars")
    previous_close = _finite(rows[0][4])
    true_ranges = []
    for row in rows[1:]:
        high, low, close = _finite(row[2]), _finite(row[3]), _finite(row[4])
        if high < low or close <= 0:
            raise ValueError("invalid OHLC data")
        true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
        previous_close = close
    result = sum(true_ranges[:14]) / 14.0
    for value in true_ranges[14:]:
        result = (result * 13.0 + value) / 14.0
    if result <= 0 or not math.isfinite(result):
        raise ValueError("invalid ATR14")
    return result


def score_bars(rows: Sequence[Sequence[Any]]) -> float:
    """Score the last closed bar as its return divided by ATR14/close."""
    if len(rows) < 15:
        raise ValueError("insufficient bars for score")
    previous_close = _finite(rows[-2][4])
    close = _finite(rows[-1][4])
    if previous_close <= 0 or close <= 0:
        raise ValueError("invalid close")
    return ((close / previous_close) - 1.0) / (atr14(rows) / close)


def _ohlc(row: Sequence[Any]) -> dict[str, float]:
    values = {
        "open": _finite(row[1]),
        "high": _finite(row[2]),
        "low": _finite(row[3]),
        "close": _finite(row[4]),
    }
    if values["open"] <= 0 or values["close"] <= 0 or values["high"] < values["low"]:
        raise ValueError("invalid OHLC data")
    return values


def rank_symbols(
    symbol_rows: Mapping[str, Sequence[Sequence[Any]]],
    *,
    extreme_window: int = STRUCTURAL_LOW_WINDOW,
    extreme_threshold: float = STRUCTURAL_LOW_ATR,
) -> list[dict[str, Any]]:
    """Rank closed bars and attach causal prior/current structural-low evidence."""
    window = int(extreme_window)
    threshold = _finite(extreme_threshold)
    if window < 2 or threshold < 0:
        raise ValueError("invalid structural-low parameters")
    ranked = []
    for symbol, rows in symbol_rows.items():
        if len(rows) < max(16, window):
            raise ValueError(f"insufficient bars for {symbol}")
        current, prior = _ohlc(rows[-1]), _ohlc(rows[-2])
        highs = np.asarray([_finite(row[2]) for row in rows], dtype=float)
        lows = np.asarray([_finite(row[3]) for row in rows], dtype=float)
        closes = np.asarray([_finite(row[4]) for row in rows], dtype=float)
        _, low_distance = extreme_distances(highs, lows, closes, window)
        current_distance = _finite(low_distance[-1])
        prior_distance = _finite(low_distance[-2])
        ranked.append({
            "symbol": str(symbol),
            "score": score_bars(rows),
            "previous_score": score_bars(rows[:-1]),
            "close": current["close"],
            "prior": prior,
            "current": current,
            "structural_low_distance_atr": current_distance,
            "prior_structural_low_distance_atr": prior_distance,
            "at_structural_low": current_distance < threshold,
            "prior_at_structural_low": prior_distance < threshold,
            "structural_low_window": window,
            "structural_low_atr": threshold,
        })
    if not ranked:
        raise ValueError("empty universe")
    ranked.sort(key=lambda item: (-item["score"], item["symbol"]))
    return ranked


def decide_trade(
    ranked: Sequence[Mapping[str, Any]],
    btc_closes: Sequence[float],
    *,
    dispersion_min: float = DISPERSION_MIN,
) -> dict[str, Any] | None:
    """Apply BTC regime and the shared causal structural-bottom rule."""
    if not ranked:
        raise ValueError("empty ranking")
    if len(btc_closes) < 84:  # EMA now and EMA based on data ending 12 hours ago.
        raise ValueError("BTC filter requires at least 84 closed hours")
    scores = [_finite(item["score"]) for item in ranked]
    strongest = max(ranked, key=lambda item: _finite(item["score"]))
    weakest = min(ranked, key=lambda item: _finite(item["score"]))
    dispersion = max(scores) - min(scores)
    if dispersion < _finite(dispersion_min):
        return None
    closes = [_finite(value) for value in btc_closes]
    if any(value <= 0 for value in closes):
        raise ValueError("invalid BTC close")
    current_ema = ema(closes, 72)
    prior_ema = ema(closes[:-12], 72)
    btc_close = closes[-1]
    reason = "momentum"
    evidence = None
    if btc_close > current_ema and current_ema > prior_ema:
        selected, side = strongest, "LONG"
    elif btc_close < current_ema and current_ema < prior_ema:
        prior_weakest = min(ranked, key=lambda item: _finite(item["previous_score"]))
        prior = prior_weakest.get("prior") or {}
        current = prior_weakest.get("current") or {}
        reclaimed = _finite(current.get("close")) > _finite(prior.get("high"))
        if bool(prior_weakest.get("prior_at_structural_low")) and reclaimed:
            selected, side, reason = prior_weakest, "LONG", "bottom_reversal"
            evidence = {
                "prior_symbol": str(prior_weakest["symbol"]),
                "prior_score": _finite(prior_weakest["previous_score"]),
                "prior_high": _finite(prior["high"]),
                "current_close": _finite(current["close"]),
                "prior_structural_low_distance_atr": _finite(
                    prior_weakest["prior_structural_low_distance_atr"]
                ),
                "structural_low_window": int(prior_weakest["structural_low_window"]),
                "structural_low_atr": _finite(prior_weakest["structural_low_atr"]),
            }
        else:
            if bool(weakest.get("at_structural_low")):
                return None
            selected, side = weakest, "SHORT"
            evidence = {
                "structural_low_distance_atr": _finite(
                    weakest["structural_low_distance_atr"]
                ),
                "structural_low_window": int(weakest["structural_low_window"]),
                "structural_low_atr": _finite(weakest["structural_low_atr"]),
            }
    else:
        return None
    return {
        "symbol": str(selected["symbol"]),
        "side": side,
        "reason": reason,
        "evidence": evidence,
        "score": _finite(selected["score"]),
        "dispersion": dispersion,
        "btc_close": btc_close,
        "btc_ema72": current_ema,
        "btc_ema72_12h_ago": prior_ema,
    }


def decision_key(timestamp: float) -> int:
    """Return the Unix timestamp of the latest closed UTC 8-hour boundary."""
    now = _finite(timestamp)
    if now < 0:
        raise ValueError("negative timestamp")
    return int(now // DECISION_SECONDS) * DECISION_SECONDS


class CrossSectionalService:
    def __init__(
        self,
        config,
        exchange,
        *,
        entry_callback=None,
        close_callback=None,
        is_trading_enabled=lambda: False,
        now_fn=time.time,
        persistence_file=PERSISTENCE_FILE,
    ):
        self.config = config
        self.exchange = exchange
        self.entry_callback = entry_callback
        self.close_callback = close_callback
        self.is_trading_enabled = is_trading_enabled
        self._now = now_fn
        self._file = persistence_file
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._closing = False
        self._data = {
            "enabled": bool(getattr(config, "CROSS_SECTIONAL_ENABLED", False)),
            "real_enabled": False,
            "margin_usdt": 10.0,
            "leverage": 1,
            "protection_enabled": False,
            "current_trade": None,
            "history": [],
            "events": [],
            "last_decision_key": None,
            "errors": [],
            "updated_at": 0.0,
        }
        self._load()
        with self._lock:
            self._data["margin_usdt"] = max(0.01, float(self._data.get("margin_usdt", 10.0)))
            self._data["leverage"] = max(1, min(20, int(self._data.get("leverage", 1))))
            self._data["protection_enabled"] = bool(self._data.get("protection_enabled", False))

    # ---------------- persistence and state ----------------
    def _load(self):
        try:
            with open(self._file, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            if isinstance(saved, dict):
                for key in self._data:
                    if key in saved:
                        self._data[key] = saved[key]
                if "last_block" in saved:
                    self._data["last_block"] = saved["last_block"]
                # REAL-only: drop paper-only trades/history from older versions.
                real_ok = lambda t: bool(((t or {}).get("real") or {}).get("ok"))
                if not real_ok(self._data.get("current_trade")):
                    self._data["current_trade"] = None
                self._data["history"] = [t for t in self._data.get("history", []) if real_ok(t)]
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning("[CrossSectional] load failed: %s", exc)
            self._data["errors"].append({"ts": self._now(), "error": f"load: {exc}"})

    def _persist_locked(self):
        try:
            directory = os.path.dirname(self._file)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp = self._file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, allow_nan=False)
            os.replace(tmp, self._file)
        except Exception as exc:
            logger.warning("[CrossSectional] persist failed: %s", exc)

    def _event_locked(self, kind: str, message: str, **extra):
        self._data["events"] = (
            self._data.get("events", [])
            + [{"ts": self._now(), "kind": kind, "message": message, **extra}]
        )[-MAX_EVENTS:]

    def _error(self, exc: Exception | str):
        message = str(exc)
        with self._lock:
            self._data["errors"] = (
                self._data.get("errors", []) + [{"ts": self._now(), "error": message}]
            )[-MAX_ERRORS:]
            self._data["updated_at"] = self._now()
            self._persist_locked()

    def snapshot(self):
        with self._lock:
            data = copy.deepcopy(self._data)
        history = data.get("history", [])
        data.update({
            "source": "cross_sectional",
            "universe": list(UNIVERSE),
            "strategy": "8h cross-sectional 1h return/(ATR14/close), BTC EMA72 filter",
            "notional": float(data["margin_usdt"]) * int(data["leverage"]),
            "trade_count": len(history),
            "net_pnl": round(sum(float(item.get("net_pnl", 0.0)) for item in history), 8),
            "total_cost_rate": TOTAL_TRADE_COST_RATE,
        })
        return json.loads(json.dumps(data, ensure_ascii=False, allow_nan=False))

    # ---------------- lifecycle and settings ----------------
    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._thread
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._worker, name="cross-sectional", daemon=True
            )
            self._thread.start()
            return self._thread

    def stop(self, timeout=5):
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def toggle(self, enabled):
        with self._lock:
            self._data["enabled"] = bool(enabled)
            self._event_locked("toggle", "monitoring enabled" if enabled else "monitoring disabled")
            self._persist_locked()
        self._wake.set()
        return {"ok": True, "enabled": bool(enabled)}

    def toggle_real(self, enabled):
        """Explicitly toggle REAL; enabling it also starts signal monitoring."""
        enabled = bool(enabled)
        with self._lock:
            self._data["real_enabled"] = enabled
            if enabled:
                self._data["enabled"] = True
            self._event_locked("real_toggle", "REAL enabled" if enabled else "REAL disabled")
            self._persist_locked()
            monitoring = self._data["enabled"]
        self._wake.set()
        return {"ok": True, "real_enabled": enabled, "enabled": monitoring}

    def update_settings(self, margin_usdt, leverage, protection_enabled=False):
        try:
            margin = _finite(margin_usdt)
            lev = int(leverage)
        except (TypeError, ValueError, OverflowError):
            return {"ok": False, "error": "invalid margin/leverage"}
        if margin <= 0 or margin > 500:
            return {"ok": False, "error": "margin_usdt must be > 0 and <= 500"}
        if lev < 1 or lev > 20:
            return {"ok": False, "error": "leverage must be between 1 and 20"}
        with self._lock:
            if self._data.get("current_trade"):
                return {"ok": False, "error": "cannot change settings with an open trade"}
            self._data.update({
                "margin_usdt": margin,
                "leverage": lev,
                "protection_enabled": bool(protection_enabled),
                "updated_at": self._now(),
            })
            self._persist_locked()
        return {"ok": True, "margin_usdt": margin, "leverage": lev,
                "protection_enabled": bool(protection_enabled)}

    # ---------------- strategy execution ----------------
    @staticmethod
    def _closed_at_boundary(rows, boundary_ms):
        closed = []
        for row in rows or []:
            if len(row) < 7:
                raise ValueError("malformed kline")
            if int(row[6]) < boundary_ms:
                # Validate all OHLC fields used by the strategy immediately.
                for index in (2, 3, 4):
                    _finite(row[index])
                closed.append(row)
        return closed

    def _fetch_decision(self, key):
        boundary_ms = int(key * 1000)
        symbol_rows = {}
        for symbol in UNIVERSE:
            rows = self.exchange.get_klines(symbol, "1h", limit=101)
            closed = self._closed_at_boundary(rows, boundary_ms)[-100:]
            if len(closed) < 100:
                raise ValueError(f"insufficient closed 1h bars for {symbol}")
            symbol_rows[symbol] = closed
        btc_rows = self.exchange.get_klines(BTC_SYMBOL, "1h", limit=101)
        btc_closed = self._closed_at_boundary(btc_rows, boundary_ms)[-100:]
        if len(btc_closed) < 100:
            raise ValueError("insufficient closed 1h bars for BTC filter")
        ranked = rank_symbols(symbol_rows)
        decision = decide_trade(ranked, [_finite(row[4]) for row in btc_closed])
        return decision, ranked

    def run_once(self):
        """Close an expired trade or evaluate the latest boundary once."""
        now = self._now()
        with self._lock:
            trade = copy.deepcopy(self._data.get("current_trade"))
            enabled = bool(self._data.get("enabled"))
            if trade is not None and now >= float(trade["expires_at"]):
                if self._closing:
                    return {"ok": True, "state": "closing"}
                self._closing = True
        if trade is not None:
            if now < float(trade["expires_at"]):
                return {"ok": True, "state": "holding"}
            try:
                return self._close_trade(trade, now)
            finally:
                with self._lock:
                    self._closing = False
        if not enabled:
            return {"ok": True, "state": "disabled"}
        key = decision_key(now)
        if now - key > DECISION_GRACE_SECONDS:
            with self._lock:
                if self._data.get("last_decision_key") != key:
                    self._data["last_decision_key"] = key
                    self._event_locked("decision", "missed boundary; no chase", decision_key=key)
                    self._persist_locked()
            return {"ok": True, "state": "missed_boundary", "decision_key": key}
        with self._lock:
            if self._data.get("last_decision_key") == key:
                return {"ok": True, "state": "already_decided", "decision_key": key}
            # Reserve the key before network/callback work. A failed fetch is
            # recorded and retried because the reservation is rolled back.
            self._data["last_decision_key"] = key
            self._data["updated_at"] = now
            self._persist_locked()
        try:
            decision, ranked = self._fetch_decision(key)
        except Exception:
            with self._lock:
                if self._data.get("last_decision_key") == key:
                    self._data["last_decision_key"] = None
                    self._persist_locked()
            raise
        if decision is None:
            with self._lock:
                self._event_locked("decision", "no trade", decision_key=key)
                self._persist_locked()
            return {"ok": True, "state": "no_trade", "decision_key": key}
        return self._open_trade(decision, ranked, key, now)

    def _open_trade(self, decision, ranked, key, now):
        with self._lock:
            if self._data.get("current_trade") is not None:
                return {"ok": True, "state": "holding"}
            margin = float(self._data["margin_usdt"])
            leverage = int(self._data["leverage"])
            protection = bool(self._data["protection_enabled"])
            real_requested = bool(self._data["real_enabled"])
        mark = _finite(self.exchange.get_mark_price(decision["symbol"]))
        if mark <= 0:
            raise ValueError("invalid entry mark")
        notional = margin * leverage
        signal = {
            "source": "cross_sectional",
            "symbol": decision["symbol"],
            "side": decision["side"],
            "entry": mark,
            "margin_usdt": margin,
            "leverage": leverage,
            "notional": notional,
            "protection_enabled": protection,
            "decision_key": key,
            "hold_seconds": DECISION_SECONDS,
            "score": decision["score"],
            "dispersion": decision["dispersion"],
            "decision_reason": decision.get("reason", "momentum"),
            "decision_evidence": copy.deepcopy(decision.get("evidence")),
            "btc_close": decision["btc_close"],
            "btc_ema72": decision["btc_ema72"],
            "btc_ema72_12h_ago": decision["btc_ema72_12h_ago"],
        }
        real_result = {"ok": False, "error": "REAL đang tắt — không vào lệnh"}
        if real_requested:
            if not self.is_trading_enabled():
                real_result = {"ok": False, "error": "master trading is disabled"}
            elif self.entry_callback is None:
                real_result = {"ok": False, "error": "entry callback is not configured"}
            else:
                try:
                    real_result = self.entry_callback(copy.deepcopy(signal)) or {}
                except Exception as exc:
                    logger.exception("[CrossSectional] REAL entry callback failed")
                    real_result = {"ok": False, "error": str(exc)}
        if not (real_result or {}).get("ok"):
            # REAL-only: no paper trade. Remember why the signal was not taken.
            with self._lock:
                self._event_locked("blocked", f'{signal["side"]} {signal["symbol"]}',
                                   decision_key=key, real=copy.deepcopy(real_result))
                self._data["last_block"] = {"time": now, "symbol": signal["symbol"],
                                            "side": signal["side"],
                                            "error": (real_result or {}).get("error", "")}
                self._data["updated_at"] = now
                self._persist_locked()
            return {"ok": True, "state": "real_blocked", "real": copy.deepcopy(real_result)}
        trade = dict(signal)
        trade.update({
            "opened_at": now,
            "expires_at": now + DECISION_SECONDS,
            "entry_cost": notional * TOTAL_TRADE_COST_RATE,
            "real": copy.deepcopy(real_result),
            "ranking": copy.deepcopy(ranked),
        })
        with self._lock:
            self._data["current_trade"] = trade
            self._event_locked("open", f'{trade["side"]} {trade["symbol"]}',
                               decision_key=key, real=copy.deepcopy(real_result))
            self._data["updated_at"] = now
            self._persist_locked()
        return {"ok": True, "state": "opened", "trade": copy.deepcopy(trade)}

    def _close_trade(self, trade, now):
        mark = _finite(self.exchange.get_mark_price(trade["symbol"]))
        if mark <= 0:
            raise ValueError("invalid exit mark")
        side_factor = 1.0 if trade["side"] == "LONG" else -1.0
        gross = side_factor * (mark - float(trade["entry"])) / float(trade["entry"]) * float(trade["notional"])
        result = dict(trade)
        result.update({
            "source": "cross_sectional",
            "exit": mark,
            "closed_at": now,
            "close_reason": "TIME_8H",
            "gross_pnl": gross,
            "cost": float(trade["notional"]) * TOTAL_TRADE_COST_RATE,
            "net_pnl": gross - float(trade["notional"]) * TOTAL_TRADE_COST_RATE,
        })
        real_opened = bool((trade.get("real") or {}).get("ok"))
        if real_opened:
            if self.close_callback is None:
                result["real_close"] = {"ok": False, "error": "close callback is not configured"}
            else:
                try:
                    result["real_close"] = self.close_callback(copy.deepcopy(result)) or {}
                except Exception as exc:
                    logger.exception("[CrossSectional] REAL close callback failed")
                    result["real_close"] = {"ok": False, "error": str(exc)}
            if not result["real_close"].get("ok"):
                self._error(f'REAL close failed for {trade["symbol"]}: {result["real_close"].get("error", "unknown") }')
                return {"ok": False, "state": "real_close_failed", "trade": result}
        with self._lock:
            live = self._data.get("current_trade") or {}
            if live.get("opened_at") != trade.get("opened_at"):
                return {"ok": True, "state": "stale_close"}
            self._data["current_trade"] = None
            self._data["history"] = (self._data.get("history", []) + [result])[-MAX_HISTORY:]
            self._event_locked("close", f'{trade["side"]} {trade["symbol"]}', net_pnl=result["net_pnl"])
            self._data["updated_at"] = now
            self._persist_locked()
        return {"ok": True, "state": "closed", "trade": copy.deepcopy(result)}

    def _worker(self):
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                logger.exception("[CrossSectional] worker iteration failed")
                self._error(exc)
            self._wake.wait(10.0)
            self._wake.clear()
