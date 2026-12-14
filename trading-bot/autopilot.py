"""AutoPilot: bot EMA hiện tại (10 coin) — EMA20/100 + ADX>20 + BTC trên EMA200, khung 4h, chỉ LONG.

Tín hiệu dùng ĐÚNG hàm của autoresearch (current_best_spec / compile_strategy), khớp với
autopilot_leverage_backtest.py (bảng BACKTEST bên dưới; quá khứ không đảm bảo tương lai).

- Mỗi khi đóng nến 4h: tính tín hiệu trên nến ĐÃ ĐÓNG, coin có tín hiệu thì giữ LONG,
  mất tín hiệu thì đóng. Mỗi coin ký quỹ 1/10 vốn, đòn bẩy chọn 1–5x (mặc định 3x).
- SL 8% dưới entry (REAL: lệnh SL trên sàn). Coin dính SL phải chờ tín hiệu tắt rồi bật lại.
- Mặc định PAPER. REAL chỉ chạy khi người dùng bật + xác nhận.
- REAL chỉ mở khi coin đang KHÔNG có vị thế nào khác, chỉ đóng đúng vị thế của AutoPilot.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

PERSISTENCE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "autopilot.json")
BAR_MS = 4 * 3_600_000
KLINE_LIMIT = 600
CHECK_SEC = 120
FEE = 0.0005          # taker, giống backtest
SLIP = 0.0003         # trượt giá ước tính mỗi chiều
STOP_PCT = 0.08       # stop chọn trên TRAIN trong autopilot_leverage_backtest.py
MAX_LEVERAGE = 5
# autopilot_leverage_backtest.py, TEST 07/2025–11/2026 (BTC −47%), $200, 10 slot × 10% margin, SL 8%
BACKTEST = {"period": "07/2025–11/2026", "capital": 200, "stop_pct": 8, "rows": [
    {"lev": 1, "ret": 29.63, "dd": 22.12}, {"lev": 2, "ret": 55.35, "dd": 41.69},
    {"lev": 3, "ret": 72.13, "dd": 58.05}, {"lev": 4, "ret": 76.33, "dd": 71.00},
    {"lev": 5, "ret": 66.95, "dd": 80.75}]}


def _f(x, d=0.0):
    try:
        v = float(x)
        return v if np.isfinite(v) else d
    except (TypeError, ValueError):
        return d


def closed_frame(rows, now_ms: int) -> pd.DataFrame:
    """Binance kline rows → DataFrame chỉ gồm nến đã đóng, index thời gian UTC."""
    rows = [r for r in rows or [] if int(r[6]) < now_ms]
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    idx = pd.to_datetime([int(r[0]) for r in rows], unit="ms", utc=True)
    data = {k: [float(r[i]) for r in rows] for k, i in (("open", 1), ("high", 2), ("low", 3), ("close", 4), ("volume", 5))}
    return pd.DataFrame(data, index=idx)


class AutoPilotService:
    def __init__(self, exchange, *, open_callback=None, close_callback=None, position_fn=None, now_fn=time.time,
                 persistence_file=PERSISTENCE_FILE, strategy=None):
        from autoresearch.strategies import compile_strategy, current_best_spec
        self.exchange = exchange
        self.open_callback = open_callback
        self.close_callback = close_callback
        self.position_fn = position_fn
        self._now = now_fn
        self._file = persistence_file
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self.strategy = strategy or compile_strategy(current_best_spec())
        self.universe = tuple(self.strategy.universe)
        self._data = {"enabled": False, "mode": "PAPER", "paper_capital": 200.0, "paper_cash": 200.0,
                      "real_capital": 0.0, "leverage": 3, "stop_pct": STOP_PCT, "blocked": [],
                      "positions": {}, "closed": [], "events": [], "equity": [],
                      "last_bar": 0, "last_signal": {}, "updated_at": 0.0, "error": ""}
        self._load()

    # ---------------- persistence ----------------
    def _load(self):
        try:
            with open(self._file, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            for k in self._data:
                if k in saved:
                    self._data[k] = saved[k]
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning("[AutoPilot] load failed: %s", exc)

    def _persist(self):
        try:
            os.makedirs(os.path.dirname(self._file), exist_ok=True)
            tmp = self._file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False)
            os.replace(tmp, self._file)
        except Exception as exc:
            logger.warning("[AutoPilot] persist failed: %s", exc)

    def _event(self, kind, msg):
        self._data["events"] = (self._data["events"] + [{"ts": self._now(), "kind": kind, "msg": msg}])[-200:]
        logger.info("[AutoPilot] %s: %s", kind, msg)

    # ---------------- public ----------------
    def owned_symbols(self) -> set:
        with self._lock:
            if self._data["mode"] != "REAL":
                return set()
            return set(self._data["positions"])

    def snapshot(self):
        with self._lock:
            d = copy.deepcopy(self._data)
        closed = d["closed"]
        n = len(closed)
        wins = sum(1 for c in closed if c["pnl"] > 0)
        d["stats"] = {"trades": n, "wins": wins, "win_rate": round(wins / n * 100, 1) if n else 0.0,
                      "realized": round(sum(c["pnl"] for c in closed), 4)}
        d["universe"] = list(self.universe)
        d["backtest"] = BACKTEST
        return d

    def set_config(self, *, enabled=None, mode=None, real_capital=None, paper_capital=None, leverage=None, confirm=False):
        with self._lock:
            if leverage is not None:
                lev = int(leverage)
                if not 1 <= lev <= MAX_LEVERAGE:
                    return {"ok": False, "error": f"Đòn bẩy 1–{MAX_LEVERAGE}x (backtest: trên 4x lời giảm, trên 7x cháy)"}
                if self._data["positions"] and lev != self._data["leverage"]:
                    return {"ok": False, "error": "Đổi đòn bẩy khi không có vị thế AutoPilot"}
                self._data["leverage"] = lev
            if mode is not None and mode != self._data["mode"]:
                if mode not in ("PAPER", "REAL"):
                    return {"ok": False, "error": "mode phải là PAPER hoặc REAL"}
                if self._data["positions"]:
                    return {"ok": False, "error": "Đang có vị thế AutoPilot, tắt và đóng hết trước khi đổi chế độ"}
                if mode == "REAL" and not confirm:
                    return {"ok": False, "error": "Cần xác nhận để bật REAL"}
                self._data["mode"] = mode
                self._event("mode", f"Chuyển sang {mode}")
            if real_capital is not None:
                cap = _f(real_capital)
                if not 0 <= cap <= 100000:
                    return {"ok": False, "error": "Vốn REAL không hợp lệ"}
                self._data["real_capital"] = cap
            if paper_capital is not None and not self._data["positions"]:
                cap = _f(paper_capital, 200.0)
                if cap < 10:
                    return {"ok": False, "error": "Vốn PAPER tối thiểu $10"}
                self._data["paper_capital"] = cap
                self._data["paper_cash"] = cap
            if enabled is not None:
                if enabled and self._data["mode"] == "REAL" and self._data["real_capital"] < 50:
                    return {"ok": False, "error": "Vốn REAL tối thiểu $50 (10 coin × lệnh tối thiểu ~$5)"}
                self._data["enabled"] = bool(enabled)
                self._event("toggle", "BẬT" if enabled else "TẮT (vị thế đang mở vẫn giữ SL, đóng theo tín hiệu khi bật lại)")
            self._persist()
            return {"ok": True, **{k: self._data[k] for k in ("enabled", "mode", "real_capital", "paper_capital", "leverage")}}

    def start(self):
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(target=self._worker, name="autopilot", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, timeout=5):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    # ---------------- core ----------------
    def _worker(self):
        while not self._stop.is_set():
            try:
                with self._lock:
                    on = self._data["enabled"]
                # SL giấy + dọn vị thế REAL chạy cả khi tắt; chỉ vào/ra theo tín hiệu khi bật
                self.check_stops()
                if self.position_fn:
                    self.sync_real(self.position_fn)
                if on:
                    self.run_once()
            except Exception as exc:
                logger.warning("[AutoPilot] worker error: %s", exc)
                with self._lock:
                    self._data["error"] = str(exc)[:200]
                    self._persist()
            self._stop.wait(CHECK_SEC)

    def _frames(self, now_ms):
        return {s: closed_frame(self.exchange.get_klines(s, "4h", limit=KLINE_LIMIT), now_ms) for s in self.universe}

    def _price(self, symbol):
        return _f(self.exchange.get_ticker_price(symbol))

    def _equity_paper(self, prices):
        eq = self._data["paper_cash"]
        for s, p in self._data["positions"].items():
            eq += p["margin"] + p["qty"] * (prices.get(s, p["entry"]) - p["entry"])
        return eq

    def check_stops(self, prices=None):
        """PAPER: chạm SL 8% → đóng ở giá SL. REAL: SL nằm trên sàn, sync_real dọn."""
        with self._lock:
            if self._data["mode"] != "PAPER":
                return
            held = dict(self._data["positions"])
        for s, p in held.items():
            px = (prices or {}).get(s) or self._price(s)
            if 0 < px <= p["sl"]:
                self._close(s, p, p["sl"], "PAPER", reason="SL")
                with self._lock:
                    self._data["blocked"] = sorted(set(self._data["blocked"]) | {s})
                    self._persist()

    def run_once(self):
        now_ms = int(self._now() * 1000)
        last_closed_open = (now_ms // BAR_MS) * BAR_MS - BAR_MS
        with self._lock:
            if self._data["last_bar"] >= last_closed_open:
                return {"state": "waiting"}
        frames = self._frames(now_ms)
        if any(len(f) < 250 for f in frames.values()):
            raise RuntimeError("Thiếu dữ liệu nến 4h để tính tín hiệu")
        bar = int(min(f.index[-1].value // 1_000_000 for f in frames.values()))
        if bar < last_closed_open:
            return {"state": "stale_data"}
        common = None
        for f in frames.values():
            common = f.index if common is None else common.intersection(f.index)
        frames = {s: f.loc[common] for s, f in frames.items()}
        decision = self.strategy.decision(frames)
        prices = {s: self._price(s) for s in self.universe}
        self.check_stops(prices)
        with self._lock:
            mode = self._data["mode"]
            held = dict(self._data["positions"])
            # Coin bị SL phải chờ tín hiệu tắt rồi bật lại (giống backtest)
            self._data["blocked"] = [s for s in self._data["blocked"] if decision.get(s, 0.0) > 0]
            blocked = set(self._data["blocked"])
        # đóng trước, mở sau (giải phóng vốn)
        for s in self.universe:
            if s in held and decision.get(s, 0.0) <= 0:
                self._close(s, held[s], prices[s], mode)
        with self._lock:
            n = len(self.universe)
            lev = int(self._data["leverage"])
            base = self._equity_paper(prices) if mode == "PAPER" else self._data["real_capital"]
            margin = base / n
        for s in self.universe:
            with self._lock:
                already = s in self._data["positions"]
            if decision.get(s, 0.0) > 0 and not already and s not in blocked and prices[s] > 0:
                self._open(s, margin, lev, prices[s], mode)
        with self._lock:
            self._data["last_bar"] = bar
            self._data["last_signal"] = {s: float(v) for s, v in decision.items()}
            if mode == "PAPER":
                self._data["equity"] = (self._data["equity"] + [[now_ms, round(self._equity_paper(prices), 4)]])[-1500:]
            self._data["updated_at"] = self._now()
            self._data["error"] = ""
            self._persist()
        return {"state": "decided", "bar": bar, "signal": decision}

    def _open(self, symbol, margin, lev, price, mode):
        stop = float(self._data.get("stop_pct", STOP_PCT))
        if mode == "PAPER":
            fill = price * (1 + SLIP)
            notional = margin * lev
            qty = notional / fill
            fee = notional * FEE
            with self._lock:
                if margin + fee > self._data["paper_cash"] + 1e-9:
                    return
                self._data["paper_cash"] -= margin + fee
                self._data["positions"][symbol] = {"qty": qty, "entry": fill, "margin": margin, "lev": lev,
                                                   "sl": fill * (1 - stop), "opened_at": self._now()}
                self._event("open", f"PAPER LONG {symbol} {lev}x @ {fill:.6g} (ký quỹ ${margin:.2f}, SL {fill*(1-stop):.6g})")
            return
        if self.open_callback is None:
            return
        res = self.open_callback(symbol, margin, lev, stop) or {}
        with self._lock:
            if res.get("ok"):
                self._data["positions"][symbol] = {"qty": _f(res["qty"]), "entry": _f(res["entry"]), "margin": margin,
                                                   "lev": lev, "opened_at": self._now(), "sl": _f(res.get("sl"))}
                self._event("open", f"REAL LONG {symbol} qty={res['qty']} @ {res['entry']}")
            else:
                self._event("skip", f"REAL {symbol} không vào: {res.get('error', 'lỗi')}")

    def _close(self, symbol, pos, price, mode, reason="signal"):
        if mode == "PAPER":
            fill = price * (1 - SLIP)
            gross = pos["qty"] * (fill - pos["entry"])
            fee = pos["qty"] * fill * FEE
            pnl = gross - fee - pos["qty"] * pos["entry"] * FEE
            with self._lock:
                self._data["paper_cash"] += max(0.0, pos["margin"] + gross - fee)
                self._data["positions"].pop(symbol, None)
                self._data["closed"] = (self._data["closed"] + [{"symbol": symbol, "mode": "PAPER", "entry": pos["entry"],
                                        "exit": fill, "pnl": round(pnl, 4), "opened_at": pos["opened_at"],
                                        "closed_at": self._now(), "reason": reason}])[-1000:]
                self._event("close", f"PAPER đóng {symbol} ({reason}) @ {fill:.6g} PnL {pnl:+.2f}")
            return
        res = (self.close_callback(symbol, pos) if self.close_callback else {"ok": False, "error": "chưa nối"}) or {}
        with self._lock:
            if res.get("ok"):
                exitp = _f(res.get("exit"), price)
                pnl = (exitp - pos["entry"]) * pos["qty"] - (exitp + pos["entry"]) * pos["qty"] * FEE
                self._data["positions"].pop(symbol, None)
                self._data["closed"] = (self._data["closed"] + [{"symbol": symbol, "mode": "REAL", "entry": pos["entry"],
                                        "exit": exitp, "pnl": round(pnl, 4), "opened_at": pos["opened_at"],
                                        "closed_at": self._now(), "note": res.get("note", "")}])[-1000:]
                self._event("close", f"REAL đóng {symbol} PnL ước tính {pnl:+.2f}")
            else:
                self._event("error", f"REAL đóng {symbol} lỗi: {res.get('error')} — thử lại nến sau")

    def sync_real(self, position_fn):
        """REAL: vị thế đã mất trên sàn (SL khẩn cấp/đóng tay) → bỏ khỏi danh sách."""
        with self._lock:
            if self._data["mode"] != "REAL":
                return
            held = dict(self._data["positions"])
        for s, p in held.items():
            try:
                amt = _f((position_fn(s) or {}).get("positionAmt"))
            except Exception:
                continue
            if amt <= 0:
                with self._lock:
                    self._data["positions"].pop(s, None)
                    # Giống PAPER: coin mất vị thế (thường do SL) chờ tín hiệu reset mới vào lại
                    self._data["blocked"] = sorted(set(self._data["blocked"]) | {s})
                    self._data["closed"] = (self._data["closed"] + [{"symbol": s, "mode": "REAL", "entry": p["entry"],
                                            "exit": 0.0, "pnl": 0.0, "opened_at": p["opened_at"], "closed_at": self._now(),
                                            "note": "đóng trên sàn (SL khẩn cấp/tay), PnL xem Binance"}])[-1000:]
                    self._event("close", f"REAL {s} đã đóng trên sàn")
                    self._persist()
