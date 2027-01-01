"""AutoPilot v2: LONG + SHORT theo xu hướng, 10 coin, nến 4h, chia vốn theo rủi ro.

Khớp với autopilot_v2_dd_research.py (sizing "risk", cap 0.5):
- LONG khi EMA50 > EMA200, ADX(14) > 20 và BTC trên EMA200. SHORT khi ngược lại
  (EMA50 < EMA200, ADX > 20, BTC dưới EMA200). Tín hiệu tính trên nến 4h ĐÃ ĐÓNG.
- SL ban đầu cách giá vào 4×ATR (tối đa 18%). Mỗi nến 4h, SL dời theo giá: 3×ATR
  dưới đỉnh nến (LONG) hoặc trên đáy nến (SHORT), chỉ dời theo hướng có lợi.
- Vào lệnh cần ADX > 20. Đã vào thì GIỮ tới khi EMA đảo chiều hoặc BTC đổi phe (ADX tụt
  dưới 20 không còn làm đóng lệnh: backtest cho thấy kiểu thoát đó gây phần lớn lệnh lỗ).
- Dính SL thì chờ tín hiệu chiều đó tắt rồi bật lại mới vào lại. Lệnh lỗ xong, coin nghỉ
  6 nến 4h (1 ngày) mới được vào lại (autopilot_v2_loss_research.py).
- Khối lượng: lệnh dính SL mất đúng risk_pct vốn (mặc định 1%); giá trị lệnh tối đa
  50% vốn mỗi coin. Đòn bẩy sàn cố định 5x, chỉ để giảm ký quỹ; rủi ro do risk_pct quyết định.
- Nhồi lệnh (pyramid, bật mặc định): lệnh đang lời thêm ADD_ATR×ATR (tính từ lần vào gần nhất,
  giá đóng nến) thì vào thêm 1 phần cùng cỡ rủi ro, tối đa MAX_UNITS phần; SL cả lệnh kéo về
  giá vào thêm − 4×ATR (không bao giờ nới). autopilot_v4_research.py: chọn trên TRAIN.
- Trần rủi ro mở (MAX_OPEN_RISK = 12% vốn): tổng tiền mất nếu MỌI SL cùng bị chạm. Lệnh mới
  hoặc lệnh nhồi làm vượt trần thì bỏ qua. Backtest có lúc rủi ro mở lên 27%; trần này đứng đầu
  TRAIN trong autopilot_v5_dd_research.py và giữ lợi nhuận TEST gần như nguyên.
- Chỉ chạy REAL (tiền thật). Vốn = số dư ký quỹ ví Futures (tự lấy), hoặc số người dùng nhập.
- Đòn bẩy sàn chọn 2–20x (mặc định 5x). Đòn bẩy chỉ đổi tiền ký quỹ mỗi lệnh; lời/lỗ do % rủi ro
  quyết định. SL luôn đặt trước giá thanh lý: khoảng cách SL tối đa = min(18%, 0.9/đòn bẩy), nên
  đòn bẩy > 5x làm SL gần hơn backtest gốc (bảng BACKTEST_LEV).
- Lọc quá đà (OVEREXT, chỉ cho lệnh MỚI, không ảnh hưởng nhồi lệnh): chỉ vào SHORT khi trong 12 nến
  4h gần nhất có nến chạm lên EMA50 (LONG: có nến chạm xuống EMA50). Giá đã rơi/bơm xa mà chưa hồi về
  EMA50 thì chờ, nến sau xét lại. autopilot_v8_overext_research.py: chọn trên TRAIN, qua cổng TEST ở 20x.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from contextlib import nullcontext

import numpy as np

import overext_filter
import strategy_lab as lab
from autopilot import BAR_MS, CHECK_SEC, FEE, SLIP, _f, closed_frame

logger = logging.getLogger(__name__)

PERSISTENCE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "autopilot_v2.json")
UNIVERSE = tuple(lab.SYMBOLS)
KLINE_LIMIT = 1000
MIN_BARS = 400
FAST, SLOW, ADX_MIN, BTC_MA = 50, 200, 20.0, 200
STOP_ATR, TRAIL_ATR = 4.0, 3.0
LOSS_COOLDOWN_BARS = 6
ADD_ATR, MAX_UNITS = 1.0, 2
MAX_OPEN_RISK = 0.12
# Vốn nhỏ: lệnh tính theo rủi ro < lệnh tối thiểu của sàn → cho nâng lên lệnh tối thiểu,
# miễn lệnh nâng dính SL không mất quá MIN_LOT_MAX_RISK vốn.
MIN_LOT_MAX_RISK = 0.03
LEVERAGE = 5                        # mặc định
LEVERAGE_CHOICES = (2, 3, 5, 8, 10, 15, 20)
MAX_STOP_DIST = 0.18                # backtest: SL xa nhất 18%
NOTIONAL_CAP = 0.5                  # giá trị lệnh tối đa / vốn, mỗi coin
RISK_CHOICES = (0.005, 0.006, 0.008, 0.01, 0.015, 0.02, 0.025, 0.03)
# Lọc quá đà cho lệnh mới (autopilot_v8_overext_research.py, ứng viên 20x chọn trên TRAIN).
OVEREXT = {"kind": "pullback", "n": 50, "L": 12, "p": 0}
# autopilot_v2_dd_research.py, TEST 07/2025–11/2026 (BTC −47%), $200
# TEST 07/2025–11/2026 (BTC −47%), $200. "pyramid": autopilot_v4_research.py (nhồi 1 lần, +1×ATR);
# "flat": autopilot_v2_loss_research.py (không nhồi). Quá khứ không đảm bảo tương lai.
# Bảng này có trước lọc quá đà (OVEREXT), harness v4 khác, chưa tính lọc.
BACKTEST = {"period": "07/2025–11/2026", "capital": 200, "knob": "risk",
            "pyramid": [{"risk": 0.5, "ret": 84.9, "dd": 20.5}, {"risk": 0.6, "ret": 105.4, "dd": 24.2},
                        {"risk": 0.8, "ret": 149.2, "dd": 31.1}, {"risk": 1.0, "ret": 195.3, "dd": 37.6},
                        {"risk": 1.5, "ret": 298.9, "dd": 51.6}],
            "flat": [{"risk": 0.5, "ret": 43.3, "dd": 12.6}, {"risk": 1.0, "ret": 95.5, "dd": 23.9},
                     {"risk": 1.5, "ret": 149.2, "dd": 34.0}]}
# Rủi ro 1%, nhồi lệnh, trần 12%, lọc quá đà OVEREXT; SL tối đa min(18%, 0.9/đòn bẩy). TRAIN = trước 07/2025.
# autopilot_v8_overext_research.py (chưa lọc: 20x TEST +258.3%/DD 50.0%, TRAIN −4.8%/DD 49.8%).
BACKTEST_LEV = [{"lev": 5, "ret": 264.7, "dd": 32.1, "train_ret": 138.1, "train_dd": 24.5},
                {"lev": 8, "ret": 262.8, "dd": 32.1, "train_ret": 123.9, "train_dd": 25.4},
                {"lev": 10, "ret": 274.4, "dd": 32.5, "train_ret": 135.5, "train_dd": 27.5},
                {"lev": 15, "ret": 273.2, "dd": 38.7, "train_ret": 133.3, "train_dd": 38.2},
                {"lev": 20, "ret": 328.4, "dd": 44.7, "train_ret": 85.3, "train_dd": 38.8}]


def signals(frames):
    """frames: {symbol: DataFrame nến đã đóng, cùng index}.
    Trả về (sig, info): sig = tín hiệu VÀO (1/-1/0); info[s]["keep"] = chiều được GIỮ."""
    btc = frames["BTCUSDT"]["close"].to_numpy(float)
    btc_up = btc[-1] > lab.ema(btc, BTC_MA)[-1]
    btc_dn = btc[-1] < lab.ema(btc, BTC_MA)[-1]
    sig, info = {}, {}
    for s, f in frames.items():
        h, l, c = (f[k].to_numpy(float) for k in ("high", "low", "close"))
        fast, slow = lab.ema(c, FAST)[-1], lab.ema(c, SLOW)[-1]
        strong = lab.adx(h, l, c)[-1] > ADX_MIN
        atr = float(lab.atr(h, l, c)[-1])
        bl, bs = overext_filter.block_masks(h, l, c, **OVEREXT)
        keep = 1 if (fast > slow and btc_up) else (-1 if (fast < slow and btc_dn) else 0)
        sig[s] = keep if strong else 0
        info[s] = {"high": float(h[-1]), "low": float(l[-1]), "close": float(c[-1]), "atr": atr, "keep": keep,
                   "no_long": bool(bl[-1]), "no_short": bool(bs[-1])}
    return sig, info


class AutoPilotV2Service:
    def __init__(self, exchange, *, open_callback=None, close_callback=None, move_stop_callback=None,
                 add_callback=None, position_fn=None, equity_fn=None, default_mode="REAL", can_trade_fn=None, now_fn=time.time, persistence_file=PERSISTENCE_FILE,
                 capital_share_fn=None, control_lock=None):
        self.exchange = exchange
        self.open_callback = open_callback
        self.close_callback = close_callback
        self.move_stop_callback = move_stop_callback
        self.add_callback = add_callback
        self.equity_fn = equity_fn
        self.can_trade_fn = can_trade_fn
        self.control_lock = control_lock
        self.capital_share_fn = capital_share_fn   # phần vốn v2 được dùng (1 − % vốn BAB)
        self._share_last = 1.0
        self._equity_cache = (0.0, 0.0)
        self.default_mode = default_mode
        self.position_fn = position_fn
        self._now = now_fn
        self._file = persistence_file
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self.universe = UNIVERSE
        self._data = {"enabled": False, "mode": default_mode, "paper_capital": 200.0, "paper_cash": 200.0,
                      "real_capital": 0.0, "risk_pct": 0.01, "leverage": LEVERAGE, "blocked": {}, "cool_until": {}, "pyramid": True, "min_lot": True,
                      "positions": {}, "closed": [], "events": [], "equity": [],
                      "last_bar": 0, "last_signal": {}, "last_plan": {}, "updated_at": 0.0, "error": ""}
        self._load()
        if default_mode == "REAL" and self._data["mode"] != "REAL":
            # PAPER cũ chưa từng được xác nhận cho lệnh thật. Chuyển dữ liệu về
            # REAL nhưng luôn tắt để người dùng phải xác nhận rõ ràng trước khi bật.
            n = len(self._data["positions"])
            self._data.update(enabled=False, mode="REAL", positions={}, blocked={}, cool_until={}, equity=[], last_bar=0)
            self._event("mode", f"Bỏ PAPER, chạy REAL (xóa {n} lệnh giấy)")
            self._persist()

    # ---------------- persistence ----------------
    def _load(self):
        try:
            with open(self._file, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            if not isinstance(saved, dict):
                raise ValueError("state must be a JSON object")
            if "enabled" in saved and not isinstance(saved["enabled"], bool):
                raise ValueError("enabled must be true/false")
            if "mode" in saved and saved["mode"] not in ("PAPER", "REAL"):
                raise ValueError("mode must be PAPER or REAL")
            for key, default in self._data.items():
                if key not in saved or key in ("enabled", "mode"):
                    continue
                value = saved[key]
                if isinstance(default, float):
                    valid = isinstance(value, (int, float)) and not isinstance(value, bool)
                else:
                    valid = isinstance(value, type(default))
                if not valid:
                    raise ValueError(f"{key} has invalid type")
            for k in self._data:
                if k in saved:
                    self._data[k] = saved[k]
        except FileNotFoundError:
            self._data["enabled"] = False
        except Exception as exc:
            self._data["enabled"] = False
            logger.warning("[AutoPilotV2] load failed; trading remains disabled: %s", exc)

    def _persist(self):
        try:
            os.makedirs(os.path.dirname(self._file), exist_ok=True)
            tmp = self._file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False)
            os.replace(tmp, self._file)
        except Exception as exc:
            logger.warning("[AutoPilotV2] persist failed: %s", exc)

    def _event(self, kind, msg):
        self._data["events"] = (self._data["events"] + [{"ts": self._now(), "kind": kind, "msg": msg}])[-200:]
        logger.info("[AutoPilotV2] %s: %s", kind, msg)

    # ---------------- public ----------------
    def owned_symbols(self) -> set:
        with self._lock:
            return set(self._data["positions"]) if self._data["mode"] == "REAL" else set()

    def snapshot(self):
        with self._lock:
            d = copy.deepcopy(self._data)
        closed = d["closed"]
        n = len(closed)
        wins = sum(1 for c in closed if c["pnl"] > 0)
        d["stats"] = {"trades": n, "wins": wins, "win_rate": round(wins / n * 100, 1) if n else 0.0,
                      "realized": round(sum(c["pnl"] for c in closed), 4)}
        d["universe"] = list(self.universe)
        bt = dict(BACKTEST)
        bt["rows"] = BACKTEST["pyramid" if d.get("pyramid") else "flat"]
        d["backtest"] = bt
        d["version"] = "v2"
        d["max_open_risk"] = MAX_OPEN_RISK
        d["min_lot_max_risk"] = MIN_LOT_MAX_RISK
        if d.get("mode") == "REAL":
            base = self._real_base()
            d["sizing"] = {"base": round(base, 2), "auto": not (d.get("real_capital") or 0) > 0,
                           "risk_pct": d.get("risk_pct"), "loss_per_trade": round(base * float(d.get("risk_pct") or 0), 2),
                           "leverage": d.get("leverage"), "full_base": round(self.full_base(), 2),
                           "share": round(self._capital_share(), 4)}
        d["backtest_lev"] = BACKTEST_LEV
        d["leverage_choices"] = list(LEVERAGE_CHOICES)
        d["max_stop_pct"] = round(min(MAX_STOP_DIST, 0.9 / int(d.get("leverage") or LEVERAGE)) * 100, 1)
        d["capital_auto"] = not (d.get("real_capital") or 0) > 0
        return d

    def entry_enabled(self) -> bool:
        """Return whether a final REAL entry submission is still authorized."""
        with self._lock:
            return bool(self._data["enabled"]) and self._data["mode"] == "REAL"

    def set_config(self, *, enabled=None, mode=None, real_capital=None, paper_capital=None, risk_pct=None,
                   pyramid=None, leverage=None, min_lot=None, confirm=False):
        # The bot passes its final-submit lock here. A disable either wins before
        # the final guard, or waits until an already-authorized submit finishes.
        with (self.control_lock if self.control_lock is not None else nullcontext()):
            return self._set_config(
                enabled=enabled, mode=mode, real_capital=real_capital,
                paper_capital=paper_capital, risk_pct=risk_pct,
                pyramid=pyramid, leverage=leverage, min_lot=min_lot,
                confirm=confirm,
            )

    def _set_config(self, *, enabled=None, mode=None, real_capital=None, paper_capital=None, risk_pct=None,
                    pyramid=None, leverage=None, min_lot=None, confirm=False):
        with self._lock:
            if min_lot is not None:
                self._data["min_lot"] = bool(min_lot)
                self._event("min_lot", ("BẬT" if min_lot else "TẮT") + f" nâng lên lệnh tối thiểu sàn (lỗ tối đa {MIN_LOT_MAX_RISK*100:.0f}% vốn/lệnh)")
            if leverage is not None:
                lev = int(_f(leverage))
                if lev not in LEVERAGE_CHOICES:
                    return {"ok": False, "error": "Đòn bẩy chỉ " + ", ".join(f"{x}x" for x in LEVERAGE_CHOICES)}
                if lev != self._lev():
                    self._data["leverage"] = lev
                    self._event("leverage", f"Đòn bẩy {lev}x cho lệnh mới (SL xa nhất {self._max_dist()*100:.1f}%)")
            if pyramid is not None:
                self._data["pyramid"] = bool(pyramid)
                self._event("pyramid", "BẬT nhồi lệnh" if pyramid else "TẮT nhồi lệnh")
            if risk_pct is not None:
                r = round(_f(risk_pct), 4)
                if r > 0.05:            # cho phép gửi 1 (=1%) hoặc 0.01
                    r = round(r / 100, 4)
                if r not in RISK_CHOICES:
                    return {"ok": False, "error": "Rủi ro mỗi lệnh chỉ 0.5%, 0.6%, 0.8%, 1%, 1.5%, 2%, 2.5% hoặc 3%"}
                self._data["risk_pct"] = r
            if mode is not None and mode != self._data["mode"]:
                if mode not in ("PAPER", "REAL"):
                    return {"ok": False, "error": "mode phải là PAPER hoặc REAL"}
                if mode == "PAPER" and self.default_mode == "REAL":
                    return {"ok": False, "error": "AutoPilot v2 chỉ chạy REAL"}
                if self._data["positions"]:
                    return {"ok": False, "error": "Đang có vị thế AutoPilot v2, tắt và đóng hết trước khi đổi chế độ"}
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
                self._data["equity"] = []
            if enabled is not None:
                if bool(enabled) and self._data["mode"] == "REAL" and not confirm:
                    return {"ok": False, "error": "Cần xác nhận REAL để bật lệnh kiếm tiền"}
                self._data["enabled"] = bool(enabled)
                self._event("toggle", "BẬT" if enabled else "TẮT (vị thế đang mở vẫn giữ SL)")
            self._persist()
            return {"ok": True, **{k: self._data[k] for k in ("enabled", "mode", "real_capital", "paper_capital", "risk_pct", "pyramid", "leverage", "min_lot")}}

    def start(self):
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(target=self._worker, name="autopilot-v2", daemon=True)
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
                    has_positions = bool(self._data["positions"])
                self.check_stops()
                if self.position_fn:
                    self.sync_real(self.position_fn)
                # Turning entries off never abandons owned positions: continue
                # trend reconciliation and exchange-stop maintenance until flat.
                if on or has_positions:
                    self.run_once()
            except Exception as exc:
                logger.warning("[AutoPilotV2] worker error: %s", exc)
                with self._lock:
                    self._data["error"] = str(exc)[:200]
                    self._persist()
            self._stop.wait(CHECK_SEC)

    def _price(self, symbol):
        return _f(self.exchange.get_ticker_price(symbol))

    def _lev(self):
        return int(self._data.get("leverage") or LEVERAGE)

    def _max_dist(self):
        """SL xa nhất: như backtest (18%) nhưng luôn trước giá thanh lý của đòn bẩy đã chọn."""
        return min(MAX_STOP_DIST, 0.9 / self._lev())

    def full_base(self):
        """Vốn REAL: số người dùng nhập, hoặc (0) số dư ký quỹ ví Futures."""
        cap = float(self._data["real_capital"] or 0)
        if cap > 0:
            return cap
        if self.equity_fn is None:
            return 0.0
        ts, val = self._equity_cache
        if self._now() - ts < 60:          # dashboard poll 5s: không gọi Binance mỗi lần
            return val
        try:
            val = max(0.0, _f(self.equity_fn()))
            self._equity_cache = (self._now(), val)
            return val
        except Exception as exc:
            logger.warning("[AutoPilotV2] equity fetch failed: %s", exc)
            return val
    def _capital_share(self):
        """Phần vốn của v2 (0–1). Lỗi → dùng giá trị tốt gần nhất."""
        if self.capital_share_fn is None:
            return 1.0
        try:
            self._share_last = min(1.0, max(0.0, float(self.capital_share_fn())))
        except Exception as exc:
            logger.warning("[AutoPilotV2] capital share failed: %s", exc)
        return self._share_last
    def _real_base(self):
        """Vốn REAL v2 sau khi chia cho BAB: full_base × phần vốn."""
        return self.full_base() * self._capital_share()

    def _base(self, mode, prices):
        return self._equity_paper(prices) if mode == "PAPER" else self._real_base()

    def _open_risk(self, prices, base, extra=None):
        """Tổng lỗ (tỷ lệ vốn) nếu mọi SL bị chạm từ giá hiện tại. extra = {symbol: vị thế thử}."""
        if base <= 0:
            return 1.0
        book = dict(self._data["positions"])
        book.update(extra or {})
        total = 0.0
        for s, p in book.items():
            px = prices.get(s) or p["entry"]
            total += p["qty"] * max(0.0, p["side"] * (px - p["stop"]))
        return total / base

    def _equity_paper(self, prices):
        eq = self._data["paper_cash"]
        for s, p in self._data["positions"].items():
            eq += p["side"] * p["qty"] * (prices.get(s, p["entry"]) - p["entry"])
        return eq

    def check_stops(self, prices=None):
        """PAPER: chạm SL → đóng ở giá SL. REAL: SL nằm trên sàn, sync_real dọn."""
        with self._lock:
            if self._data["mode"] != "PAPER":
                return
            held = copy.deepcopy(self._data["positions"])
        for s, p in held.items():
            px = (prices or {}).get(s) or self._price(s)
            if px > 0 and ((p["side"] > 0 and px <= p["stop"]) or (p["side"] < 0 and px >= p["stop"])):
                self._close(s, p, p["stop"], "PAPER", reason="SL")
                with self._lock:
                    self._data["blocked"][s] = p["side"]
                    self._persist()

    def run_once(self):
        now_ms = int(self._now() * 1000)
        last_closed_open = (now_ms // BAR_MS) * BAR_MS - BAR_MS
        with self._lock:
            if self._data["last_bar"] >= last_closed_open:
                return {"state": "waiting"}
            real = self._data["mode"] == "REAL"
        # Bot Pause: không chốt nến này, để khi Resume vẫn vào được lệnh của nến hiện tại
        if real and self.can_trade_fn is not None and not self.can_trade_fn():
            return {"state": "paused"}
        frames = {s: closed_frame(self.exchange.get_klines(s, "4h", limit=KLINE_LIMIT), now_ms) for s in self.universe}
        if any(len(f) < MIN_BARS for f in frames.values()):
            raise RuntimeError("Thiếu dữ liệu nến 4h để tính tín hiệu")
        bar = int(min(f.index[-1].value // 1_000_000 for f in frames.values()))
        if bar < last_closed_open:
            return {"state": "stale_data"}
        common = None
        for f in frames.values():
            common = f.index if common is None else common.intersection(f.index)
        frames = {s: f.loc[common] for s, f in frames.items()}
        sig, info = signals(frames)
        prices = {s: self._price(s) for s in self.universe}
        self.check_stops(prices)
        with self._lock:
            mode = self._data["mode"]
            held = copy.deepcopy(self._data["positions"])
        # 1) vị thế đang giữ: mất tín hiệu → đóng; còn → dời SL theo nến vừa đóng
        for s, p in held.items():
            side, px, bi = p["side"], prices[s], info[s]
            if bi.get("keep", sig.get(s, 0)) != side:
                self._close(s, p, px, mode, reason="xu hướng đảo", loss_bar=bar)
                continue
            if p.get("bar", 0) >= bar:
                continue
            new = max(p["stop"], bi["high"] - TRAIL_ATR * bi["atr"]) if side > 0 else \
                min(p["stop"], bi["low"] + TRAIL_ATR * bi["atr"])
            with self._lock:
                pyr = bool(self._data.get("pyramid", True))
                entries_on = bool(self._data["enabled"]) or mode == "PAPER"
                risk_now = float(self._data["risk_pct"])
                base_now = self._base(mode, prices)
            last_add = p.get("last_add", p["entry"])
            if (entries_on and pyr and p.get("units", 1) < MAX_UNITS and bi["atr"] > 0 and base_now > 0
                    and side * (bi["close"] - last_add) >= ADD_ATR * bi["atr"]
                    and not ((side > 0 and px <= new) or (side < 0 and px >= new))):
                dist = min(STOP_ATR * bi["atr"] / bi["close"], self._max_dist())
                add_stop = bi["close"] * (1 - side * dist)
                with_add = max(new, add_stop) if side > 0 else min(new, add_stop)
                if not ((side > 0 and px <= with_add) or (side < 0 and px >= with_add)):
                    notional = min(risk_now / dist, NOTIONAL_CAP) * base_now
                    trial = {**p, "qty": p["qty"] + notional / px, "stop": with_add}
                    with self._lock:
                        heat = self._open_risk(prices, base_now, {s: trial})
                    if heat > MAX_OPEN_RISK:
                        with self._lock:
                            self._event("skip", f"Nhồi {s} bỏ qua: rủi ro mở {heat*100:.1f}% > trần {MAX_OPEN_RISK*100:.0f}%")
                    elif self._add(s, p, notional, px, with_add, mode, bi["close"]):
                        continue
                # không nhồi được → chỉ dời SL theo trailing như bình thường
            if abs(new - p["stop"]) / p["stop"] < 0.001:
                continue
            if (side > 0 and px <= new) or (side < 0 and px >= new):
                self._close(s, p, px, mode, reason="trailing (giá đã qua SL mới)", loss_bar=bar)
                with self._lock:
                    self._data["blocked"][s] = side
                continue
            self._move_stop(s, p, new, mode)
        # 2) mở khóa coin đã dính SL khi tín hiệu chiều đó tắt
        with self._lock:
            self._data["blocked"] = {s: b for s, b in self._data["blocked"].items() if sig.get(s, 0) == b}
            blocked = dict(self._data["blocked"])
            cool = {k: v for k, v in self._data["cool_until"].items() if v > bar}
            self._data["cool_until"] = cool
            risk = float(self._data["risk_pct"])
            base = self._base(mode, prices)
        # Kế hoạch cỡ lệnh từng coin (hiện trên web): SL %, giá trị lệnh, ký quỹ, lỗ nếu dính SL
        plan = {}
        lev_now = self._lev()
        for s in self.universe:
            if prices.get(s, 0) <= 0 or info[s]["atr"] <= 0:
                continue
            d_ = min(STOP_ATR * info[s]["atr"] / prices[s], self._max_dist())
            n_ = min(risk / d_, NOTIONAL_CAP) * base if base > 0 else 0.0
            plan[s] = {"signal": int(sig.get(s, 0)), "sl_pct": round(d_ * 100, 2), "notional": round(n_, 2),
                       "margin": round(n_ / lev_now, 2), "loss": round(n_ * d_, 2),
                       "min_lot_cap": round((MIN_LOT_MAX_RISK / d_) * base, 2) if base > 0 else 0.0}
        with self._lock:
            self._data["last_plan"] = plan
        # 3) vào lệnh mới
        for s in self.universe:
            want = sig.get(s, 0)
            with self._lock:
                already = s in self._data["positions"]
                entries_on = bool(self._data["enabled"]) or mode == "PAPER"
            if not entries_on or not want or already or blocked.get(s) == want or s in cool or prices[s] <= 0 or base <= 0:
                continue
            if info[s].get("no_long" if want > 0 else "no_short"):
                with self._lock:
                    self._event("skip", f"{s} chờ {'LONG' if want > 0 else 'SHORT'}: giá đã chạy xa theo chiều lệnh (lọc quá đà)")
                continue
            dist = min(STOP_ATR * info[s]["atr"] / prices[s], self._max_dist())
            if dist <= 0:
                continue
            notional = min(risk / dist, NOTIONAL_CAP) * base
            trial = {"side": want, "qty": notional / prices[s], "entry": prices[s],
                     "stop": prices[s] * (1 - want * dist)}
            with self._lock:
                heat = self._open_risk(prices, base, {s: trial})
            if heat > MAX_OPEN_RISK:
                with self._lock:
                    self._event("skip", f"{s} bỏ qua: rủi ro mở {heat*100:.1f}% > trần {MAX_OPEN_RISK*100:.0f}%")
                continue
            max_notional = (MIN_LOT_MAX_RISK / dist) * base if self._data.get("min_lot", True) else None
            self._open(s, want, notional, prices[s], dist, mode, bar, max_notional=max_notional)
        with self._lock:
            self._data["last_bar"] = bar
            self._data["last_signal"] = {s: int(v) for s, v in sig.items()}
            if mode == "PAPER":
                self._data["equity"] = (self._data["equity"] + [[now_ms, round(self._equity_paper(prices), 4)]])[-1500:]
            self._data["updated_at"] = self._now()
            self._data["error"] = ""
            self._persist()
        return {"state": "decided", "bar": bar, "signal": sig}

    def _open(self, symbol, side, notional, price, dist, mode, bar, max_notional=None):
        label = "LONG" if side > 0 else "SHORT"
        lev = self._lev()
        if mode == "PAPER":
            fill = price * (1 + side * SLIP)
            qty = notional / fill
            margin = notional / lev
            fee = notional * FEE
            stop = fill * (1 - side * dist)
            with self._lock:
                used = sum(p["margin"] for p in self._data["positions"].values())
                if used + margin > self._equity_paper({symbol: price}) + 1e-9:
                    self._event("skip", f"PAPER {symbol}: không đủ ký quỹ")
                    return
                self._data["paper_cash"] -= fee
                self._data["positions"][symbol] = {"side": side, "qty": qty, "entry": fill, "stop": stop,
                                                   "notional": notional, "margin": margin, "lev": lev,
                                                   "fee_open": fee, "bar": bar, "opened_at": self._now(),
                                                   "units": 1, "last_add": fill}
                self._event("open", f"PAPER {label} {symbol} @ {fill:.6g} · giá trị ${notional:.2f} · SL {stop:.6g}")
            return
        with self._lock:
            if not self._data["enabled"]:
                self._event("skip", f"REAL {symbol} không vào: công tắc kiếm tiền đang TẮT")
                return
        if self.open_callback is None:
            return
        stop = price * (1 - side * dist)
        res = (self.open_callback(symbol, label, notional, lev, stop, max_notional=max_notional)
               if max_notional else self.open_callback(symbol, label, notional, lev, stop)) or {}
        with self._lock:
            if res.get("ok"):
                self._data["positions"][symbol] = {"side": side, "qty": _f(res["qty"]), "entry": _f(res["entry"]),
                                                   "stop": _f(res.get("sl"), stop),
                                                   "notional": _f(res["qty"]) * _f(res["entry"]),
                                                   "margin": _f(res["qty"]) * _f(res["entry"]) / lev, "lev": lev,
                                                   "bar": bar, "opened_at": self._now(),
                                                   "units": 1, "last_add": _f(res["entry"])}
                self._event("open", f"REAL {label} {symbol} qty={res['qty']} @ {res['entry']}")
            else:
                self._event("skip", f"REAL {symbol} không vào: {res.get('error', 'lỗi')}")

    def _add(self, symbol, pos, notional, price, new_stop, mode, ref_close):
        """Nhồi thêm 1 phần. True = đã thêm và đã đặt SL mới cho cả lệnh."""
        side = pos["side"]
        label = "LONG" if side > 0 else "SHORT"
        lev = int(pos.get("lev") or self._lev())   # nhồi dùng đúng đòn bẩy của lệnh đang mở
        if mode == "PAPER":
            fill = price * (1 + side * SLIP)
            qty = notional / fill
            margin = notional / lev
            fee = notional * FEE
            with self._lock:
                cur = self._data["positions"].get(symbol)
                if cur is None:
                    return False
                used = sum(p["margin"] for p in self._data["positions"].values())
                if used + margin > self._equity_paper({symbol: price}) + 1e-9:
                    self._event("skip", f"PAPER nhồi {symbol}: không đủ ký quỹ")
                    return False
                total = cur["qty"] + qty
                cur["entry"] = (cur["entry"] * cur["qty"] + fill * qty) / total
                cur["qty"] = total
                cur["notional"] = cur.get("notional", 0.0) + notional
                cur["margin"] = cur.get("margin", 0.0) + margin
                cur["fee_open"] = cur.get("fee_open", 0.0) + fee
                cur["units"] = cur.get("units", 1) + 1
                cur["last_add"] = ref_close
                cur["stop"] = new_stop
                self._data["paper_cash"] -= fee
                self._event("add", f"PAPER nhồi {label} {symbol} @ {fill:.6g} · thêm ${notional:.2f} · SL cả lệnh {new_stop:.6g}")
            return True
        with self._lock:
            if not self._data["enabled"]:
                self._event("skip", f"REAL nhồi {symbol} bỏ qua: công tắc kiếm tiền đang TẮT")
                return False
        if self.add_callback is None:
            return False
        res = self.add_callback(symbol, label, notional, lev, pos, new_stop) or {}
        with self._lock:
            cur = self._data["positions"].get(symbol)
            if res.get("ok") and cur is not None:
                add_qty, add_px = _f(res["qty"]), _f(res["entry"])
                total = cur["qty"] + add_qty
                cur["entry"] = (cur["entry"] * cur["qty"] + add_px * add_qty) / total if total > 0 else cur["entry"]
                cur["qty"] = total
                cur["notional"] = cur.get("notional", 0.0) + notional
                cur["margin"] = cur.get("margin", 0.0) + notional / lev
                cur["units"] = cur.get("units", 1) + 1
                cur["last_add"] = ref_close
                cur["stop"] = _f(res.get("sl"), new_stop)
                self._event("add", f"REAL nhồi {label} {symbol} qty={add_qty} @ {add_px} · SL cả lệnh {cur['stop']:.6g}")
                return True
            self._event("skip", f"REAL nhồi {symbol} không được: {res.get('error', 'lỗi')}")
            return False

    def _cooldown(self, symbol, loss_bar=None):
        """Lệnh lỗ → coin nghỉ LOSS_COOLDOWN_BARS nến tính từ nến xảy ra lỗ (gọi trong lock)."""
        if loss_bar is None:  # SL chạm giữa nến: nến đang chạy
            loss_bar = (int(self._now() * 1000) // BAR_MS) * BAR_MS
        self._data["cool_until"][symbol] = int(loss_bar) + LOSS_COOLDOWN_BARS * BAR_MS

    def _move_stop(self, symbol, pos, new, mode):
        if mode == "PAPER":
            with self._lock:
                if symbol in self._data["positions"]:
                    self._data["positions"][symbol]["stop"] = new
            return
        if self.move_stop_callback is None:
            return
        res = self.move_stop_callback(symbol, pos, new) or {}
        with self._lock:
            if res.get("ok") and symbol in self._data["positions"]:
                self._data["positions"][symbol]["stop"] = new
                self._event("trail", f"REAL {symbol} dời SL → {new:.6g}")
            elif not res.get("ok"):
                self._event("error", f"REAL {symbol} dời SL lỗi: {res.get('error')}")

    def _close(self, symbol, pos, price, mode, reason="signal", loss_bar=None):
        side = pos["side"]
        if mode == "PAPER":
            fill = price * (1 - side * SLIP)
            gross = side * pos["qty"] * (fill - pos["entry"])
            fee = pos["qty"] * fill * FEE
            pnl = gross - fee - pos.get("fee_open", 0.0)
            with self._lock:
                if self._data["positions"].pop(symbol, None) is None:
                    return
                self._data["paper_cash"] += gross - fee
                if pnl < 0:
                    self._cooldown(symbol, loss_bar)
                self._data["closed"] = (self._data["closed"] + [{
                    "symbol": symbol, "side": side, "mode": "PAPER", "entry": pos["entry"], "exit": fill,
                    "pnl": round(pnl, 4), "opened_at": pos["opened_at"], "closed_at": self._now(),
                    "reason": reason}])[-1000:]
                self._event("close", f"PAPER đóng {'LONG' if side > 0 else 'SHORT'} {symbol} ({reason}) @ {fill:.6g} PnL {pnl:+.2f}")
            return
        res = (self.close_callback(symbol, pos) if self.close_callback else {"ok": False, "error": "chưa nối"}) or {}
        with self._lock:
            if res.get("ok"):
                exitp = _f(res.get("exit"), price)
                pnl = side * (exitp - pos["entry"]) * pos["qty"] - (exitp + pos["entry"]) * pos["qty"] * FEE
                self._data["positions"].pop(symbol, None)
                if pnl < 0:
                    self._cooldown(symbol, loss_bar)
                self._data["closed"] = (self._data["closed"] + [{
                    "symbol": symbol, "side": side, "mode": "REAL", "entry": pos["entry"], "exit": exitp,
                    "pnl": round(pnl, 4), "opened_at": pos["opened_at"], "closed_at": self._now(),
                    "reason": reason, "note": res.get("note", "")}])[-1000:]
                self._event("close", f"REAL đóng {symbol} ({reason}) PnL ước tính {pnl:+.2f}")
            else:
                self._event("error", f"REAL đóng {symbol} lỗi: {res.get('error')} — thử lại nến sau")

    def sync_real(self, position_fn):
        """REAL: vị thế mất trên sàn (SL/đóng tay) → bỏ khỏi danh sách, khóa chiều đó."""
        with self._lock:
            if self._data["mode"] != "REAL":
                return
            held = copy.deepcopy(self._data["positions"])
        for s, p in held.items():
            try:
                amt = _f((position_fn(s) or {}).get("positionAmt"))
            except Exception:
                continue
            if amt * p["side"] <= 0:
                with self._lock:
                    self._data["positions"].pop(s, None)
                    self._data["blocked"][s] = p["side"]
                    if p["side"] * (p.get("stop", p["entry"]) - p["entry"]) < 0:  # SL chưa qua hòa vốn → lỗ
                        self._cooldown(s)
                    self._data["closed"] = (self._data["closed"] + [{
                        "symbol": s, "side": p["side"], "mode": "REAL", "entry": p["entry"], "exit": 0.0,
                        "pnl": 0.0, "opened_at": p["opened_at"], "closed_at": self._now(),
                        "reason": "SL/đóng trên sàn", "note": "PnL xem Binance"}])[-1000:]
                    self._event("close", f"REAL {s} đã đóng trên sàn")
                    self._persist()
