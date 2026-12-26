"""AutoPilot BAB (Betting Against Beta): sleeve trung tính BTC, chạy cạnh AutoPilot v2.
Khớp với strategy_search_v2_research.py (họ F8, Wb=30, k=3, band=2, chia theo beta):
- Mỗi ngày (UTC) tính beta 30 ngày của 25 altcoin so với BTC trên nến ngày ĐÃ ĐÓNG.
- LONG 3 coin beta thấp nhất, SHORT 3 coin beta cao nhất. Coin đã nằm trong chân hôm trước được
  GIỮ khi còn trong top k+band (giảm xoay vòng). Mỗi chân nhân 1/beta trung bình của chân,
  tổng |tỷ trọng| = 1 → sleeve gần trung tính BTC. Beta trung bình chân ≤ 0.05 → phẳng.
- Tín hiệu nến t tính lúc ~00:05 UTC ngày t+1, THỰC THI ~00:05 UTC ngày t+2 (trễ 1 ngày như backtest).
  Chỉ đặt lệnh phần chênh giữa mục tiêu và đang giữ; chênh < 20% thì bỏ qua.
- Mỗi vị thế có SL khẩn cấp STOP_MARKET trên sàn cách min(25%, 0.9/đòn bẩy). Sleeve sụt 30% từ đỉnh
  → đóng hết và TẮT BAB.
- Vốn BAB = % vốn BAB × vốn AutoPilot v2; khi BAB bật, v2 chỉ dùng phần còn lại.
- Mặc định TẮT. Bật cần xác nhận (tiền thật). Tắt = đóng hết vị thế BAB.
Quá khứ không đảm bảo tương lai.
"""
from __future__ import annotations
import copy
import json
import logging
import math
import os
import threading
import time
from datetime import datetime
import numpy as np
import autopilot
from autopilot import closed_frame
from qty_utils import round_qty
logger = logging.getLogger(__name__)
PERSISTENCE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "autopilot_bab.json")
ALTS = tuple(s + "USDT" for s in "DOGE SOL BNB XRP ETH LINK AVAX ADA LTC DOT TRX ATOM NEAR UNI ETC BCH XLM FIL AAVE OP APT INJ SUI ARB 1000PEPE".split())
FACTOR = "BTCUSDT"
DAY_MS = 86_400_000
WB = 30                 # returns in the beta window (needs 31 closes)
K, BAND = 3, 2
MIN_LEG_BETA = 0.05
KLINE_LIMIT = 40
EXEC_GRACE_SEC = 300    # treat 00:00-00:05 UTC as the previous day
CHECK_SEC = autopilot.CHECK_SEC   # 120
REBALANCE_MIN_FRAC = 0.20
STOP_DIST = 0.25        # emergency stop distance, capped by liquidation: min(0.25, 0.9/lev)
MAX_DD = 0.30           # sleeve max loss from peak
PCT_MIN, PCT_MAX, PCT_DEFAULT = 0.10, 0.50, 0.30
LEVERAGE_CHOICES = (1, 2, 3, 4, 5, 8, 10, 15, 20); LEVERAGE_DEFAULT = 3
STOP_RETRIES = 3
ALT_KLINE_RETRIES = 3   # consecutive failed loops (same D) before an alt is skipped
FEE = autopilot.FEE     # 0.0005, PnL estimates only
BACKTEST_NOTE = "Backtest 07/2025-11/2026: 50% v2 + 50% BAB +115%/sụt 17%; BAB riêng +33%/sụt 20%, năm 2026 −3.6%. Quá khứ không đảm bảo tương lai."
FLAT_BETA = "beta trung bình ≤ 0.05"
PCT_MSG = "% vốn BAB chỉ 10%–50%"
LEV_MSG = "Đòn bẩy BAB chỉ 1x–5x"
ENTRY_GATE_MSG = "EntryGate chặn (coin đã có vị thế/lệnh chờ của tính năng khác, hoặc đủ số lệnh)"
SKIP_SMALL = "thay đổi < 20%"
_WEEKDAYS = ("Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật")
# ───────────────────────── pure functions ─────────────────────────
def betas(closes, btc):
    """closes: {symbol: 31 giá đóng}, btc: 31 giá đóng. beta = cov(r_i, r_btc) / var(r_btc)."""
    rb = np.diff(np.log(np.asarray(btc, float)))
    xm = rb - rb.mean()
    den = float(np.sum(xm * xm))
    if not den > 0:
        return {}
    out = {}
    for s, c in closes.items():
        r = np.diff(np.log(np.asarray(c, float)))
        out[s] = float(np.sum(xm * (r - r.mean())) / den)
    return out
def build_legs(betas, prev_long, prev_short, k=K, band=BAND):
    """Port của strategy_search_v2_research.book: LONG k beta thấp, SHORT k beta cao, giữ coin cũ trong top k+band."""
    n = len(betas)
    if n < 2 * k + 2:
        return [], []
    order = sorted(betas, key=lambda s: (betas[s], s))
    b = band if n >= 2 * (k + band) + 2 else 0
    pl, ps = set(prev_long or ()), set(prev_short or ())
    keep = [s for s in order[:k + b] if s in pl][:k]
    long = keep + [s for s in order if s not in keep][:k - len(keep)]
    rev = order[::-1]
    keep = [s for s in rev[:k + b] if s in ps][:k]
    short = keep + [s for s in rev if s not in keep and s not in long][:k - len(keep)]
    return long, short
def leg_weights(long, short, betas, k=K):
    """Trả (weights, flat_reason). Mỗi chân 1/beta trung bình, bằng nhau trong chân, tổng |w| = 1."""
    if not long or not short:
        return {}, FLAT_BETA
    bl = float(np.mean([betas[s] for s in long]))
    bh = float(np.mean([betas[s] for s in short]))
    if not (bl > MIN_LEG_BETA and bh > MIN_LEG_BETA):
        return {}, FLAT_BETA
    w = {s: (1 / bl) / k for s in long}
    w.update({s: -(1 / bh) / k for s in short})
    tot = sum(abs(v) for v in w.values())
    return {s: v / tot for s, v in w.items()}, ""
def parse_lot(s):
    """Một mục symbol của exchangeInfo → (step, max_qty, decimals, min_notional). Thiếu LOT_SIZE → lỗi."""
    f = {x["filterType"]: x for x in s["filters"]}
    step = float(f["LOT_SIZE"]["stepSize"]); max_q = float(f["LOT_SIZE"]["maxQty"])
    if "MARKET_LOT_SIZE" in f and float(f["MARKET_LOT_SIZE"]["maxQty"]) > 0:
        max_q = min(max_q, float(f["MARKET_LOT_SIZE"]["maxQty"]))
    min_n = float(f.get("MIN_NOTIONAL", {}).get("notional", 5.0))
    if not step > 0:
        raise ValueError("stepSize <= 0")
    decimals = 0 if step >= 1 else len(f"{step:.10f}".rstrip("0").split(".")[1])
    return step, max_q, decimals, min_n
def vn_full_date(ts):
    """"Thứ X, dd/mm/yyyy HH:MM (giờ VN)" (UTC+7)."""
    t = time.gmtime(float(ts) + 7 * 3600)
    return f"{_WEEKDAYS[t.tm_wday]}, {time.strftime('%d/%m/%Y %H:%M', t)} (giờ VN)"
def _ddmm(day_ms):
    return time.strftime("%d/%m", time.gmtime(int(day_ms) / 1000))
def _coin(s):
    return s[:-4] if s.endswith("USDT") else s
def _norm_pct(x):
    if isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    if v > 1:
        v = v / 100
    v = round(v, 2)
    return v if PCT_MIN <= v <= PCT_MAX else None
def _norm_lev(x):
    if isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or not v.is_integer() or int(v) not in LEVERAGE_CHOICES:
        return None
    return int(v)
def _err(text):
    return {"ok": False, "error": text, "msg": text}
def _num(x):
    v = float(x)
    if not math.isfinite(v):
        raise ValueError(f"not finite: {x}")
    return v
class AutoPilotBABService:
    def __init__(self, exchange, *, entry_fn, capacity_fn, position_fn,
                 full_base_fn=None, can_trade_fn=None, close_lock_fn=None,
                 symbols_changed_fn=None, notify_fn=None,
                 trade_log_fn=None, lot_fn=None, sleep_fn=time.sleep,
                 now_fn=time.time, persistence_file=PERSISTENCE_FILE):
        self.exchange = exchange
        self.entry_fn = entry_fn
        self.capacity_fn = capacity_fn
        self.position_fn = position_fn
        self.full_base_fn = full_base_fn
        self.can_trade_fn = can_trade_fn
        self._own_close_lock = threading.RLock()
        self.close_lock_fn = close_lock_fn or (lambda symbol: self._own_close_lock)
        self.symbols_changed_fn = symbols_changed_fn
        self.notify_fn = notify_fn
        self.trade_log_fn = trade_log_fn
        self.lot_fn = lot_fn or self._lot
        self.sleep_fn = sleep_fn
        self._now = now_fn
        self._file = persistence_file
        self._lock = threading.RLock()
        self._exec_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._read_fail = {}          # chỉ trong RAM, reset khi khởi động lại
        self._stale_logged = set()
        self._kline_err = {}
        self._lot_cache = (None, None)
        self._last_cid_ms = 0
        self._persist_failed = False
        self._persist_alerted = False
        self._data = self._defaults()
        self._load()
    # ---------------- persistence ----------------
    @staticmethod
    def _defaults():
        return {"enabled": False, "bab_pct": PCT_DEFAULT, "leverage": LEVERAGE_DEFAULT,
                "start_capital": 0.0, "peak": 0.0, "realized_since_enable": 0.0, "realized_total": 0.0,
                "halted_reason": "", "positions": {}, "inflight": {}, "orphan_stops": [], "signals": {},
                "kline_fail": {"day": 0, "counts": {}}, "last_exec_day": 0, "exec_in_progress": 0,
                "close_all": False, "pause_logged_day": 0,
                "last_exec": {"day": 0, "placed": [], "skipped": [], "capacity": {"free": 0, "max": 0}},
                "closed": [], "events": [], "marks": {}, "updated_at": 0.0, "error": ""}
    def _load(self):
        try:
            with open(self._file, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            if not isinstance(saved, dict):
                raise ValueError("state file is not an object")
        except FileNotFoundError:
            return
        except Exception as exc:
            logger.warning("[AutoPilotBAB] load failed, using defaults (disabled): %s", exc)
            try:
                os.replace(self._file, f"{self._file}.corrupt-{int(self._now())}")
            except OSError as exc2:
                logger.warning("[AutoPilotBAB] rename corrupt file failed: %s", exc2)
            self._event("error", "File trạng thái lỗi, chạy mặc định (TẮT)")
            return
        d = self._data
        for k, default in d.items():
            if k not in saved:
                continue
            v = saved[k]
            if isinstance(default, (dict, list)) and not isinstance(v, type(default)):
                continue
            d[k] = v
        pct, lev = _norm_pct(d.get("bab_pct")), _norm_lev(d.get("leverage"))
        if pct is None or lev is None:
            logger.warning("[AutoPilotBAB] invalid bab_pct/leverage in state file, using defaults (disabled)")
            d["bab_pct"], d["leverage"], d["enabled"] = PCT_DEFAULT, LEVERAGE_DEFAULT, False
        else:
            d["bab_pct"], d["leverage"] = pct, lev
        ex = d.get("exec_in_progress") or 0
        if ex and str(ex) in d["signals"] and ex != d.get("last_exec_day"):
            self._event("exec", f"Tiếp tục thực thi dở ngày {_ddmm(ex)} sau khởi động lại")
    def _persist(self) -> bool:
        with self._lock:
            try:
                self._data["updated_at"] = self._now()
                os.makedirs(os.path.dirname(self._file), exist_ok=True)
                tmp = self._file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, ensure_ascii=False)
                os.replace(tmp, self._file)
            except OSError as exc:
                logger.warning("[AutoPilotBAB] persist failed: %s", exc)
                self._persist_failed = True
                return False
            self._persist_failed = False
            self._persist_alerted = False
            return True
    def _alert_persist(self):
        """1 Telegram KHẨN CẤP mỗi đợt ghi file lỗi khi BAB đang giữ vị thế/lệnh (gọi ngoài _lock)."""
        with self._lock:
            d = self._data
            send = self._persist_failed and not self._persist_alerted and bool(d["positions"] or d["inflight"])
            if send:
                self._persist_alerted = True
                n = len(d["positions"]) + len(d["inflight"])
        if send:
            logger.critical("[AutoPilotBAB] STATE NOT PERSISTED with %d live positions/intents", n)
            self._notify(f"🚨 <b>KHẨN CẤP: BAB không ghi được file trạng thái</b>\n{n} vị thế/lệnh BAB chỉ còn trong RAM; "
                         "BAB không mở lệnh mới đến khi ghi lại được. Kiểm tra ổ đĩa (logs/autopilot_bab.json).")
    def _event(self, kind, msg):
        with self._lock:
            self._data["events"] = (self._data["events"] + [{"ts": self._now(), "kind": kind, "msg": msg}])[-200:]
            self._persist()
        logger.info("[AutoPilotBAB] %s: %s", kind, msg)
    def _safe_cb(self, fn, *a, **k):
        if fn is None:
            return None
        try:
            return fn(*a, **k)
        except Exception as exc:
            logger.warning("[AutoPilotBAB] callback %s failed: %s", getattr(fn, "__name__", fn), exc)
            return None
    def _notify(self, text):
        self._safe_cb(self.notify_fn, text)
    def _removed(self, symbol):
        """Bỏ đăng ký coin khỏi bot nếu BAB không còn giữ hoặc chờ lệnh coin đó."""
        with self._lock:
            still = symbol in self._data["positions"] or symbol in self._data["inflight"]
        if not still:
            self._safe_cb(self.symbols_changed_fn, removed={symbol})
    def _can_trade(self):
        if self.can_trade_fn is None:
            return True
        try:
            return bool(self.can_trade_fn())
        except Exception as exc:
            logger.warning("[AutoPilotBAB] can_trade_fn failed: %s", exc)
            return False
    # ---------------- public ----------------
    def owned_symbols(self) -> set:
        with self._lock:
            return set(self._data["positions"]) | set(self._data["inflight"])
    def capital_share(self) -> float:
        with self._lock:
            d = self._data
            return float(d["bab_pct"]) if (d["enabled"] or d["positions"]) else 0.0
    def _full_base(self):
        if self.full_base_fn is None:
            return 0.0
        try:
            v = float(self.full_base_fn())
        except Exception as exc:
            logger.warning("[AutoPilotBAB] full_base failed: %s", exc)
            return 0.0
        return v if math.isfinite(v) and v > 0 else 0.0
    def sleeve_capital(self) -> float:
        with self._lock:
            pct = float(self._data["bab_pct"])
        return pct * self._full_base()
    def sleeve_equity(self) -> float:
        """Vốn riêng của BAB = vốn lúc bật + lời/lỗ đã chốt + lời/lỗ đang mở (như research)."""
        with self._lock:
            d = self._data
            upnl = sum(float(p.get("upnl") or 0) for p in d["positions"].values())
            return float(d["start_capital"]) + float(d["realized_since_enable"]) + upnl
    def _exec_capital(self) -> float:
        with self._lock:
            sized_by_sleeve = self._data["enabled"] and float(self._data["start_capital"]) > 0
        return max(0.0, self.sleeve_equity()) if sized_by_sleeve else self.sleeve_capital()
    def set_config(self, enabled=None, bab_pct=None, leverage=None, confirm=False) -> dict:
        pct = lev = None
        if bab_pct is not None:
            pct = _norm_pct(bab_pct)
            if pct is None:
                return _err(PCT_MSG)
        if leverage is not None:
            lev = _norm_lev(leverage)
            if lev is None:
                return _err(LEV_MSG)
        if enabled is not None and not isinstance(enabled, bool):
            return _err("enabled phải là true/false")
        base = self._full_base() if (enabled is True or pct is not None) else 0.0   # mạng: ngoài _lock
        msg = "Đã lưu"
        with self._lock:
            d = self._data
            before = copy.deepcopy(d)
            on = d["enabled"]
            turning_on = enabled is True and not on
            if turning_on:
                if d["close_all"] or d["positions"]:
                    return _err("BAB đang đóng vị thế, chờ đóng xong rồi bật lại")
                if confirm is not True:
                    return _err("Cần xác nhận để bật BAB (tiền thật)")
                if self.full_base_fn is None or base <= 0:
                    return _err("Vốn = 0, không bật được")
            if pct is not None and pct != d["bab_pct"]:
                old = d["bab_pct"]
                if on and enabled is not False and base > 0:
                    delta = (pct - old) * base
                    d["start_capital"] += delta
                    d["peak"] += delta
                d["bab_pct"] = pct
                self._event("config", f"% vốn BAB {old*100:.0f}% → {pct*100:.0f}%")
            if lev is not None and lev != d["leverage"]:
                d["leverage"] = lev
                self._event("config", f"Đòn bẩy BAB {lev}x cho coin mới (SL khẩn cấp cách {min(STOP_DIST, 0.9/lev)*100:.0f}%)")
            if turning_on:
                cap = d["bab_pct"] * base
                d.update(enabled=True, start_capital=cap, peak=cap, realized_since_enable=0.0, halted_reason="",
                         signals={}, kline_fail={"day": 0, "counts": {}}, pause_logged_day=0)
                msg = f"BAB BẬT: vốn ${cap:.2f} ({d['bab_pct']*100:.0f}% vốn AutoPilot v2), {d['leverage']}x"
                self._event("toggle", msg)
            elif enabled is True:
                msg = "BAB đang bật"
            elif enabled is False and on:
                d.update(enabled=False, close_all=True, signals={})
                msg = f"BAB TẮT: đóng hết {len(d['positions'])} vị thế BAB"
                self._event("toggle", msg)
            if not self._persist() and (turning_on or (pct is not None and on)):
                self._data = before            # không bật/tăng vốn khi trạng thái chưa ghi được
                return _err("Không ghi được file trạng thái BAB, chưa đổi cấu hình")
            out = {"ok": True, "error": "", "msg": msg,
                   **{k: d[k] for k in ("enabled", "bab_pct", "leverage", "close_all")}}
        self._wake.set()
        return out
    def start(self):
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(target=self._worker, name="autopilot-bab", daemon=True)
        self._thread.start()
        return self._thread
    def stop(self, timeout=5):
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)
    def _worker(self):
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                logger.warning("[AutoPilotBAB] worker error: %s", exc)
                with self._lock:
                    self._data["error"] = str(exc)[:200]
                    self._persist()
            self._wake.wait(CHECK_SEC)
            self._wake.clear()
    # ---------------- loop ----------------
    def run_once(self):
        with self._exec_lock:
            with self._lock:
                intents = list(self._data["inflight"])
            for s in intents:                                   # 1
                self._resolve_intent(s)
            self._retry_orphans()                               # 1b
            recon_ok = self._reconcile()                        # 2
            self._verify_stops()                                # 2b
            self._retry_unprotected()                           # 3
            self._alert_persist()
            with self._lock:
                on = self._data["enabled"]
            if on:                                              # 4 (cả khi vị thế cuối vừa đóng)
                if recon_ok:
                    self._check_max_loss()
                else:
                    logger.warning("[AutoPilotBAB] max-loss check skipped: position reads incomplete")
            with self._lock:
                close_all, on = self._data["close_all"], self._data["enabled"]
            if close_all:                                       # 5
                self._close_all_step()
                return
            if not on:                                          # 6
                return
            self._daily_step()                                  # 7
    # ---------------- positions: read / book ----------------
    def _read_position(self, symbol):
        p = self.position_fn(symbol)
        if p is None:
            return 0.0, 0.0, 0.0
        return _num(p["positionAmt"]), _num(p.get("entryPrice") or 0), _num(p.get("markPrice") or 0)
    def _pos(self, symbol):
        with self._lock:
            p = self._data["positions"].get(symbol)
            return copy.deepcopy(p) if p is not None else None
    def _last_px(self, symbol, mark):
        with self._lock:
            pos = self._data["positions"].get(symbol) or {}
            last = float(self._data["marks"].get(symbol) or 0)
        px = mark if mark and mark > 0 else (last if last > 0 else float(pos.get("entry") or 0))
        stop, side = float(pos.get("stop") or 0), pos.get("side", 0)
        if stop > 0 and ((side > 0 and px <= stop) or (side < 0 and px >= stop)):
            px = stop
        return px
    @staticmethod
    def _pnl(side, entry, exit_px, q):
        return side * (exit_px - entry) * q - (exit_px + entry) * q * FEE
    def _book(self, symbol, pos, exit_px, q, reason, note=""):
        """Ghi 1 dòng closed (gọi khi đang giữ _lock). Trả pnl."""
        d = self._data
        pnl = self._pnl(pos["side"], pos["entry"], exit_px, q)
        d["closed"] = (d["closed"] + [{"symbol": symbol, "side": pos["side"], "entry": pos["entry"], "exit": exit_px,
                                        "qty": q, "pnl": round(pnl, 6), "opened_at": pos.get("opened_at", 0),
                                        "closed_at": self._now(), "reason": reason, "note": note}])[-1000:]
        d["realized_total"] += pnl
        d["realized_since_enable"] += pnl
        return pnl
    def _drop_position(self, symbol, exit_px, reason, *, notify, qty=None):
        with self._lock:
            pos = self._data["positions"].pop(symbol, None)
            if pos is None:
                return
            self._data["marks"].pop(symbol, None)
            q = qty or pos["qty"]
            pnl = self._book(symbol, pos, exit_px, q, reason, "PnL ước tính" if notify else "")
            old_ref = pos.get("stop_ref")
            self._persist()
        self._read_fail.pop(symbol, None)
        self._cancel_or_orphan(symbol, old_ref)
        self._removed(symbol)
        self._event("close", f"{symbol}: đóng {reason}, PnL ước tính {pnl:+.2f}$")
        if notify:
            self._notify(f"BAB: {symbol} đã đóng trên sàn (SL khẩn cấp/tay), PnL ước tính {pnl:+.2f}$")
    def _release_foreign(self, symbol, keep_stop, why):
        with self._lock:
            pos = self._data["positions"].pop(symbol, None)
            self._data["marks"].pop(symbol, None)
            self._persist()
        if pos is None:
            return
        self._read_fail.pop(symbol, None)
        ref = pos.get("stop_ref")
        if keep_stop and ref:
            with self._lock:
                self._data["orphan_stops"].append({"symbol": symbol, "ref": ref, "since": self._now(),
                                                   "keep_while_side": pos["side"]})
                self._persist()
        else:
            self._cancel_or_orphan(symbol, ref)
        self._removed(symbol)
        text = f"BAB bỏ quản lý {symbol}: {why}"
        if keep_stop and ref:
            text += "; SL khẩn cấp của BAB vẫn giữ trên sàn đến khi vị thế đóng"
        self._event("error", text)
        self._notify(text)
    # ---------------- reduce / flatten ----------------
    def _reduce(self, symbol, qty=None, reason="rebalance") -> str:
        with self.close_lock_fn(symbol):
            pos = self._pos(symbol)
            if pos is None:
                return "done"
            try:
                amt, _, mark = self._read_position(symbol)
            except Exception as exc:
                self._event("error", f"{symbol}: không đọc được vị thế ({exc})")
                return "failed"
            if amt == 0:
                self._drop_position(symbol, self._last_px(symbol, mark), "đã đóng trên sàn", notify=True)
                return "done"
            side = pos["side"]
            if (amt > 0) != (side > 0):
                self._release_foreign(symbol, False, "vị thế trên sàn ngược chiều BAB")
                return "not_owned"
            live, bq = abs(amt), float(pos["qty"])
            own = min(bq, live)
            if qty is not None and qty > own * 1.001:
                self._event("error", f"{symbol}: khối lượng giảm lớn hơn khối lượng BAB")
                return "rejected"
            q = min(qty, own) if qty is not None else own
            try:
                res = self.exchange.place_market_order(symbol, "SELL" if side > 0 else "BUY", q, reduce_only=True)
            except Exception as exc:
                logger.warning("[AutoPilotBAB] reduce %s failed: %s", symbol, exc)
                res = None
            if not isinstance(res, dict):
                self._event("error", f"{symbol}: lệnh đóng lỗi/không có phản hồi")
                return "failed"
            fill = 0.0
            try:
                fill = float(res.get("avgPrice") or 0)
            except (TypeError, ValueError):
                fill = 0.0
            if not (math.isfinite(fill) and fill > 0):
                try:
                    fill = float(self.exchange.get_ticker_price(symbol))
                except Exception:
                    fill = 0.0
                if not (math.isfinite(fill) and fill > 0):
                    fill = mark if mark > 0 else float(pos["entry"])
            left = own - q
            try:
                step, _, dec, _ = self.lot_fn(symbol)
                left = round_qty(left + 1e-9 * max(1.0, bq), step, dec)
            except Exception as exc:
                logger.warning("[AutoPilotBAB] lot %s failed, rounding to 1e-8: %s", symbol, exc)
                left = round(left, 8)
            if left <= 1e-9 * max(1.0, bq):
                self._drop_position(symbol, fill, reason, notify=False, qty=bq)
                return "done"
            with self._lock:
                p = self._data["positions"].get(symbol)
                if p is not None:
                    pnl = self._book(symbol, p, fill, bq - left, reason)
                    p["qty"] = left
                    self._persist()
                else:
                    pnl = 0.0
            self._event("reduce", f"{symbol}: giảm {bq - left:g} ({reason}), PnL ước tính {pnl:+.2f}$")
            self._place_stop(symbol)
            return "done"
    def _flatten_own(self, symbol, reason) -> str:
        for i in range(5):
            if i:
                self.sleep_fn(0.25)
            res = self._reduce(symbol, reason=reason)
            if res != "failed":
                return res
        logger.critical("[AutoPilotBAB] UNPROTECTED POSITION %s", symbol)
        send = False
        with self._lock:
            p = self._data["positions"].get(symbol)
            if p is not None:
                p["unprotected"] = True
                send = not p.get("critical_sent")
                p["critical_sent"] = True
                self._persist()
        if send:
            self._notify(f"🚨 <b>KHẨN CẤP: BAB {symbol} CHƯA CÓ SL</b>\nĐóng reduce-only 5 lần chưa được. Kiểm tra Binance ngay!")
        return "failed"
    # ---------------- stops ----------------
    def _set_unprotected(self, symbol):
        with self._lock:
            p = self._data["positions"].get(symbol)
            if p is not None:
                p["unprotected"] = True
                self._persist()
    def _place_stop(self, symbol) -> bool:
        with self.close_lock_fn(symbol):
            pos = self._pos(symbol)
            if pos is None:
                return True
            side, lev = pos["side"], int(pos.get("lev") or LEVERAGE_DEFAULT)
            stop = float(pos["entry"]) * (1 - side * min(STOP_DIST, 0.9 / lev))
            fail_sent = bool(pos.get("stop_fail_sent"))
            try:
                _, _, mark = self._read_position(symbol)
            except Exception as exc:
                logger.warning("[AutoPilotBAB] %s read before stop failed: %s", symbol, exc)
                mark = 0.0
            if mark > 0 and ((side > 0 and mark <= stop) or (side < 0 and mark >= stop)):
                res = self._flatten_own(symbol, "đã qua mức SL khẩn cấp")
                if res in ("done", "not_owned"):
                    return True
                self._set_unprotected(symbol)
                self._event("error", f"{symbol}: đã qua mức SL nhưng chưa đóng được, thử lại vòng sau")
                return False
            exit_side = "SELL" if side > 0 else "BUY"
            for i in range(STOP_RETRIES):
                if i:
                    self.sleep_fn(1)
                try:
                    ref = self.exchange.place_stop_loss_order(symbol, exit_side, pos["qty"], stop)
                except Exception as exc:
                    logger.warning("[AutoPilotBAB] stop %s try %d failed: %s", symbol, i + 1, exc)
                    ref = None
                if isinstance(ref, dict) and (ref.get("algoId") or ref.get("orderId")):
                    new_ref = {"algoId": ref["algoId"]} if ref.get("algoId") else {"orderId": ref["orderId"]}
                    with self._lock:
                        p = self._data["positions"].get(symbol)
                        old_ref = p.get("stop_ref") if p else None
                        if p is not None:
                            p.update(stop_ref=new_ref, stop=stop, unprotected=False, critical_sent=False,
                                     stop_fail_sent=False)
                        self._persist()
                    if old_ref and old_ref != new_ref:
                        self._cancel_or_orphan(symbol, old_ref)
                    return True
            with self._lock:
                p = self._data["positions"].get(symbol)
                if p is not None:
                    p["unprotected"] = True
                    p["stop_fail_sent"] = True
                    self._persist()
            text = f"BAB: {symbol} không đặt được SL khẩn cấp, đóng vị thế"
            self._event("error", text)
            if not fail_sent:
                self._notify(text)
            res = self._flatten_own(symbol, "không đặt được SL")
            return res in ("done", "not_owned")
    def _cancel_stop(self, symbol, ref) -> bool:
        if not ref:
            return True
        algo = bool(ref.get("algoId"))
        key = "algoId" if algo else "orderId"
        oid = ref.get(key)
        if not oid:
            return True
        try:
            if algo:
                res = self.exchange._delete("/fapi/v1/algoOrder", {"symbol": symbol, "algoId": oid})
            else:
                res = self.exchange._delete("/fapi/v1/order", {"symbol": symbol, "orderId": oid})
        except Exception as exc:
            logger.warning("[AutoPilotBAB] cancel stop %s %s failed: %s", symbol, ref, exc)
            res = None
        if isinstance(res, dict):
            return True
        try:
            if algo:
                r = self.exchange._get("/fapi/v1/openAlgoOrders", signed=True)
                lst = r if isinstance(r, list) else r.get("orders") if isinstance(r, dict) else None
            else:
                lst = self.exchange.get_open_orders(symbol)
        except Exception as exc:
            logger.warning("[AutoPilotBAB] list orders %s failed: %s", symbol, exc)
            return False
        if not isinstance(lst, list):
            logger.warning("[AutoPilotBAB] list orders %s: no list", symbol)
            return False
        if any(str(o.get(key)) == str(oid) for o in lst if isinstance(o, dict)):
            logger.warning("[AutoPilotBAB] stop %s %s still open", symbol, ref)
            return False
        return True
    def _cancel_or_orphan(self, symbol, ref, keep_while_side=None) -> bool:
        if self._cancel_stop(symbol, ref):
            return True
        with self._lock:
            self._data["orphan_stops"].append({"symbol": symbol, "ref": ref, "since": self._now(),
                                               "keep_while_side": keep_while_side})
            self._persist()
        text = f"BAB: chưa hủy được SL cũ {symbol}, sẽ thử lại mỗi vòng"
        self._event("error", text)
        self._notify(text)
        return False
    def _retry_orphans(self):
        with self._lock:
            items = copy.deepcopy(self._data["orphan_stops"])
        for o in items:
            s, kws = o.get("symbol"), o.get("keep_while_side")
            if kws is not None:
                try:
                    amt = self._read_position(s)[0]
                except Exception as exc:
                    logger.warning("[AutoPilotBAB] orphan %s read failed: %s", s, exc)
                    continue
                if amt != 0 and (amt > 0) == (kws > 0):
                    continue
            if self._cancel_stop(s, o.get("ref")):
                with self._lock:
                    lst = self._data["orphan_stops"]
                    for i, x in enumerate(lst):
                        if x.get("symbol") == s and x.get("ref") == o.get("ref"):
                            del lst[i]
                            break
                    self._persist()
                self._event("stop", f"Đã hủy SL cũ của BAB {s}")
    def _verify_stops(self):
        """Kiểm SL khẩn cấp đã ghi còn trên sàn (id, chiều, khối lượng); thiếu/sai → unprotected để đặt lại."""
        with self._lock:
            items = [(s, copy.deepcopy(p.get("stop_ref")), float(p["qty"]), p["side"])
                     for s, p in self._data["positions"].items()
                     if not p.get("unprotected") and s not in self._data["inflight"]]
        algo = None
        for s, ref, qty, side in items:
            found = None
            if ref and ref.get("algoId"):
                if algo is None:
                    try:
                        r = self.exchange._get("/fapi/v1/openAlgoOrders", signed=True)
                        algo = r if isinstance(r, list) else r.get("orders") if isinstance(r, dict) else None
                    except Exception as exc:
                        logger.warning("[AutoPilotBAB] verify stops: algo listing failed: %s", exc)
                        algo = None
                    if not isinstance(algo, list):
                        algo = False
                if algo is False:
                    continue
                key, lst = "algoId", algo
            elif ref and ref.get("orderId"):
                try:
                    lst = self.exchange.get_open_orders(s)
                except Exception as exc:
                    logger.warning("[AutoPilotBAB] verify stop %s: listing failed: %s", s, exc)
                    continue
                if not isinstance(lst, list):
                    continue
                key = "orderId"
            else:
                key, lst = None, []
            if key:
                found = next((o for o in lst if isinstance(o, dict) and str(o.get(key)) == str(ref[key])), None)
            why = ""
            if found is None:
                why = "không còn trên sàn"
            else:
                o_side = found.get("side")
                o_qty = _num(found.get("quantity") or found.get("origQty") or 0)
                if o_side and o_side != ("SELL" if side > 0 else "BUY"):
                    why = "sai chiều"
                elif o_qty > 0 and abs(o_qty - qty) > 1e-6 * max(1.0, qty):
                    why = "sai khối lượng"
            if not why:
                continue
            with self._lock:
                p = self._data["positions"].get(s)
                if p is None:
                    continue
                p["unprotected"] = True
                self._persist()
            self._event("stop", f"{s}: SL khẩn cấp của BAB {why}, đặt lại")
    def _retry_unprotected(self):
        with self._lock:
            syms = [s for s, p in self._data["positions"].items()
                    if p.get("unprotected") and s not in self._data["inflight"]]
        for s in syms:
            self._place_stop(s)
    # ---------------- reconcile / risk ----------------
    def _reconcile(self) -> bool:
        with self._lock:
            syms = [s for s in self._data["positions"] if s not in self._data["inflight"]]
        for s in syms:
            pos = self._pos(s)
            if pos is None:
                continue
            try:
                amt, _, mark = self._read_position(s)
            except Exception as exc:
                self._read_fail[s] = self._read_fail.get(s, 0) + 1
                logger.warning("[AutoPilotBAB] reconcile %s read failed (%d): %s", s, self._read_fail[s], exc)
                continue
            self._read_fail[s] = 0
            self._stale_logged.discard(s)
            if amt == 0:
                self._drop_position(s, self._last_px(s, 0), "đóng trên sàn", notify=True)
                continue
            side, qty, live = pos["side"], float(pos["qty"]), abs(amt)
            if (amt > 0) != (side > 0):
                self._release_foreign(s, False, "vị thế trên sàn ngược chiều BAB")
                continue
            if live > qty * 1.01:
                self._release_foreign(s, True, "khối lượng trên sàn lớn hơn BAB")
                continue
            px = mark if mark > 0 else float(pos["entry"])
            if live < qty * 0.999:
                pnl = 0.0
                with self._lock:
                    p = self._data["positions"].get(s)
                    if p is not None:
                        pnl = self._book(s, p, px, qty - live, "đóng một phần trên sàn", "PnL ước tính")
                        p["qty"] = live
                        p["upnl"] = side * (px - p["entry"]) * live
                        if mark > 0:
                            self._data["marks"][s] = mark
                        self._persist()
                self._event("close", f"{s}: đóng một phần trên sàn ({qty - live:g}), PnL ước tính {pnl:+.2f}$")
                self._place_stop(s)
                continue
            if mark > 0:
                with self._lock:
                    p = self._data["positions"].get(s)
                    if p is not None:
                        self._data["marks"][s] = mark
                        p["upnl"] = side * (mark - p["entry"]) * p["qty"]
        now = self._now()
        with self._lock:
            d = self._data
            for s in d["positions"]:
                if 1 <= self._read_fail.get(s, 0) < 5:
                    return False
                it = d["inflight"].get(s)
                if it and now - float(it.get("ts") or 0) < 2 * CHECK_SEC:
                    return False
        return True
    def _check_max_loss(self):
        now = self._now()
        stale = []
        with self._lock:
            d = self._data
            upnl = 0.0
            for s, p in d["positions"].items():
                it = d["inflight"].get(s)
                if self._read_fail.get(s, 0) >= 5 or (it and now - float(it.get("ts") or 0) >= 2 * CHECK_SEC):
                    if s not in self._stale_logged:
                        self._stale_logged.add(s)
                        stale.append(s)
                upnl += float(p.get("upnl") or 0)
            eq = float(d["start_capital"]) + float(d["realized_since_enable"]) + upnl
            d["peak"] = peak = max(float(d["peak"]), eq)
            n = len(d["positions"])
            hit = peak > 0 and eq <= (1 - MAX_DD) * peak
            if hit:
                dd = (1 - eq / peak) * 100
                d.update(enabled=False, halted_reason=f"Sụt {dd:.1f}% từ đỉnh sleeve", close_all=True, signals={})
            self._persist()
        for s in stale:
            self._event("risk", f"Dùng giá cũ của {s} cho kiểm tra sụt tối đa")
        if hit:
            self._event("maxloss", f"Sụt {dd:.1f}% từ đỉnh (${peak:.2f}→${eq:.2f}), đóng hết {n} vị thế, BAB TẮT")
            self._notify(f"🛑 BAB dừng: sụt {dd:.1f}% từ đỉnh (${peak:.2f}→${eq:.2f}); đóng hết {n} vị thế, BAB đã TẮT")
    def _close_all_step(self):
        with self._lock:
            syms = list(self._data["positions"])
        for s in syms:
            self._reduce(s, reason="đóng hết")
        with self._lock:
            d = self._data
            done = not d["positions"] and not d["inflight"]
            if done:
                d["close_all"] = False
                self._persist()
        if done:
            self._event("close", "Đã đóng hết vị thế BAB")
    # ---------------- entries ----------------
    def _lot(self, symbol):
        day = int(self._now() // 86400)
        if self._lot_cache[0] != day or self._lot_cache[1] is None:
            info = self.exchange._get("/fapi/v1/exchangeInfo")
            if not isinstance(info, dict):
                raise RuntimeError("exchangeInfo trống")
            self._lot_cache = (day, info)
        info = self._lot_cache[1]
        return parse_lot(next(s for s in info["symbols"] if s["symbol"] == symbol))
    def _skip(self, symbol, reason):
        self._event("skip", f"{symbol}: {reason}")
        return reason
    def _enter(self, symbol, side, qty, allow_existing, px) -> str:
        with self._lock:
            d = self._data
            on = d["enabled"] and not d["close_all"]
            orphan = any(o.get("symbol") == symbol for o in d["orphan_stops"])
            pos = copy.deepcopy(d["positions"].get(symbol))
            lev = int(d["leverage"])
        if not on:
            return self._skip(symbol, "BAB đã tắt")
        if not self._can_trade():
            return self._skip(symbol, "bot đang Pause")
        if orphan:
            return self._skip(symbol, "SL cũ của BAB chưa hủy được")
        if self._persist_failed:
            return self._skip(symbol, "không ghi được file trạng thái")
        if pos is None:
            try:
                amt = self._read_position(symbol)[0]
                orders = self.exchange.get_open_orders(symbol)
            except Exception as exc:
                logger.warning("[AutoPilotBAB] pre-check %s failed: %s", symbol, exc)
                return self._skip(symbol, "không kiểm tra được coin")
            if not isinstance(orders, list):
                return self._skip(symbol, "không kiểm tra được coin")
            if amt != 0 or any(not o.get("reduceOnly", False) for o in orders if isinstance(o, dict)):
                return self._skip(symbol, "coin đang có vị thế/lệnh chờ của tính năng khác")
            try:
                eff = int(self.exchange.set_leverage(symbol, lev))
            except Exception as exc:
                logger.warning("[AutoPilotBAB] set_leverage %s failed: %s", symbol, exc)
                eff = 0
            if eff != lev:
                return self._skip(symbol, f"Binance không cho {lev}x")
            prev_qty = 0.0
        else:
            lev = int(pos.get("lev") or lev)
            prev_qty = float(pos["qty"])
        try:
            bal = float(self.exchange.get_account_balance())
        except Exception as exc:
            logger.warning("[AutoPilotBAB] balance failed: %s", exc)
            bal = 0.0
        if not (math.isfinite(bal) and qty * px / lev <= 0.90 * bal):
            return self._skip(symbol, "không đủ ký quỹ")
        if pos is not None:
            try:
                amt = self._read_position(symbol)[0]
            except Exception as exc:
                logger.warning("[AutoPilotBAB] increase read %s failed: %s", symbol, exc)
                return self._skip(symbol, "không kiểm tra được coin")
            if amt == 0 or (amt > 0) != (side > 0) or abs(amt) > prev_qty * 1.01:
                return self._skip(symbol, "khối lượng/chiều trên sàn khác BAB")
        now = self._now()
        ms = max(int(now * 1000), self._last_cid_ms + 1)
        self._last_cid_ms = ms
        cid = f"bab_{ms:x}"
        with self._lock:
            self._data["inflight"][symbol] = {"side": side, "qty": qty, "cid": cid, "ts": now,
                                              "prev_qty": prev_qty, "lev": lev, "wait_logged": False}
            saved = self._persist()
            if not saved:
                self._data["inflight"].pop(symbol, None)
        if not saved:
            self._alert_persist()
            return self._skip(symbol, "không ghi được file trạng thái")
        self._safe_cb(self.symbols_changed_fn, added={symbol})
        try:
            res = self.entry_fn(symbol, "BUY" if side > 0 else "SELL", qty, cid, allow_existing)
        except Exception as exc:
            self._event("error", f"{symbol}: lỗi gửi lệnh vào ({exc}), kiểm tra vị thế trên sàn")
            res = "unknown"
        if not res:
            with self._lock:
                self._data["inflight"].pop(symbol, None)
                self._persist()
            self._removed(symbol)
            return self._skip(symbol, ENTRY_GATE_MSG)
        self._resolve_intent(symbol, reread=True)
        return "sent"
    def _drop_intent(self, symbol, kind, msg):
        with self._lock:
            self._data["inflight"].pop(symbol, None)
            self._persist()
        self._removed(symbol)
        self._event(kind, msg)
    def _resolve_intent(self, symbol, reread=False):
        with self._lock:
            it = copy.deepcopy(self._data["inflight"].get(symbol))
        if not it:
            return
        try:
            amt, entry, mark = self._read_position(symbol)
        except Exception as exc:
            logger.warning("[AutoPilotBAB] intent %s read failed: %s", symbol, exc)
            return
        side, prev_qty = it["side"], float(it.get("prev_qty") or 0)
        if amt != 0 and (amt > 0) == (side > 0) and abs(amt) > prev_qty * 1.001:
            if not entry > 0:
                try:
                    entry = float(self.exchange.get_ticker_price(symbol))
                except Exception:
                    entry = mark
            now = self._now()
            lev = int(it.get("lev") or LEVERAGE_DEFAULT)
            with self._lock:
                d = self._data
                d["inflight"].pop(symbol, None)
                p = d["positions"].get(symbol)
                new = p is None
                if new:
                    d["positions"][symbol] = p = {"side": side, "qty": abs(amt), "entry": entry, "lev": lev,
                                                  "stop": 0.0, "stop_ref": None, "opened_at": now,
                                                  "unprotected": True, "critical_sent": False, "upnl": 0.0}
                else:
                    p.update(qty=abs(amt), entry=entry, unprotected=True)   # SL cũ sai khối lượng đến khi đặt lại
                if mark > 0:
                    d["marks"][symbol] = mark
                self._persist()
            self._alert_persist()
            self._event("open", f"{symbol}: BAB {'mở' if new else 'thêm'} {'LONG' if side > 0 else 'SHORT'} "
                                f"{abs(amt):g} @ {entry:g}")
            if new:
                stop = entry * (1 - side * min(STOP_DIST, 0.9 / lev))
                self._safe_cb(self.trade_log_fn, {
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "symbol": symbol,
                    "side": "LONG" if side > 0 else "SHORT", "entry": entry, "sl": stop, "tp": 0,
                    "qty": abs(amt), "status": "OPEN", "note": "autopilot_bab"})
            self._place_stop(symbol)
            return
        if amt != 0 and (amt > 0) != (side > 0):
            self._drop_intent(symbol, "error", f"{symbol}: vị thế trên sàn ngược chiều lệnh BAB, không đụng")
            return
        if reread:
            self.sleep_fn(1)
            self._resolve_intent(symbol, reread=False)
            return
        if self._now() - float(it.get("ts") or 0) < 2 * CHECK_SEC:
            if not it.get("wait_logged"):
                with self._lock:
                    cur = self._data["inflight"].get(symbol)
                    if cur is not None:
                        cur["wait_logged"] = True
                        self._persist()
                self._event("info", f"{symbol}: lệnh vào đã gửi, chờ sàn xác nhận")
            return
        try:
            orders = self.exchange.get_open_orders(symbol)
        except Exception as exc:
            logger.warning("[AutoPilotBAB] intent %s order lookup failed: %s", symbol, exc)
            return
        if not isinstance(orders, list):
            logger.warning("[AutoPilotBAB] intent %s order lookup: no list", symbol)
            return
        if any(isinstance(o, dict) and o.get("clientOrderId") == it["cid"] for o in orders):
            try:
                r = self.exchange._delete("/fapi/v1/order", {"symbol": symbol, "origClientOrderId": it["cid"]})
            except Exception as exc:
                logger.warning("[AutoPilotBAB] intent %s cancel failed: %s", symbol, exc)
                return
            if not isinstance(r, dict):
                logger.warning("[AutoPilotBAB] intent %s cancel: no response", symbol)
                return
        self._drop_intent(symbol, "skip", f"{symbol}: lệnh vào không khớp, bỏ")
    # ---------------- signal ----------------
    @staticmethod
    def _day_bounds(now):
        eff_ms = int(now * 1000) - EXEC_GRACE_SEC * 1000
        today_open = (eff_ms // DAY_MS) * DAY_MS
        return today_open, today_open - DAY_MS
    def _fetch(self, sym, now_ms, D):
        rows = self.exchange.get_klines(sym, "1d", limit=KLINE_LIMIT)
        if not isinstance(rows, list):
            raise RuntimeError("klines trống (rate limit)")
        df = closed_frame(rows, now_ms)
        if len(df) == 0:
            return np.array([], dtype=np.int64), np.array([], dtype=float)
        t = np.asarray(df.index.as_unit("ms").asi8, dtype=np.int64)
        c = df["close"].to_numpy(float)
        m = t <= D
        return t[m], c[m]
    def _set_error(self, text):
        logger.warning("[AutoPilotBAB] %s", text)
        with self._lock:
            changed = self._data["error"] != text
            self._data["error"] = text
            self._persist()
        if changed:
            self._event("error", text)
    def _compute_signal(self, now):
        now_ms = int(now * 1000)
        today_open, D = self._day_bounds(now)
        with self._lock:
            d = self._data
            if str(D) in d["signals"]:
                return None
            if d["kline_fail"].get("day") != D:
                d["kline_fail"] = {"day": D, "counts": {}}
                self._persist()
        want = np.arange(D - WB * DAY_MS, D + 1, DAY_MS, dtype=np.int64)
        try:
            bt, bc = self._fetch(FACTOR, now_ms, D)
            if len(bt) < WB + 1 or not np.array_equal(bt[-(WB + 1):], want):
                raise ValueError("không đủ 31 nến liên tục")
            bc = bc[-(WB + 1):]
            if not (np.all(np.isfinite(bc)) and np.all(bc > 0)):
                raise ValueError("giá lỗi")
        except Exception as exc:
            self._set_error(f"Thiếu dữ liệu BTC ngày {_ddmm(D)}: {exc}")
            return None
        closes, skipped, abort = {}, {}, False
        for sym in ALTS:
            with self._lock:
                n = int(self._data["kline_fail"]["counts"].get(sym, 0))
            if n >= ALT_KLINE_RETRIES:
                skipped[sym] = f"lỗi tải nến: {self._kline_err.get(sym, 'lỗi lặp lại')}"
                continue
            try:
                t, c = self._fetch(sym, now_ms, D)
            except Exception as exc:
                resp = getattr(exc, "response", None)
                if resp is not None and getattr(resp, "status_code", None) == 400:
                    logger.info("[AutoPilotBAB] %s klines 400: %s", sym, exc)
                    skipped[sym] = f"lỗi tải nến: {exc}"
                    continue
                logger.warning("[AutoPilotBAB] %s klines failed: %s", sym, exc)
                self._kline_err[sym] = str(exc)[:100]
                with self._lock:
                    cnt = self._data["kline_fail"]["counts"]
                    cnt[sym] = int(cnt.get(sym, 0)) + 1
                    self._persist()
                abort = True
                continue
            if len(t) < WB + 1:
                skipped[sym] = "ít hơn 31 nến ngày"
                continue
            if not np.array_equal(t[-(WB + 1):], want):
                skipped[sym] = "thiếu nến"
                continue
            cc = c[-(WB + 1):]
            if not (np.all(np.isfinite(cc)) and np.all(cc > 0)) or not np.std(np.diff(np.log(cc))) > 0:
                skipped[sym] = "dữ liệu lỗi"
                continue
            closes[sym] = cc
        if abort:
            return None
        with self._lock:
            d = self._data
            prev = d["signals"].get(str(D - DAY_MS))
            if prev is not None:
                src = "signal"
                pl, ps = (prev.get("long", []), prev.get("short", [])) if prev.get("weights") else ([], [])
            else:
                src = "positions" if d["positions"] else "none"
                pl = sorted(s for s, p in d["positions"].items() if p["side"] > 0)
                ps = sorted(s for s, p in d["positions"].items() if p["side"] < 0)
        b = betas(closes, bc)
        long, short = build_legs(b, pl, ps) if b else ([], [])
        if not b:
            w, reason = {}, "phương sai BTC = 0"
        elif not long:
            w, reason = {}, f"chỉ {len(b)} coin hợp lệ (cần ≥ {2*K+2})"
        else:
            w, reason = leg_weights(long, short, b)
        rec = {"day": D, "computed_at": now, "betas": {s: round(v, 6) for s, v in b.items()},
               "long": long, "short": short, "weights": w, "flat_reason": reason, "skipped": skipped,
               "hyst_source": src, "exec_day": D + DAY_MS, "exec_at": (D + 2 * DAY_MS) / 1000 + EXEC_GRACE_SEC}
        with self._lock:
            sig = self._data["signals"]
            sig[str(D)] = rec
            for k in sorted(sig, key=int)[:-2]:
                sig.pop(k)
            self._data["error"] = ""
            self._persist()
        if w:
            self._event("signal", f"Tín hiệu ngày {_ddmm(D)}: LONG {', '.join(map(_coin, long))} · "
                                  f"SHORT {', '.join(map(_coin, short))} (thực thi {vn_full_date(rec['exec_at'])})")
        else:
            self._event("signal", f"Tín hiệu ngày {_ddmm(D)} phẳng: {reason}")
        return rec
    # ---------------- daily step / execution ----------------
    def _daily_step(self):
        now = self._now()
        _, D = self._day_bounds(now)
        due = D - DAY_MS
        dropped = []
        with self._lock:
            d = self._data
            for k in list(d["signals"]):
                if int(k) < due:
                    d["signals"].pop(k)
                    if int(k) != d["last_exec_day"]:
                        dropped.append(int(k))
            if dropped:
                self._persist()
            S = copy.deepcopy(d["signals"].get(str(due)))
            last = d["last_exec_day"]
        for k in dropped:
            self._event("skip", f"Bỏ tín hiệu ngày {_ddmm(k)}: đã quá hạn")
        if S is not None and last != S["day"]:
            if self._can_trade():
                self._execute(S)
            else:
                with self._lock:
                    log = self._data["pause_logged_day"] != S["day"]
                    self._data["pause_logged_day"] = S["day"]
                    self._persist()
                if log:
                    self._event("skip", "Bỏ qua thực thi: bot đang Pause")
        self._compute_signal(now)
    def _execute(self, S):
        cap = self._exec_capital()        # theo vốn riêng của BAB, để mức sụt 30% bám vốn đang dùng
        if cap <= 0:
            self._set_error("Bỏ thực thi: vốn = 0")
            return
        with self._lock:
            self._data["exec_in_progress"] = S["day"]
            self._persist()
            positions = copy.deepcopy(self._data["positions"])
        weights = S.get("weights") or {}
        placed, skipped = [], []
        closes, reduces, increases, opens = [], [], [], []
        def skip(s, why):
            skipped.append({"symbol": s, "reason": why})
        for s in sorted(set(weights) | set(positions)):
            try:
                px = _num(self.exchange.get_ticker_price(s))
                if px <= 0:
                    raise ValueError("price <= 0")
            except Exception as exc:
                logger.warning("[AutoPilotBAB] price %s failed: %s", s, exc)
                skip(s, "không lấy được giá")
                continue
            tn = float(weights.get(s, 0.0)) * cap
            pos = positions.get(s)
            side = pos["side"] if pos else 0
            held = side * float(pos["qty"]) if pos else 0.0
            tq = tn / px
            diff = tq - held
            ref = max(abs(tn), abs(held) * px)
            try:
                step, max_q, dec, min_n = self.lot_fn(s)
            except Exception as exc:
                logger.warning("[AutoPilotBAB] lot %s failed: %s", s, exc)
                skip(s, "không lấy được lot")
                continue
            tside = 1 if tn > 0 else (-1 if tn < 0 else 0)
            def sized(q):
                q = round_qty(q, step, dec)
                if q < step or q * px < min_n:
                    return None, ""
                if q > max_q:
                    return round_qty(max_q, step, dec), "giới hạn maxQty sàn"
                return q, ""
            if held != 0 and (tside == 0 or tside != side):
                closes.append((s, side, abs(held) * px))
                if tside != 0:
                    q, note = sized(abs(tq))
                    if q is None:
                        skip(s, "dưới min notional")
                    else:
                        opens.append((s, tside, q, px, note, True))
                continue
            if abs(diff) * px < REBALANCE_MIN_FRAC * ref:
                skip(s, SKIP_SMALL)
                continue
            if abs(tq) < abs(held):
                q = round_qty(abs(diff), step, dec)
                if q < step or q * px < min_n:
                    skip(s, "dưới min notional/lot")
                    continue
                reduces.append((s, side, q, px))
                continue
            q, note = sized(abs(diff))
            if q is None:
                skip(s, "dưới min notional")
                continue
            if held:
                increases.append((s, tside, q, px, note))
            else:
                opens.append((s, tside, q, px, note, False))
        side_txt = lambda x: "LONG" if x > 0 else "SHORT"
        # Phase A
        results = {}
        for s, side, notional in closes:
            r = results[s] = self._reduce(s, None, "rebalance")
            if r == "done":
                placed.append({"symbol": s, "action": f"ĐÓNG {side_txt(side)}", "notional": round(notional, 2), "note": ""})
            else:
                skip(s, f"đóng chưa được ({r})")
        for s, side, q, px in reduces:
            r = self._reduce(s, q, "rebalance")
            if r == "done":
                placed.append({"symbol": s, "action": f"GIẢM {side_txt(side)}", "notional": -round(q * px, 2), "note": ""})
            else:
                skip(s, f"giảm chưa được ({r})")
        # Phase B
        free, max_pos, cap_err = 0, 0, ""
        try:
            free, max_pos = self.capacity_fn()
            free, max_pos = int(free), int(max_pos)
        except Exception as exc:
            logger.warning("[AutoPilotBAB] capacity failed: %s", exc)
            free, cap_err = 0, "không kiểm tra được số lệnh"
        if len(opens) > free:
            why = cap_err or f"thiếu chỗ: BAB tối đa {max_pos} coin, còn trống {free}, cần {len(opens)}"
            for o in opens:
                skip(o[0], why)
            opens = []
        # Phase C
        for s, side, q, px, note in increases:
            r = self._enter(s, side, q, True, px)
            if r == "sent":
                placed.append({"symbol": s, "action": f"THÊM {side_txt(side)}", "notional": round(q * px, 2), "note": note})
            else:
                skip(s, r)
        for s, side, q, px, note, flip in opens:
            if flip:
                with self._lock:
                    still = s in self._data["positions"]
                if results.get(s) != "done" or still:
                    skip(s, "chưa đóng được chiều cũ")
                    continue
            r = self._enter(s, side, q, False, px)
            if r == "sent":
                placed.append({"symbol": s, "action": f"MỞ {side_txt(side)}", "notional": round(q * px, 2), "note": note})
            else:
                skip(s, r)
        with self._lock:
            self._data.update(last_exec_day=S["day"], exec_in_progress=0,
                              last_exec={"day": S["day"], "placed": placed, "skipped": skipped,
                                         "capacity": {"free": free, "max": max_pos}})
            self._persist()
        self._event("exec", f"Thực thi tín hiệu ngày {_ddmm(S['day'])}: đặt {len(placed)}, bỏ qua {len(skipped)}")
        self._notify(self._summary(S, cap, placed, skipped))
    def _summary(self, S, cap, placed, skipped):
        lines = [f"⚖️ <b>BAB rebalance</b> {vn_full_date(self._now())}",
                 f"Vốn BAB ${cap:.2f} · LONG {', '.join(map(_coin, S.get('long', []))) or '-'} · "
                 f"SHORT {', '.join(map(_coin, S.get('short', []))) or '-'}"]
        if not S.get("weights"):
            lines.append(f"Tín hiệu phẳng: {S.get('flat_reason') or FLAT_BETA}, đóng hết vị thế BAB")
        if not placed and all(x["reason"] == SKIP_SMALL for x in skipped):
            lines.append("không thay đổi (mọi chênh lệch < 20%)")
            return "\n".join(lines)
        lines.append(f"Đã đặt: {len(placed)}")
        for p in placed:
            n = p["notional"]
            amt = f"−${abs(n):.2f}" if n < 0 else f"${n:.2f}"
            lines.append(f"• {p['action']} {_coin(p['symbol'])} {amt}" + (f" ({p['note']})" if p.get("note") else ""))
        lines.append(f"Bỏ qua: {len(skipped)}")
        for x in skipped:
            lines.append(f"• {_coin(x['symbol'])}: {x['reason']}")
        return "\n".join(lines)
    # ---------------- snapshot ----------------
    def snapshot(self):
        with self._lock:
            d = copy.deepcopy(self._data)
        fb = self._full_base()                    # có thể gọi v2 full_base (cache 60s)
        cap = float(d["bab_pct"]) * fb
        positions, unreal = {}, 0.0
        for s, p in d["positions"].items():
            mark = float(d["marks"].get(s) or 0)
            px = mark if mark > 0 else float(p["entry"])
            upnl = p["side"] * (px - p["entry"]) * p["qty"]
            unreal += upnl
            positions[s] = dict(p, mark=mark, upnl=round(upnl, 4), notional=round(p["qty"] * px, 2),
                                unprotected=bool(p.get("unprotected")))
        on = d["enabled"]
        eq = (float(d["start_capital"]) + float(d["realized_since_enable"]) + unreal) if (on or d["positions"]) else cap
        peak = float(d["peak"])
        dd = max(0.0, (1 - eq / peak) * 100) if on and peak > 0 else 0.0
        if on and float(d["start_capital"]) > 0:
            cap = max(0.0, eq)                    # vốn vào lệnh = vốn riêng BAB (như _execute)
        newest = d["signals"][max(d["signals"], key=int)] if d["signals"] else {}
        b = newest.get("betas", {})
        legs = {"long": [{"symbol": s, "beta": b.get(s)} for s in newest.get("long", [])],
                "short": [{"symbol": s, "beta": b.get(s)} for s in newest.get("short", [])]}
        weights = newest.get("weights") or {}
        rows = []
        for s in sorted(set(weights) | set(positions)):
            w = float(weights.get(s, 0.0))
            p = positions.get(s)
            held = p["side"] * p["notional"] if p else 0.0
            tgt = w * cap
            rows.append({"symbol": s, "leg": "LONG" if w > 0 else ("SHORT" if w < 0 else "—"), "beta": b.get(s),
                         "target_notional": round(tgt, 2), "held_notional": round(held, 2), "diff": round(tgt - held, 2)})
        if newest:
            nxt = newest.get("exec_at")
        elif on:
            today_open, _ = self._day_bounds(self._now())
            nxt = (today_open + 2 * DAY_MS) / 1000 + EXEC_GRACE_SEC
        else:
            nxt = None
        lev = int(d["leverage"])
        err = d["error"] or ("AutoPilot v2 chưa khởi động" if self.full_base_fn is None else "")
        return {"enabled": on, "bab_pct": d["bab_pct"], "leverage": lev, "leverage_choices": list(LEVERAGE_CHOICES),
                "pct_range": [PCT_MIN, PCT_MAX], "capital": round(cap, 2), "full_base": round(fb, 2),
                "start_capital": round(float(d["start_capital"]), 2), "peak": round(peak, 2),
                "sleeve_equity": round(eq, 2), "drawdown_pct": round(dd, 2),
                "realized": round(float(d["realized_total"]), 4),
                "realized_since_enable": round(float(d["realized_since_enable"]), 4),
                "unrealized": round(unreal, 4), "halted_reason": d["halted_reason"], "close_all": d["close_all"],
                "positions": positions,
                "orphan_stops": [{"symbol": o.get("symbol"), "since": o.get("since"),
                                  "kept": o.get("keep_while_side") is not None} for o in d["orphan_stops"]],
                "signal": newest, "legs": legs, "rows": rows, "next_rebalance_ts": nxt,
                "last_exec": d["last_exec"], "events": d["events"], "closed": d["closed"],
                "max_dd": MAX_DD, "stop_pct": round(min(STOP_DIST, 0.9 / lev) * 100, 1),
                "backtest_note": BACKTEST_NOTE, "error": err, "version": "bab", "available": True}
