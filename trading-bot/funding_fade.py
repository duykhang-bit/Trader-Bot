"""Funding-extreme fade — PAPER ONLY (theo dõi, không đặt lệnh thật).

Rule (backtest 01–11/2026, 118 coin, train 01–07 / test 08–11:
thắng 72% / 75%, TB +0.25% / +0.37% mỗi lệnh sau phí + funding):
- Funding ≥ +0.15% (hoặc ≤ −0.15%) 2 kỳ liên tiếp → phe đông quá lâu.
- Trong 12h sau kỳ funding thứ 2, chờ nến 1h đã đóng quay đầu ngược phe đông
  (short: nến đỏ và close < close trước; long: nến xanh và close > close trước).
- Vào ở giá open nến 1h kế tiếp. TP 3%, SL 10%, giữ tối đa 48h.
- Phí 0.08%/chiều (taker + trượt giá) + funding thực tế trong lúc giữ.

Chỉ dùng API public (ticker/24hr mỗi giờ, fundingRate mỗi giờ, klines 1h cho
coin đang canh/đang giữ). Không có đường đặt lệnh trong module này.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

PERSISTENCE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "funding_fade.json")
UNIVERSE_N = 118
FUNDING_TH = 0.0015
PERSIST = 2
CONFIRM_WINDOW_H = 12
TP_PCT = 3.0
SL_PCT = 10.0
HOLD_H = 48
SIDE_COST = 0.0008
CHECK_SEC = 300
REFRESH_SEC = 3600
HOUR_MS = 3_600_000


def _f(x, d=0.0):
    try:
        v = float(x)
        return v if v == v else d
    except (TypeError, ValueError):
        return d


def signal_from_prints(rates):
    """rates: newest-last funding rates. Return -1 short / +1 long / 0."""
    if len(rates) < PERSIST:
        return 0
    last = rates[-PERSIST:]
    if all(r >= FUNDING_TH for r in last):
        return -1
    if all(r <= -FUNDING_TH for r in last):
        return 1
    return 0


def confirm_index(klines, side, after_ms, now_ms):
    """Index of the first CLOSED 1h bar opened at/after after_ms that turns
    against the crowd, provided a following bar exists (its open = entry)."""
    for i in range(1, len(klines) - 1):
        k, prev = klines[i], klines[i - 1]
        if int(k[0]) < after_ms or int(k[6]) >= now_ms:
            continue
        o, c, pc = _f(k[1]), _f(k[4]), _f(prev[4])
        if (side < 0 and c < o and c < pc) or (side > 0 and c > o and c > pc):
            return i
    return None


def evaluate(trade, klines, funding, now_ms):
    """Return closed result dict or None if still open. klines: 1h bars."""
    e, side = trade["entry"], trade["side"]
    sl = e * (1 - side * SL_PCT / 100)
    tp = e * (1 + side * TP_PCT / 100)
    exp = trade["entry_ms"] + HOLD_H * HOUR_MS
    exit_px = reason = exit_ms = None
    for k in klines:
        t0 = int(k[0])
        if t0 < trade["entry_ms"] or int(k[6]) >= now_ms:
            continue
        h, l = _f(k[2]), _f(k[3])
        if (side > 0 and l <= sl) or (side < 0 and h >= sl):
            exit_px, reason, exit_ms = sl, "SL", int(k[6])
            break
        if (side > 0 and h >= tp) or (side < 0 and l <= tp):
            exit_px, reason, exit_ms = tp, "TP", int(k[6])
            break
        if int(k[6]) + 1 >= exp:
            exit_px, reason, exit_ms = _f(k[4]), "TIME", int(k[6])
            break
    if exit_px is None:
        return None
    fund = sum(r for t, r in funding if trade["entry_ms"] < t <= exit_ms)
    pnl = side * (exit_px - e) / e - side * fund - 2 * SIDE_COST
    return {**trade, "exit": exit_px, "exit_ms": exit_ms, "reason": reason,
            "funding": fund, "pnl_pct": round(pnl * 100, 4)}


class FundingFadeService:
    def __init__(self, exchange, *, now_fn=time.time, persistence_file=PERSISTENCE_FILE):
        self.exchange = exchange
        self._now = now_fn
        self._file = persistence_file
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._data = {"enabled": True, "mode": "PAPER_ONLY", "universe": [], "last_refresh": 0.0,
                      "funding": {}, "armed": {}, "open": {}, "closed": [], "errors": [],
                      "updated_at": 0.0}
        self._load()

    # ---------- persistence ----------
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
            logger.warning("[FundingFade] load failed: %s", exc)

    def _persist(self):
        try:
            os.makedirs(os.path.dirname(self._file), exist_ok=True)
            tmp = self._file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False)
            os.replace(tmp, self._file)
        except Exception as exc:
            logger.warning("[FundingFade] persist failed: %s", exc)

    def _error(self, msg):
        with self._lock:
            self._data["errors"] = (self._data["errors"] + [{"ts": self._now(), "error": str(msg)[:200]}])[-20:]

    # ---------- public ----------
    def snapshot(self):
        with self._lock:
            d = copy.deepcopy(self._data)
        d.pop("funding", None)
        closed = d.get("closed", [])
        n = len(closed)
        wins = sum(1 for c in closed if c["pnl_pct"] > 0)
        d["stats"] = {"trades": n, "wins": wins, "win_rate": round(wins / n * 100, 1) if n else 0.0,
                      "sum_pct": round(sum(c["pnl_pct"] for c in closed), 3),
                      "avg_pct": round(sum(c["pnl_pct"] for c in closed) / n, 3) if n else 0.0}
        d["rules"] = {"funding_th_pct": FUNDING_TH * 100, "persist": PERSIST, "tp_pct": TP_PCT,
                      "sl_pct": SL_PCT, "hold_h": HOLD_H, "confirm_window_h": CONFIRM_WINDOW_H}
        return d

    def toggle(self, enabled):
        with self._lock:
            self._data["enabled"] = bool(enabled)
            self._persist()
        return {"ok": True, "enabled": bool(enabled)}

    def start(self):
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(target=self._worker, name="funding-fade", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, timeout=5):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    # ---------- worker ----------
    def _worker(self):
        while not self._stop.is_set():
            try:
                with self._lock:
                    on = self._data["enabled"]
                if on:
                    self.run_once()
            except Exception as exc:
                logger.warning("[FundingFade] worker error: %s", exc)
                self._error(exc)
            self._stop.wait(CHECK_SEC)

    def _refresh(self, now):
        tick = self.exchange._get("/fapi/v1/ticker/24hr") or []
        tick = [t for t in tick if str(t.get("symbol", "")).endswith("USDT") and "_" not in t["symbol"]]
        tick.sort(key=lambda t: -_f(t.get("quoteVolume")))
        universe = [t["symbol"] for t in tick[:UNIVERSE_N]]
        # Without a symbol Binance returns the OLDEST `limit` rows from startTime,
        # so paginate forward (window 17h covers 2 prints of 8h-interval coins).
        rows, start = [], int((now - 17 * 3600) * 1000)
        for _ in range(10):
            page = self.exchange._get("/fapi/v1/fundingRate", {"startTime": start, "limit": 1000}) or []
            rows += page
            if len(page) < 1000:
                break
            start = int(page[-1]["fundingTime"]) + 1
        rows.sort(key=lambda r: int(r["fundingTime"]))
        with self._lock:
            fund = self._data["funding"]
            for r in rows:
                s = r.get("symbol")
                if not s:
                    continue
                lst = fund.setdefault(s, [])
                t, v = int(r["fundingTime"]), _f(r.get("fundingRate"))
                if not lst or t > lst[-1][0]:
                    lst.append([t, v])
                fund[s] = lst[-20:]
            self._data["universe"] = universe
            self._data["last_refresh"] = now
            # arm new signals
            for s in universe:
                lst = fund.get(s, [])
                side = signal_from_prints([v for _, v in lst])
                if not side:
                    continue
                print_ms = lst[-1][0]
                if s in self._data["open"]:
                    continue
                a = self._data["armed"].get(s)
                if a and a["print_ms"] >= print_ms:
                    continue
                if any(c["symbol"] == s and c.get("print_ms") == print_ms for c in self._data["closed"][-50:]):
                    continue
                self._data["armed"][s] = {"symbol": s, "side": side, "print_ms": print_ms,
                                          "rates": [v for _, v in lst[-PERSIST:]], "armed_at": now}
                logger.info("[FundingFade] ARM %s %s funding=%s", s, "SHORT" if side < 0 else "LONG",
                            [round(v * 100, 3) for _, v in lst[-PERSIST:]])
            self._persist()

    def run_once(self):
        now = self._now()
        now_ms = int(now * 1000)
        with self._lock:
            due = now - _f(self._data["last_refresh"]) >= REFRESH_SEC
        if due:
            self._refresh(now)
        with self._lock:
            armed = copy.deepcopy(self._data["armed"])
            opened = copy.deepcopy(self._data["open"])
            fund = copy.deepcopy(self._data["funding"])
        # armed → confirm/expire
        for s, a in armed.items():
            if now_ms > a["print_ms"] + CONFIRM_WINDOW_H * HOUR_MS + HOUR_MS:
                with self._lock:
                    self._data["armed"].pop(s, None)
                continue
            kl = self.exchange.get_klines(s, "1h", limit=16) or []
            i = confirm_index(kl, a["side"], a["print_ms"], now_ms)
            if i is None:
                continue
            nxt = kl[i + 1]
            trade = {"symbol": s, "side": a["side"], "print_ms": a["print_ms"], "rates": a["rates"],
                     "entry": _f(nxt[1]), "entry_ms": int(nxt[0]), "confirm_ms": int(kl[i][0])}
            if trade["entry"] <= 0:
                continue
            with self._lock:
                self._data["armed"].pop(s, None)
                self._data["open"][s] = trade
            logger.info("[FundingFade] PAPER OPEN %s %s @ %s", s, "SHORT" if a["side"] < 0 else "LONG", trade["entry"])
        # open → evaluate
        with self._lock:
            opened = copy.deepcopy(self._data["open"])
        for s, t in opened.items():
            kl = self.exchange.get_klines(s, "1h", limit=HOLD_H + 4) or []
            res = evaluate(t, kl, [tuple(x) for x in fund.get(s, [])], now_ms)
            if res is None:
                continue
            with self._lock:
                self._data["open"].pop(s, None)
                self._data["closed"] = (self._data["closed"] + [res])[-500:]
            logger.info("[FundingFade] PAPER CLOSE %s %s %s pnl=%+.2f%%", s, res["reason"],
                        "SHORT" if t["side"] < 0 else "LONG", res["pnl_pct"])
        with self._lock:
            self._data["updated_at"] = now
            self._persist()
