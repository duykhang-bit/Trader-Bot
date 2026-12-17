#!/usr/bin/env python3
"""Read-only review of the REAL Binance USD-M futures history.

(A) Why do Quick Short wins get wiped out by single big losers, and which simple
    rule changes would have stopped that?  (rebuild round trips from fills,
    attribute sources from the bot trade_log, overlay rules on 1m candles)
(B) Does a 1m/15m mean-reversion scalping rule set have an edge after costs?

Inputs : data/live/trades_dump.json (income + userTrades + trade_log notes)
         public Binance futures 1m klines from data.binance.vision (cached in
         data/live/klines/, gitignored).  No API keys, no orders, no server.
Outputs: reports/trade_review.json, reports/trade_review.md

Run:  nice python3 trade_review_research.py
"""
from __future__ import annotations

import io
import json
import math
import time
import warnings
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import strategy_lab as lab  # indicators (rsi/atr/sma) + 1h cache helper

ROOT = Path(__file__).resolve().parent
DUMP = ROOT / "data" / "live" / "trades_dump.json"
KDIR = ROOT / "data" / "live" / "klines"
OUT_JSON = ROOT / "reports" / "trade_review.json"
OUT_MD = ROOT / "reports" / "trade_review.md"
ARCH = "https://data.binance.vision/data/futures/um"
VN = timezone(timedelta(hours=7))
MIN = 60_000
MATCH_WINDOW_MS = 120_000
TAKER = 0.0005
SLIP = 0.0002

# ───────────────────────────── helpers ─────────────────────────────

def utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def vn_str(ms):
    return utc(ms).astimezone(VN).strftime("%Y-%m-%d %H:%M")


def r2(x, n=2):
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return None
    return round(float(x), n)


def stats(pnls):
    p = np.asarray([x for x in pnls if x is not None], dtype=float)
    n = len(p)
    if n == 0:
        return {"n": 0}
    w, l = p[p > 0], p[p <= 0]
    gw, gl = w.sum(), -l.sum()
    aw = w.mean() if len(w) else 0.0
    al = l.mean() if len(l) else 0.0
    big = p.min()
    return {
        "n": n, "wins": int(len(w)), "losses": int(len(l)),
        "win_rate": r2(len(w) / n * 100, 1),
        "avg_win": r2(aw, 3), "avg_loss": r2(al, 3),
        "profit_factor": r2(gw / gl, 2) if gl > 0 else None,
        "total": r2(p.sum(), 2), "expectancy": r2(p.mean(), 3),
        "largest_loss": r2(big, 2), "largest_win": r2(p.max(), 2),
        "largest_loss_in_avg_wins": r2(-big / aw, 1) if aw > 0 and big < 0 else None,
    }


# ───────────────────────────── kline cache ─────────────────────────────
_VERIFY = True


def http_get(url):
    import requests
    global _VERIFY
    try:
        r = requests.get(url, timeout=60, verify=_VERIFY)
    except requests.exceptions.SSLError:
        if _VERIFY:
            print("  [warn] TLS verify failed (proxy re-signs TLS) -> unverified fetch, public market data only", flush=True)
        _VERIFY = False
        warnings.filterwarnings("ignore")
        r = requests.get(url, timeout=60, verify=False)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.content


def parse_zip(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        text = z.read(z.namelist()[0]).decode()
    rows = []
    for line in text.splitlines():
        if not line or not line[0].isdigit():
            continue
        p = line.split(",")
        rows.append([float(p[0]), float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[5])])
    return np.array(rows, dtype=float) if rows else np.zeros((0, 6))


def _cached(path, url, cache_404):
    if path.exists():
        return np.load(path)
    blob = http_get(url)
    time.sleep(0.12)
    if blob is None:
        arr = np.zeros((0, 6))
        if cache_404:
            np.save(path, arr)
        return arr
    arr = parse_zip(blob)
    np.save(path, arr)
    return arr


def load_1m(sym, days):
    """1m klines [t,o,h,l,c,v] covering the requested UTC dates (futures UM archive)."""
    KDIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    parts = []
    by_month = defaultdict(list)
    for d in sorted(days):
        by_month[(d.year, d.month)].append(d)
    for (y, m), ds in by_month.items():
        nxt = date(y + (m == 12), m % 12 + 1, 1)
        month_done = datetime(nxt.year, nxt.month, nxt.day, tzinfo=timezone.utc) + timedelta(days=2) <= now
        arr = np.zeros((0, 6))
        if month_done:
            arr = _cached(KDIR / f"{sym}-1m-{y}-{m:02d}.npy",
                          f"{ARCH}/monthly/klines/{sym}/1m/{sym}-1m-{y}-{m:02d}.zip", True)
        if len(arr):
            parts.append(arr)
            continue
        for d in ds:
            old = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(days=4) <= now
            a = _cached(KDIR / f"{sym}-1m-{d.isoformat()}.npy",
                        f"{ARCH}/daily/klines/{sym}/1m/{sym}-1m-{d.isoformat()}.zip", old)
            if len(a):
                parts.append(a)
    if not parts:
        return np.zeros((0, 6))
    a = np.concatenate(parts)
    a = a[np.argsort(a[:, 0])]
    _, idx = np.unique(a[:, 0], return_index=True)
    return a[idx]


def days_between(t0, t1):
    d0, d1 = utc(t0).date(), utc(t1).date()
    return {d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)}


def to15(k):
    """Resample 1m -> 15m aligned to UTC quarter hours; returns [t,o,h,l,c] and closed-time."""
    g = (k[:, 0] // 900_000).astype(np.int64)
    df = pd.DataFrame({"g": g, "o": k[:, 1], "h": k[:, 2], "l": k[:, 3], "c": k[:, 4]})
    a = df.groupby("g").agg(o=("o", "first"), h=("h", "max"), l=("l", "min"), c=("c", "last"))
    return a.index.values.astype(np.int64), a[["o", "h", "l", "c"]].values


# ───────────────────────────── (1) rebuild round trips ─────────────────────────────

def rebuild(fills_by_sym, income):
    trades, open_left = [], []
    for sym, rows in fills_by_sym.items():
        rows = sorted(rows, key=lambda r: (r["time"], r["id"]))
        pos, cur = 0.0, None
        scale = max(float(r["qty"]) for r in rows)
        eps = 1e-9 * max(1.0, scale)

        def new(t, side, carried):
            return {"symbol": sym, "side": side, "open_ms": t, "events": [], "carried_in": carried,
                    "gross": 0.0, "fees": 0.0, "max_abs_pos": 0.0}

        for r in rows:
            q, px = float(r["qty"]), float(r["price"])
            rp, fee = float(r["realizedPnl"]), float(r["commission"])
            s = 1.0 if r["side"] == "BUY" else -1.0
            if abs(pos) <= eps:
                cur = new(r["time"], "LONG" if s > 0 else "SHORT", rp != 0.0)
                cur["events"].append({"t": r["time"], "kind": "in", "px": px, "qty": q, "fee": fee,
                                      "maker": r["maker"], "orderId": r["orderId"]})
                cur["fees"] += fee
                pos = s * q
            elif (s > 0) == (pos > 0):
                cur["events"].append({"t": r["time"], "kind": "in", "px": px, "qty": q, "fee": fee,
                                      "maker": r["maker"], "orderId": r["orderId"]})
                cur["fees"] += fee
                pos += s * q
            else:
                cq = min(q, abs(pos))
                frac = cq / q
                cur["events"].append({"t": r["time"], "kind": "out", "px": px, "qty": cq, "fee": fee * frac,
                                      "maker": r["maker"], "orderId": r["orderId"]})
                cur["gross"] += rp
                cur["fees"] += fee * frac
                pos += s * cq
                if abs(pos) <= eps:
                    cur["close_ms"] = r["time"]
                    trades.append(cur)
                    pos, cur = 0.0, None
                    rem = q - cq
                    if rem > eps:  # flip
                        cur = new(r["time"], "LONG" if s > 0 else "SHORT", False)
                        cur["events"].append({"t": r["time"], "kind": "in", "px": px, "qty": rem,
                                              "fee": fee * (1 - frac), "maker": r["maker"], "orderId": r["orderId"]})
                        cur["fees"] += fee * (1 - frac)
                        pos = s * rem
            if cur is not None:
                cur["max_abs_pos"] = max(cur["max_abs_pos"], abs(pos))
        if cur is not None and abs(pos) > eps:
            cur["open_qty"] = abs(pos)
            open_left.append(cur)

    fund = defaultdict(list)
    ins = defaultdict(list)
    for r in income:
        if r["incomeType"] == "FUNDING_FEE":
            fund[r["symbol"]].append((r["time"], float(r["income"])))
        elif r["incomeType"] == "INSURANCE_CLEAR":
            ins[r["symbol"]].append((r["time"], float(r["income"])))
    used_f, used_i = set(), set()
    for tr in trades:
        a, b = tr["open_ms"], tr["close_ms"]
        tr["funding_events"] = [(t, v) for t, v in fund[tr["symbol"]] if a <= t <= b + 1000]
        tr["funding"] = sum(v for _, v in tr["funding_events"])
        used_f.update((tr["symbol"], t) for t, _ in tr["funding_events"])
        ii = [(t, v) for t, v in ins[tr["symbol"]] if a <= t <= b + 60_000]
        tr["insurance"] = sum(v for _, v in ii)
        tr["liquidated"] = bool(ii)
        used_i.update((tr["symbol"], t) for t, _ in ii)
        ins_q = sum(e["qty"] for e in tr["events"] if e["kind"] == "in")
        tr["entry_qty"] = ins_q
        tr["avg_entry"] = sum(e["px"] * e["qty"] for e in tr["events"] if e["kind"] == "in") / ins_q
        outs = [e for e in tr["events"] if e["kind"] == "out"]
        oq = sum(e["qty"] for e in outs)
        tr["avg_exit"] = sum(e["px"] * e["qty"] for e in outs) / oq
        tr["notional"] = tr["avg_entry"] * ins_q
        tr["max_notional"] = tr["avg_entry"] * tr["max_abs_pos"]
        tr["net"] = tr["gross"] - tr["fees"] + tr["funding"] + tr["insurance"]
        tr["hold_min"] = (tr["close_ms"] - tr["open_ms"]) / MIN
        # count ORDERS (one market order can fill in several pieces)
        tr["n_entries"] = len({e["orderId"] for e in tr["events"] if e["kind"] == "in"})
        tr["n_entry_fills"] = sum(1 for e in tr["events"] if e["kind"] == "in")
        tr["n_exits"] = len({e["orderId"] for e in outs})
        # averaging into a loser: an add ORDER filled at a worse price than the running average
        avg, qq, worse, seen = 0.0, 0.0, 0, set()
        sgn = 1 if tr["side"] == "LONG" else -1
        for e in tr["events"]:
            if e["kind"] == "in":
                if e["orderId"] not in seen:
                    seen.add(e["orderId"])
                    if qq > 0 and sgn * (e["px"] - avg) < 0:
                        worse += 1
                avg = (avg * qq + e["px"] * e["qty"]) / (qq + e["qty"])
                qq += e["qty"]
            else:
                qq -= e["qty"]
        tr["adds_worse"] = worse
        tr["exit_taker"] = all(not e["maker"] for e in outs)
    unassigned_f = sum(v for s, l in fund.items() for t, v in l if (s, t) not in used_f)
    unassigned_i = sum(v for s, l in ins.items() for t, v in l if (s, t) not in used_i)
    trades.sort(key=lambda t: t["open_ms"])
    return trades, open_left, unassigned_f, unassigned_i


# ───────────────────────────── (2) source attribution ─────────────────────────────

def note_cat(note):
    n = (note or "").lower()
    if n == "quick_trade":
        return "quick_trade"
    if n in ("closed_external", "closed_startup_sync"):
        return "unlabeled_log"
    if n.startswith(("pump", "spike", "ws_pump", "confirmed_top")):
        return "pump"
    if "autopilot" in n:
        return "autopilot"
    if n.startswith("copy"):
        return "copy"
    if n.startswith(("auto_liq", "armed")):
        return "auto_liq/armed"
    if n.startswith(("mss", "web_", "scan")) or "scan" in n:
        return "scan"
    if n.startswith("intraday"):
        return "intraday"
    if n.startswith("cross_sectional"):
        return "cross_sectional"
    return "other_tagged"


def note_ms(n, offset_h):
    t = datetime.strptime(n["time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return int((t - timedelta(hours=offset_h)).timestamp() * 1000)


def entry_index(trades):
    idx = defaultdict(list)
    for ti, tr in enumerate(trades):
        for ei, e in enumerate(tr["events"]):
            if e["kind"] == "in":
                idx[(tr["symbol"], tr["side"])].append((e["t"], ti, ei))
    return idx


def best_offset(notes, idx):
    scores = {}
    for off in range(-12, 15):
        c = 0
        for n in notes:
            tm = note_ms(n, off)
            if any(abs(t - tm) <= MATCH_WINDOW_MS for t, _, _ in idx.get((n["symbol"], n["side"]), [])):
                c += 1
        scores[off] = c
    off = max(scores, key=scores.get)
    return off, scores


def attribute(trades, notes, offset_h):
    idx = entry_index(trades)
    for tr in trades:
        tr["notes"] = []
    unmatched = 0
    for n in notes:
        tm = note_ms(n, offset_h)
        cands = [(abs(t - tm), ti, ei) for t, ti, ei in idx.get((n["symbol"], n["side"]), [])
                 if abs(t - tm) <= MATCH_WINDOW_MS]
        if not cands:
            unmatched += 1
            continue
        _, ti, ei = min(cands)
        trades[ti]["notes"].append({"ev": ei, "note": n["note"], "cat": note_cat(n["note"]),
                                    "sl": n.get("sl") or 0, "tp": n.get("tp") or 0, "entry": n.get("entry"),
                                    "dt_s": round((tm - trades[ti]["events"][ei]["t"]) / 1000, 1)})
    for tr in trades:
        ns = sorted(tr["notes"], key=lambda x: x["ev"])
        first = [x for x in ns if x["ev"] == 0]
        src = first[0] if first else (ns[0] if ns else None)
        tr["source"] = src["cat"] if src else "manual/other"
        tr["source_note"] = src["note"] if src else None
        tr["opened_by_note"] = bool(first)
        cats = {x["cat"] for x in ns}
        tr["has_quick_note"] = "quick_trade" in cats
        tr["note_sl"] = src["sl"] if src else 0
        tr["note_tp"] = src["tp"] if src else 0
        tr["n_notes"] = len(ns)
    return unmatched


# ───────────────────────────── (3) candle-based trade context ─────────────────────────────

def bar_slice(K, t0, t1):
    a = np.searchsorted(K[:, 0], (t0 // MIN) * MIN)
    b = np.searchsorted(K[:, 0], (t1 // MIN) * MIN, side="right")
    return a, b


def enrich_with_candles(trades, KL):
    for tr in trades:
        tr["has_candles"] = False
        K = KL.get(tr["symbol"])
        if K is None or not len(K):
            continue
        a, b = bar_slice(K, tr["open_ms"], tr["close_ms"])
        need = int(tr["close_ms"] // MIN - tr["open_ms"] // MIN) + 1
        pre_a = np.searchsorted(K[:, 0], tr["open_ms"] - 24 * 3600_000)
        if pre_a >= len(K) or b - a < max(1, 0.98 * need) or K[pre_a, 0] > tr["open_ms"] - 23 * 3600_000:
            continue
        tr["has_candles"] = True
        seg = K[a:b]
        e = tr["avg_entry"]
        if tr["side"] == "SHORT":
            mae = (seg[:, 2].max() / e - 1) * 100
            mfe = (1 - seg[:, 3].min() / e) * 100
        else:
            mae = (1 - seg[:, 3].min() / e) * 100
            mfe = (seg[:, 2].max() / e - 1) * 100
        tr["mae_pct"], tr["mfe_pct"] = mae, mfe
        i0 = np.searchsorted(K[:, 0], (tr["open_ms"] // MIN) * MIN) - 1  # last closed bar before entry
        p_now = K[i0, 4]
        p_24 = K[pre_a, 1]
        tr["pre24_pct"] = (p_now / p_24 - 1) * 100
        tr["pre1h_pct"] = (p_now / K[max(0, i0 - 59), 1] - 1) * 100
        # 15m context at entry
        h0 = np.searchsorted(K[:, 0], tr["open_ms"] - 3 * 24 * 3600_000)
        g, b15 = to15(K[h0:i0 + 1])
        closed = g < (tr["open_ms"] // 900_000)  # 15m bars fully closed before entry
        g, b15 = g[closed], b15[closed]
        if len(b15) >= 30:
            at = lab.atr(b15[:, 1], b15[:, 2], b15[:, 3], 14)
            tr["atr15"] = float(at[-1])
            o, hh, ll, c = b15[-1]
            tr["rev15_bear"] = bool(c < o and c < b15[-2, 2])   # red 15m closing below prior 15m low
            tr["rev15_bull"] = bool(c > o and c > b15[-2, 1])
        # after exit
        ca, cb = bar_slice(K, tr["close_ms"], tr["close_ms"] + 24 * 3600_000)
        post = K[ca:cb]
        if len(post) > 60:
            x = tr["avg_exit"]
            if tr["side"] == "SHORT":
                tr["post24_adverse_pct"] = (post[:, 2].max() / x - 1) * 100
                tr["post24_close_pct"] = (post[-1, 4] / x - 1) * 100
            else:
                tr["post24_adverse_pct"] = (1 - post[:, 3].min() / x) * 100
                tr["post24_close_pct"] = (1 - post[-1, 4] / x) * 100
        # stop behaviour vs logged SL
        sl = tr.get("note_sl") or 0
        if sl > 0:
            if tr["side"] == "SHORT":
                hit = np.where(seg[:, 2] >= sl * 1.001)[0]
                beyond = (tr["avg_exit"] / sl - 1) * 100
            else:
                hit = np.where(seg[:, 3] <= sl * 0.999)[0]
                beyond = (1 - tr["avg_exit"] / sl) * 100
            tr["exit_beyond_sl_pct"] = beyond
            if len(hit):
                first_hit = seg[hit[0], 0]
                tr["sl_breach_to_close_min"] = (tr["close_ms"] - first_hit) / MIN
                if tr["sl_breach_to_close_min"] > 3:
                    tr["stop_status"] = "SL bị xuyên nhưng không khớp (không có/đã huỷ/đã dời/không đủ qty)"
                else:
                    tr["stop_status"] = "đóng ngay khi chạm SL"
            else:
                tr["stop_status"] = "đóng trước khi chạm SL"
        else:
            tr["stop_status"] = "không có SL trong nhật ký"


# ───────────────────────────── (4) rule overlay on actual fills ─────────────────────────────

def overlay(tr, K, rule):
    """Replay the actual fills minute by minute and apply an exit/entry rule on 1m candles.
    Stops are checked before targets inside a bar (pessimistic); the entry bar's high/low is
    used for stops only (also pessimistic).  Stop exits pay taker + SLIP, TP pays taker."""
    side = 1 if tr["side"] == "LONG" else -1
    if rule.get("pump_skip") is not None:
        if side == -1 and tr["pre24_pct"] >= rule["pump_skip"] and not tr.get("rev15_bear", False):
            return {"net": 0.0, "skipped": True, "reason": "filtered"}
    a, b = bar_slice(K, tr["open_ms"], tr["close_ms"])
    bars = K[a:b]
    ev = sorted(tr["events"], key=lambda e: e["t"])
    first_bar = (tr["open_ms"] // MIN) * MIN
    first_px = ev[0]["px"]
    pos = avg = gross = fees = 0.0
    decided, n_adds = {}, 0
    best = None
    trail_on = False
    i = 0
    exit_t = None
    reason = "actual"

    def close_all(px, t):
        nonlocal gross, fees, pos
        gross += side * (px - avg) * pos
        fees += TAKER * px * pos
        pos = 0.0
        return t

    for t, o, h, l, c, _ in bars:
        while i < len(ev) and ev[i]["t"] < t + MIN:
            e = ev[i]; i += 1
            if e["kind"] == "in":
                oid = e["orderId"]
                if oid not in decided:          # decide once per ORDER, not per partial fill
                    skip = False
                    if pos > 0:
                        if rule.get("no_avg_down") and side * (e["px"] - avg) < 0:
                            skip = True
                        if rule.get("max_adds") is not None and n_adds >= rule["max_adds"]:
                            skip = True
                        if not skip:
                            n_adds += 1
                    decided[oid] = skip
                if decided[oid]:
                    continue
                avg = (avg * pos + e["px"] * e["qty"]) / (pos + e["qty"])
                pos += e["qty"]
                fees += e["fee"]
            else:
                q = min(e["qty"], pos)
                if q <= 0:
                    continue
                gross += side * (e["px"] - avg) * q
                fees += e["fee"] * q / e["qty"]
                pos -= q
                if pos <= 1e-12:
                    pos = 0.0
                    exit_t = e["t"]
        if exit_t is not None:
            break
        if pos <= 0:
            continue
        adverse = h if side == -1 else l
        fav = l if side == -1 else h
        lv = []
        if rule.get("sl_pct"):
            lv.append(avg * (1 - side * rule["sl_pct"] / 100))
        if rule.get("sl_atr") and tr.get("atr15"):
            lv.append(first_px - side * rule["sl_atr"] * tr["atr15"])
        if rule.get("max_loss"):
            lv.append(avg - side * rule["max_loss"] / pos)
        if trail_on and best is not None:
            lv.append(best * (1 - side * rule["trail"][1] / 100))
        if lv:
            stop = max(lv) if side == 1 else min(lv)
            if (side == -1 and adverse >= stop) or (side == 1 and adverse <= stop):
                px = max(stop, o) if side == -1 else min(stop, o)
                if t == first_bar:
                    px = stop
                px *= (1 - side * SLIP)
                exit_t = close_all(px, t + MIN)
                reason = "stop"
                break
        if rule.get("tp_pct") and t != first_bar:
            tpl = avg * (1 + side * rule["tp_pct"] / 100)
            if (side == -1 and fav <= tpl) or (side == 1 and fav >= tpl):
                px = min(tpl, o) if side == -1 else max(tpl, o)
                exit_t = close_all(px, t + MIN)
                reason = "tp"
                break
        best = fav if best is None else (min(best, fav) if side == -1 else max(best, fav))
        if rule.get("trail") and side * (best - avg) / avg * 100 >= rule["trail"][0]:
            trail_on = True
        if rule.get("time_stop") and (t + MIN - tr["open_ms"]) >= rule["time_stop"] * MIN:
            exit_t = close_all(c * (1 - side * SLIP), t + MIN)
            reason = "time"
            break
    # fills that fall after the last available bar (should be none)
    while exit_t is None and i < len(ev):
        e = ev[i]; i += 1
        if e["kind"] == "out" and pos > 0:
            q = min(e["qty"], pos)
            gross += side * (e["px"] - avg) * q
            fees += e["fee"] * q / e["qty"]
            pos -= q
            if pos <= 1e-12:
                exit_t = e["t"]
    if exit_t is None:
        exit_t = tr["close_ms"]
    funding = sum(v for ft, v in tr["funding_events"] if ft <= exit_t)
    insurance = tr["insurance"] if reason == "actual" else 0.0
    return {"net": gross - fees + funding + insurance, "skipped": False, "reason": reason,
            "hold_min": (exit_t - tr["open_ms"]) / MIN}


def rule_name(r):
    parts = []
    for k in ("sl_pct", "sl_atr", "max_loss", "tp_pct", "time_stop", "pump_skip", "max_adds"):
        if r.get(k) is not None:
            parts.append(f"{k}={r[k]}")
    if r.get("trail"):
        parts.append(f"trail={r['trail'][0]}/{r['trail'][1]}")
    if r.get("no_avg_down"):
        parts.append("no_avg_down")
    return ", ".join(parts) or "actual (no change)"


def run_rule(trs, KL, rule):
    out = []
    for tr in trs:
        rr = dict(rule); rr["_adds"] = 0
        out.append(overlay(tr, KL[tr["symbol"]], rr))
    return out


def rule_families():
    fam = {"baseline": [{}]}
    fam["hard_sl_pct"] = [{"sl_pct": x} for x in (1, 1.5, 2, 3, 5, 8)]
    fam["sl_atr15"] = [{"sl_atr": x} for x in (1, 1.5, 2, 3, 4)]
    fam["max_loss_usd"] = [{"max_loss": x} for x in (1, 2, 3, 5, 10, 20)]
    fam["time_stop_min"] = [{"time_stop": x} for x in (15, 30, 60, 120, 240, 720)]
    fam["take_profit_pct"] = [{"tp_pct": x} for x in (0.5, 1, 1.5, 2, 3, 5)]
    fam["trailing"] = [{"trail": x} for x in ((1, 0.5), (1.5, 0.75), (2, 1), (3, 1.5), (5, 2.5))]
    fam["no_avg_down"] = [{"no_avg_down": True}, {"max_adds": 0}, {"max_adds": 2}]
    fam["pump_filter_24h"] = [{"pump_skip": x} for x in (5, 10, 20, 30, 50)]
    combos = []
    for sl in (None, 2, 3, 5):
        for na in (False, True):
            for pf in (None, 10, 20, 30):
                for ts in (None, 240):
                    for ml in (None, 5):
                        r = {}
                        if sl: r["sl_pct"] = sl
                        if na: r["no_avg_down"] = True
                        if pf: r["pump_skip"] = pf
                        if ts: r["time_stop"] = ts
                        if ml: r["max_loss"] = ml
                        if r:
                            combos.append(r)
    fam["combo"] = combos
    return fam


def quick_short_research(trs, KL, label):
    trs = sorted(trs, key=lambda t: t["open_ms"])
    n_is = int(round(len(trs) * 0.6))
    IS, OOS = trs[:n_is], trs[n_is:]
    res = {"label": label, "n_total": len(trs), "n_in_sample": len(IS), "n_out_of_sample": len(OOS),
           "split_time_vn": vn_str(OOS[0]["open_ms"]) if OOS else None, "families": {}}
    base_is = stats([t["net"] for t in IS])
    base_oos = stats([t["net"] for t in OOS])
    res["actual_in_sample"], res["actual_out_of_sample"] = base_is, base_oos
    best_overall = None
    for fam, rules in rule_families().items():
        rows = []
        for r in rules:
            si = run_rule(IS, KL, r)
            so = run_rule(OOS, KL, r)
            row = {"rule": rule_name(r), "params": r,
                   "in_sample": stats([x["net"] for x in si if not x["skipped"]]),
                   "out_of_sample": stats([x["net"] for x in so if not x["skipped"]]),
                   "is_total": r2(sum(x["net"] for x in si)), "oos_total": r2(sum(x["net"] for x in so)),
                   "is_skipped": sum(x["skipped"] for x in si), "oos_skipped": sum(x["skipped"] for x in so),
                   "is_exit_reasons": dict(Counter(x["reason"] for x in si)),
                   "oos_exit_reasons": dict(Counter(x["reason"] for x in so))}
            row["is_delta"] = r2(row["is_total"] - (base_is.get("total") or 0))
            row["oos_delta"] = r2(row["oos_total"] - (base_oos.get("total") or 0))
            row["all"] = stats([x["net"] for x in si + so if not x["skipped"]])
            row["all_total"] = r2(row["is_total"] + row["oos_total"])
            row["all_delta"] = r2(row["is_delta"] + row["oos_delta"])
            rows.append(row)
        best = max(rows, key=lambda x: x["is_total"])
        res["families"][fam] = {"best_in_sample": best["rule"], "rows": rows}
        if fam != "baseline" and (best_overall is None or best["is_total"] > best_overall["is_total"]):
            best_overall = best
    res["best_overall_in_sample"] = best_overall
    # baseline replay sanity: overlay with no rule should reproduce actual net
    rep = run_rule(trs, KL, {})
    res["replay_check_max_abs_diff"] = r2(max(abs(x["net"] - t["net"]) for x, t in zip(rep, trs)), 4)
    return res


# ───────────────────────────── (5) scalping backtest ─────────────────────────────

def scalp_prepare(K):
    t, o, h, l, c = (K[:, i] for i in range(5))
    g, b15 = to15(K)
    c15 = b15[:, 3]
    mid = lab.sma(c15, 20)
    sd = pd.Series(c15).rolling(20).std(ddof=0).values
    # for 1m bar i, last 15m bar fully closed at the end of bar i
    gi = ((t + MIN) // 900_000).astype(np.int64) - 1
    pos = np.searchsorted(g, gi)
    ok = (pos < len(g)) & (g[np.minimum(pos, len(g) - 1)] == gi)
    pos = np.where(ok, pos, -1)
    rs = lab.rsi(c, 14)
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "mid": mid, "sd": sd, "map": pos, "rsi": rs,
            "day": (t // 86_400_000).astype(np.int64)}


def scalp_trades(P, bbk, lo, hi, tp, sl, T, t0, t1, max_day=5, sides="LS"):
    t, o, h, l, c, rs, mp = P["t"], P["o"], P["h"], P["l"], P["c"], P["rsi"], P["map"]
    valid = mp >= 0
    m = np.where(valid, mp, 0)
    lower = np.where(valid, P["mid"][m] - bbk * P["sd"][m], np.nan)
    upper = np.where(valid, P["mid"][m] + bbk * P["sd"][m], np.nan)
    n = len(t)
    L = np.zeros(n, bool); S = np.zeros(n, bool)
    # bar i-1 = deep drop/spike through the 15m band with extreme 1m RSI, bar i = reversal candle
    L[1:] = (l[:-1] < lower[:-1]) & (rs[:-1] < lo) & (c[1:] > o[1:]) & (c[1:] > c[:-1])
    S[1:] = (h[:-1] > upper[:-1]) & (rs[:-1] > hi) & (c[1:] < o[1:]) & (c[1:] < c[:-1])
    if "L" not in sides: L[:] = False
    if "S" not in sides: S[:] = False
    sig = np.where((L | S) & (t >= t0) & (t < t1))[0]
    out = []
    busy = -1
    perday = Counter()
    for i in sig:
        j = i + 1
        if j >= n or i <= busy or t[j] - t[i] != MIN:
            continue
        d = P["day"][j]
        if perday[d] >= max_day:
            continue
        side = 1 if L[i] else -1
        e = o[j]
        end = min(n, j + T)
        hh, ll = h[j:end], l[j:end]
        if side == 1:
            slv, tpv = e * (1 - sl / 100), e * (1 + tp / 100)
            hs, ht = ll <= slv, hh >= tpv
        else:
            slv, tpv = e * (1 + sl / 100), e * (1 - tp / 100)
            hs, ht = hh >= slv, ll <= tpv
        ks = np.argmax(hs) if hs.any() else 10**9
        kt = np.argmax(ht) if ht.any() else 10**9
        if ks == 10**9 and kt == 10**9:
            k = end - j - 1; x = c[end - 1]; why = "time"
        elif ks <= kt:
            k = ks; x = slv; why = "sl"
            gap = o[j + k]
            if (side == 1 and gap < slv) or (side == -1 and gap > slv):
                x = gap
        else:
            k = kt; x = tpv; why = "tp"
        ret = side * (x / e - 1) * 100
        out.append((t[j], t[j + k] + MIN, side, ret, why))
        busy = j + k
        perday[d] += 1
    return out


def scalp_stats(trs, cost_side_pct, n_coins):
    if not trs:
        return {"n": 0}
    trs = sorted(trs, key=lambda x: x[1])
    r = np.array([x[3] for x in trs]) - 2 * cost_side_pct
    st = stats(r)  # in % of notional per trade
    eq = np.cumsum(r) / n_coins          # equal slot per coin, 1x total exposure
    dd = (np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq).max()
    se = r.std(ddof=1) / math.sqrt(len(r)) if len(r) > 1 else float("nan")
    st.update({"gross_mean_pct": r2(np.mean([x[3] for x in trs]), 4),
               "net_mean_pct": r2(r.mean(), 4),
               "net_mean_ci95_pct": [r2(r.mean() - 1.96 * se, 4), r2(r.mean() + 1.96 * se, 4)],
               "portfolio_return_pct": r2(eq[-1], 2), "portfolio_max_dd_pct": r2(dd, 2),
               "exit_reasons": dict(Counter(x[4] for x in trs)),
               "long_n": int(sum(1 for x in trs if x[2] == 1)), "short_n": int(sum(1 for x in trs if x[2] == -1))})
    return st


# ───────────────────────────── main ─────────────────────────────

def main():
    t_start = time.time()
    D = json.loads(DUMP.read_text())
    income, fills, notes = D["income"], D["fills"], D["notes"]
    inc_tot = Counter()
    for r in income:
        inc_tot[r["incomeType"]] += float(r["income"])
    print("== Income totals (90d) ==")
    for k, v in sorted(inc_tot.items()):
        print(f"  {k:16s} {v:+10.2f}")
    trading_net = sum(v for k, v in inc_tot.items() if k != "TRANSFER")
    print(f"  trading net (excl. transfers) {trading_net:+.2f}")

    trades, open_left, unf, uni = rebuild(fills, income)
    tot_gross = sum(t["gross"] for t in trades)
    print(f"\n== Rebuilt {len(trades)} closed round trips, {len(open_left)} still open; "
          f"gross {tot_gross:+.2f} vs income REALIZED_PNL {inc_tot['REALIZED_PNL']:+.2f}; "
          f"unassigned funding {unf:+.2f}, unassigned insurance {uni:+.2f}")

    idx = entry_index(trades)
    off, scores = best_offset(notes, idx)
    unmatched_notes = attribute(trades, notes, off)
    print(f"== Note time offset chosen: UTC{off:+d}h (matches by offset: "
          f"{ {k: v for k, v in scores.items() if v == max(scores.values()) or k in (0, 7)} }); "
          f"notes unmatched: {unmatched_notes}/{len(notes)}")

    # ── candles ──
    need = defaultdict(set)
    for tr in trades:
        if "_" in tr["symbol"]:
            continue
        need[tr["symbol"]] |= days_between(tr["open_ms"] - 3 * 86_400_000, tr["close_ms"] + 86_400_000)
    # scalping universe
    cnt = Counter(t["symbol"] for t in trades if "_" not in t["symbol"])
    big3 = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    end_day = max(utc(t["close_ms"]).date() for t in trades)
    s_end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=timezone.utc)  # exclusive
    print(f"\n== Downloading/caching 1m futures klines (data.binance.vision) for {len(need)} traded symbols ...", flush=True)
    KL = {}
    for k, sym in enumerate(sorted(need)):
        KL[sym] = load_1m(sym, need[sym])
    # scalping window: last 90 full days that the archive covers
    last_bar = max((KL[s][-1, 0] for s in KL if len(KL[s])), default=0)
    # exclusive end = first UTC midnight after the last fully covered day
    s_end = datetime.fromtimestamp(((last_bar + MIN) // 86_400_000) * 86_400, timezone.utc)
    s_start = s_end - timedelta(days=90)
    s_split = s_start + timedelta(days=60)
    scalp_days = {(s_start - timedelta(days=2)).date() + timedelta(days=i) for i in range(93)}
    scalp_days = {d for d in scalp_days if d < s_end.date()}
    exp_min = 90 * 1440
    universe, cover = [], {}
    for sym, _ in cnt.most_common():
        if sym in big3:
            continue
        k = load_1m(sym, scalp_days)
        a, b = np.searchsorted(k[:, 0], [s_start.timestamp() * 1000, s_end.timestamp() * 1000]) if len(k) else (0, 0)
        cover[sym] = (b - a) / exp_min
        if cover[sym] >= 0.95:
            universe.append(sym); KL[sym + "#full"] = k
        if len(universe) >= 10:
            break
    for sym in big3:
        k = load_1m(sym, scalp_days)
        a, b = np.searchsorted(k[:, 0], [s_start.timestamp() * 1000, s_end.timestamp() * 1000])
        cover[sym] = (b - a) / exp_min
        KL[sym + "#full"] = k
        if sym in need:
            KL[sym] = np.unique(np.concatenate([KL[sym], k]), axis=0)
    for sym in universe:
        KL[sym] = np.unique(np.concatenate([KL[sym], KL[sym + "#full"]]), axis=0)
    enrich_with_candles(trades, KL)
    n_c = sum(t["has_candles"] for t in trades)
    print(f"   trades with full 1m coverage: {n_c}/{len(trades)}  (archive ends {utc(last_bar).strftime('%Y-%m-%d %H:%M')} UTC)")

    # ── (A) per-source stats ──
    by_src = defaultdict(list)
    for t in trades:
        by_src[t["source"]].append(t)
    src_rows = {}
    for s, ts in sorted(by_src.items(), key=lambda x: -len(x[1])):
        src_rows[s] = stats([t["net"] for t in ts])
        src_rows[s]["gross"] = r2(sum(t["gross"] for t in ts))
        src_rows[s]["fees"] = r2(-sum(t["fees"] for t in ts))
        src_rows[s]["funding"] = r2(sum(t["funding"] for t in ts))
        src_rows[s]["liq_fee"] = r2(sum(t["insurance"] for t in ts))
    src_rows["ALL"] = stats([t["net"] for t in trades])
    src_rows["ALL"]["gross"] = r2(tot_gross)
    src_rows["ALL"]["fees"] = r2(-sum(t["fees"] for t in trades))
    src_rows["ALL"]["funding"] = r2(sum(t["funding"] for t in trades))
    src_rows["ALL"]["liq_fee"] = r2(sum(t["insurance"] for t in trades))
    side_rows = {}
    for s in ("quick_trade", "unlabeled_log", "manual/other"):
        for sd in ("LONG", "SHORT"):
            side_rows[f"{s} {sd}"] = stats([t["net"] for t in trades if t["source"] == s and t["side"] == sd])
    qbroad = [t for t in trades if t["source"] in ("quick_trade", "unlabeled_log")]
    for sd in ("LONG", "SHORT"):
        side_rows[f"quick+unlabeled {sd}"] = stats([t["net"] for t in qbroad if t["side"] == sd])
    # how much of the result is the worst few trades
    nets = np.array(sorted([t["net"] for t in trades]))
    worst_share = {str(k): r2(nets[:k].sum()) for k in (1, 3, 5, 10)}

    print("\n== (A) Per source (net $ after fees+funding+liq fee) ==")
    hdr = f"  {'source':22s} {'n':>4s} {'win%':>6s} {'avgW':>7s} {'avgL':>8s} {'PF':>5s} {'total':>9s} {'exp':>7s} {'maxL':>8s} {'maxL/avgW':>9s}"
    print(hdr)
    for s, st in src_rows.items():
        print(f"  {s:22s} {st['n']:4d} {st['win_rate']:6.1f} {st['avg_win']:7.2f} {st['avg_loss']:8.2f} "
              f"{(st['profit_factor'] or 0):5.2f} {st['total']:9.2f} {st['expectancy']:7.2f} {st['largest_loss']:8.2f} "
              f"{(st['largest_loss_in_avg_wins'] or 0):9.1f}")
    print("  by side:")
    for s, st in side_rows.items():
        if st["n"]:
            print(f"  {s:22s} {st['n']:4d} {st['win_rate']:6.1f} {st['avg_win']:7.2f} {st['avg_loss']:8.2f} "
                  f"{(st['profit_factor'] or 0):5.2f} {st['total']:9.2f} {st['expectancy']:7.2f} {st['largest_loss']:8.2f} "
                  f"{(st['largest_loss_in_avg_wins'] or 0):9.1f}")
    print(f"  sum of worst 1/3/5/10 trades: {worst_share}")

    # ── top losers ──
    med_notional = float(np.median([t["notional"] for t in trades]))
    losers = sorted(trades, key=lambda t: t["net"])[:10]
    avg_win_all = src_rows["ALL"]["avg_win"]

    def mech_k(t):
        m = []
        if t["liquidated"]: m.append(("liquidated", "bị thanh lý (liquidation)"))
        if t["adds_worse"]: m.append(("averaged_down", f"nhồi lệnh ngược {t['adds_worse']} lần"))
        if t.get("stop_status", "").startswith("SL bị xuyên"): m.append(("sl_breached_not_filled", "SL không khớp dù giá xuyên qua"))
        if not t["note_sl"]: m.append(("no_sl_logged", "không có SL ghi nhận"))
        if t["note_sl"] and (t.get("exit_beyond_sl_pct") or 0) > 0.5:
            m.append(("exit_beyond_sl", f"thoát xa hơn SL {t['exit_beyond_sl_pct']:.1f}%"))
        if t["side"] == "SHORT" and (t.get("pre24_pct") or 0) >= 20:
            m.append(("short_after_pump20", f"short sau pump 24h +{t['pre24_pct']:.0f}%"))
        if t["hold_min"] > 240: m.append(("held_over_4h", f"giữ lâu {t['hold_min']/60:.1f}h"))
        if (t.get("mae_pct") or 0) >= 10: m.append(("mae_over_10pct", f"giá chạy ngược tối đa {t['mae_pct']:.1f}%"))
        if t["max_notional"] > 3 * med_notional:
            m.append(("oversized_3x_median", f"size lớn {t['max_notional']/med_notional:.1f}x trung vị"))
        return m

    def mech(t):
        return [x[1] for x in mech_k(t)]

    def trow(t):
        sl = t["note_sl"] or 0
        return {
            "symbol": t["symbol"], "side": t["side"], "source": t["source"], "note": t["source_note"],
            "open_vn": vn_str(t["open_ms"]), "close_vn": vn_str(t["close_ms"]),
            "hold_min": r2(t["hold_min"], 1), "avg_entry": t["avg_entry"], "avg_exit": t["avg_exit"],
            "entries": t["n_entries"], "adds_worse": t["adds_worse"], "exits": t["n_exits"],
            "notional": r2(t["notional"]), "max_notional": r2(t["max_notional"]),
            "move_pct": r2((t["avg_exit"] / t["avg_entry"] - 1) * 100 * (1 if t["side"] == "LONG" else -1)),
            "gross": r2(t["gross"]), "fees": r2(-t["fees"]), "funding": r2(t["funding"]),
            "liq_fee": r2(t["insurance"]), "net": r2(t["net"]), "liquidated": t["liquidated"],
            "note_sl": sl, "sl_dist_pct": r2(abs(sl / t["avg_entry"] - 1) * 100) if sl else None,
            "exit_beyond_sl_pct": r2(t.get("exit_beyond_sl_pct")), "stop_status": t.get("stop_status"),
            "sl_breach_to_close_min": r2(t.get("sl_breach_to_close_min"), 1),
            "mae_pct": r2(t.get("mae_pct")), "mfe_pct": r2(t.get("mfe_pct")),
            "pre24_pct": r2(t.get("pre24_pct")), "post24_adverse_pct": r2(t.get("post24_adverse_pct")),
            "post24_close_pct": r2(t.get("post24_close_pct")),
            "loss_in_avg_wins": r2(-t["net"] / avg_win_all, 1) if t["net"] < 0 else None,
            "implied_margin_at_15x": r2(t["max_notional"] / 15),
            "mechanisms": mech(t),
        }

    top_losers = [trow(t) for t in losers]
    print("\n== Top 10 losers ==")
    for x in top_losers:
        print(f"  {x['open_vn']} {x['symbol']:13s} {x['side']:5s} {x['source']:14s} net {x['net']:+8.2f} "
              f"in {x['avg_entry']:.6g} out {x['avg_exit']:.6g} ({x['move_pct']:+.2f}%) hold {x['hold_min']:.0f}m "
              f"entries {x['entries']} SL {x['note_sl'] or '-'} | {x['stop_status']} | {'; '.join(x['mechanisms'])}")
    mech_count = Counter()
    big = [t for t in trades if t["net"] < -3 * avg_win_all]
    for t in big:
        for key, _ in mech_k(t):
            mech_count[key] += 1
    big_loss_sum = sum(t["net"] for t in big)

    # stop behaviour across all trades with a logged SL
    stop_tab = Counter(t.get("stop_status", "no candles") for t in trades if t["has_candles"])
    liq = [trow(t) for t in trades if t["liquidated"]]

    # averaging: results by number of entry orders (quick confirmed + unlabeled)
    by_entries = {}
    for nm, lo, hi in (("1 lệnh vào", 1, 1), ("2-3 lệnh vào", 2, 3), ("4+ lệnh vào", 4, 10**6)):
        for sd in ("SHORT", "LONG"):
            by_entries[f"quick+unlabeled {sd} {nm}"] = stats(
                [t["net"] for t in qbroad if t["side"] == sd and lo <= t["n_entries"] <= hi])
    label_bias = {s: r2(np.mean([t["n_entries"] for t in by_src[s]]), 2) for s in by_src}

    # short-hold scalps the user already did
    scalp_actual = {}
    for lim in (15, 60, 240):
        ss = [t["net"] for t in trades if t["hold_min"] <= lim]
        scalp_actual[f"hold<={lim}m"] = stats(ss)
    scalp_actual["hold>240m"] = stats([t["net"] for t in trades if t["hold_min"] > 240])

    # ── rule backtests on Quick Short ──
    qs_conf = [t for t in trades if t["source"] == "quick_trade" and t["side"] == "SHORT" and t["has_candles"]]
    qs_broad = [t for t in trades if t["source"] in ("quick_trade", "unlabeled_log") and t["side"] == "SHORT"
                and t["has_candles"]]
    excluded_conf = sum(1 for t in trades if t["source"] == "quick_trade" and t["side"] == "SHORT" and not t["has_candles"])
    excluded_broad = sum(1 for t in trades if t["source"] in ("quick_trade", "unlabeled_log") and t["side"] == "SHORT"
                         and not t["has_candles"])
    print(f"\n== Quick Short rule research: confirmed {len(qs_conf)} (+{excluded_conf} w/o candles), "
          f"broad {len(qs_broad)} (+{excluded_broad} w/o candles) ==", flush=True)
    research = {}
    for label, ts in (("quick_short_confirmed", qs_conf), ("quick_short_broad", qs_broad)):
        if len(ts) < 5:
            research[label] = {"n_total": len(ts), "note": "too few trades"}
            continue
        R = quick_short_research(ts, KL, label)
        research[label] = R
        print(f"  [{label}] n={R['n_total']} IS={R['n_in_sample']} OOS={R['n_out_of_sample']} split at {R['split_time_vn']} VN; "
              f"replay check max |diff| ${R['replay_check_max_abs_diff']}")
        print(f"    actual IS total {R['actual_in_sample']['total']:+.2f} (win {R['actual_in_sample']['win_rate']}%, "
              f"maxL {R['actual_in_sample']['largest_loss']}) | OOS total {R['actual_out_of_sample']['total']:+.2f} "
              f"(win {R['actual_out_of_sample']['win_rate']}%, maxL {R['actual_out_of_sample']['largest_loss']})")
        for fam, F in R["families"].items():
            if fam == "baseline":
                continue
            b = [r for r in F["rows"] if r["rule"] == F["best_in_sample"]][0]
            print(f"    {fam:16s} best IS: {b['rule']:55s} IS {b['is_total']:+8.2f} (Δ{b['is_delta']:+7.2f}, win {b['in_sample'].get('win_rate')}%, "
                  f"maxL {b['in_sample'].get('largest_loss')})  OOS {b['oos_total']:+8.2f} (Δ{b['oos_delta']:+7.2f}, "
                  f"win {b['out_of_sample'].get('win_rate')}%, maxL {b['out_of_sample'].get('largest_loss')})")

    print("\n== Averaging: quick+unlabeled by number of entry ORDERS ==")
    for k, st in by_entries.items():
        if st.get("n"):
            print(f"  {k:40s} n={st['n']:3d} win {st['win_rate']:5.1f}% total {st['total']:+8.2f} maxL {st['largest_loss']:+8.2f}")
    print(f"  avg entry orders per source: {label_bias}")
    print("\n== Shortlist of Quick Short rules (same list on both sets; Δ vs actual $) ==")
    for x in recommend(research):
        c, b = x.get("quick_short_confirmed", {}), x.get("quick_short_broad", {})
        if c and b:
            print(f"  {x['rule']:40s} confirmed IS Δ{c['is_delta']:+8.2f} OOS Δ{c['oos_delta']:+7.2f} | "
                  f"broad IS Δ{b['is_delta']:+8.2f} OOS Δ{b['oos_delta']:+8.2f} all Δ{b['all_delta']:+8.2f} "
                  f"(all win {b['all_win_rate']}%, PF {b['all_pf']}, maxL {b['all_largest_loss']})")

    # ── (B) scalping ──
    print(f"\n== (B) Scalping backtest {s_start.date()} -> {s_end.date()} (train < {s_split.date()} <= test) ==", flush=True)
    print(f"   universe: {universe} + {big3}; coverage: { {k: r2(v, 3) for k, v in cover.items() if k in universe + big3} }")
    uni_all = universe + [s for s in big3 if cover.get(s, 0) >= 0.95]
    P = {s: scalp_prepare(KL[s + "#full"]) for s in uni_all}
    t0, t1, t2 = (int(x.timestamp() * 1000) for x in (s_start, s_split, s_end))
    grid = []
    sig_cache = {}
    for bbk in (2.0, 2.5, 3.0):
        for lo, hi in ((30, 70), (20, 80), (10, 90)):
            for tp in (0.5, 0.8, 1.0, 1.5):
                for sl in (0.5, 1.0, 1.5):
                    for T in (30, 120):
                        tr_is = []
                        for s in uni_all:
                            tr_is += scalp_trades(P[s], bbk, lo, hi, tp, sl, T, t0, t1)
                        st = scalp_stats(tr_is, TAKER * 100 + 0.02, len(uni_all))
                        grid.append({"bbk": bbk, "rsi": [lo, hi], "tp": tp, "sl": sl, "T": T, "is": st})
    grid_ok = [g for g in grid if g["is"].get("n", 0) >= 50]
    grid_ok.sort(key=lambda g: g["is"]["total"], reverse=True)
    best = grid_ok[0]
    n_pos_is = sum(1 for g in grid_ok if g["is"]["total"] > 0)
    gross_pos_is = sum(1 for g in grid_ok if g["is"]["gross_mean_pct"] > 0)

    def run_scalp(g, a, b, coins, sides="LS"):
        out = []
        per = {}
        for s in coins:
            tt = scalp_trades(P[s], g["bbk"], g["rsi"][0], g["rsi"][1], g["tp"], g["sl"], g["T"], a, b, sides=sides)
            per[s] = tt
            out += tt
        return out, per

    costs = {"gross (0 cost)": 0.0, "fee 0.05%/side only": 0.05, "fee+slip 0.02% (base)": 0.07,
             "fee+slip 0.05%": 0.10}
    scalp = {"window": [str(s_start.date()), str(s_end.date())], "split": str(s_split.date()),
             "universe": uni_all, "coverage": {k: r2(v, 3) for k, v in cover.items()},
             "grid_size": len(grid), "grid_with_50+_trades": len(grid_ok),
             "grid_positive_net_in_sample": n_pos_is, "grid_positive_gross_in_sample": gross_pos_is,
             "chosen": {k: best[k] for k in ("bbk", "rsi", "tp", "sl", "T")}, "results": {}}
    for name, (a, b) in (("in_sample", (t0, t1)), ("out_of_sample", (t1, t2))):
        tr_all, per = run_scalp(best, a, b, uni_all)
        scalp["results"][name] = {c: scalp_stats(tr_all, v, len(uni_all)) for c, v in costs.items()}
        alts = [x for s in universe for x in per[s]]
        bigs = [x for s in uni_all if s in big3 for x in per[s]]
        scalp["results"][name]["user_alts (base cost)"] = scalp_stats(alts, 0.07, max(1, len(universe)))
        scalp["results"][name]["BTC/ETH/SOL (base cost)"] = scalp_stats(bigs, 0.07, 3)
        scalp["results"][name]["per_coin_net_mean_pct"] = {s: scalp_stats(per[s], 0.07, 1).get("net_mean_pct") for s in uni_all}
        for sd, lab_ in (("L", "long only (base cost)"), ("S", "short only (base cost)")):
            tt, _ = run_scalp(best, a, b, uni_all, sides=sd)
            scalp["results"][name][lab_] = scalp_stats(tt, 0.07, len(uni_all))
        g = scalp["results"][name]["gross (0 cost)"]
        scalp["results"][name]["breakeven_cost_per_side_pct"] = r2(g["net_mean_pct"] / 2, 4) if g.get("n") else None
    top5 = []
    for g in grid_ok[:5]:
        tt, _ = run_scalp(g, t1, t2, uni_all)
        top5.append({"params": {k: g[k] for k in ("bbk", "rsi", "tp", "sl", "T")},
                     "is_total_pct": g["is"]["total"], "is_pf": g["is"]["profit_factor"],
                     "oos": scalp_stats(tt, 0.07, len(uni_all))})
    scalp["top5_in_sample_then_oos"] = top5
    fam_best = {}
    for g in grid:
        key = f"bbk={g['bbk']} rsi={g['rsi'][0]}/{g['rsi'][1]}"
        if key not in fam_best or g["is"].get("total", -1e9) > fam_best[key]["is"].get("total", -1e9):
            fam_best[key] = g
    scalp["best_per_entry_threshold_in_sample"] = {
        k: {"tp": g["tp"], "sl": g["sl"], "T": g["T"], "n": g["is"].get("n"), "gross_mean_pct": g["is"].get("gross_mean_pct"),
            "net_mean_pct": g["is"].get("net_mean_pct"), "total_pct": g["is"].get("total"), "pf": g["is"].get("profit_factor")}
        for k, g in fam_best.items()}
    print(f"   grid {len(grid)} combos, {len(grid_ok)} with >=50 IS trades; positive net IS: {n_pos_is}; positive GROSS IS: {gross_pos_is}")
    print(f"   chosen (best IS net, base cost): {scalp['chosen']}")
    for name in ("in_sample", "out_of_sample"):
        print(f"   [{name}]")
        for c in list(costs) + ["user_alts (base cost)", "BTC/ETH/SOL (base cost)", "long only (base cost)", "short only (base cost)"]:
            st = scalp["results"][name][c]
            if st.get("n"):
                print(f"     {c:26s} n={st['n']:5d} win {st['win_rate']:5.1f}% avgW {st['avg_win']:+.3f}% avgL {st['avg_loss']:+.3f}% "
                      f"PF {(st['profit_factor'] or 0):.2f} mean {st['net_mean_pct']:+.4f}%/trade sum {st['total']:+8.2f}% "
                      f"portfolio {st['portfolio_return_pct']:+.2f}% maxDD {st['portfolio_max_dd_pct']:.2f}%")
        print(f"     break-even cost per side: {scalp['results'][name]['breakeven_cost_per_side_pct']}%")
    print("   top-5 IS combos -> OOS (base cost):")
    for x in top5:
        print(f"     {x['params']} IS sum {x['is_total_pct']:+.2f}% -> OOS n={x['oos'].get('n')} PF {x['oos'].get('profit_factor')} "
              f"sum {x['oos'].get('total')}%")

    # ── assemble ──
    qtags = Counter()
    for t in trades:
        if t["source"] == "unlabeled_log" and t["note_sl"] and t["note_tp"]:
            r = abs(t["note_tp"] - t["avg_entry"]) / abs(t["note_sl"] - t["avg_entry"]) if t["note_sl"] != t["avg_entry"] else 0
            qtags["quick-like tp/sl 2.5 or 4"] += int(abs(r - 2.5) < 0.15 or abs(r - 4) < 0.15)
            qtags["total with sl/tp"] += 1
    worst_q = min(qs_broad, key=lambda t: t["net"]) if qs_broad else None
    wq = None
    if worst_q is not None:
        def where(ts):
            ts = sorted(ts, key=lambda t: t["open_ms"])
            if worst_q not in ts:
                return "không có"
            return "in-sample" if ts.index(worst_q) < int(round(len(ts) * 0.6)) else "out-of-sample"
        wq = {"symbol": worst_q["symbol"], "open_vn": vn_str(worst_q["open_ms"]), "net": r2(worst_q["net"]),
              "source": worst_q["source"], "in_confirmed": where(qs_conf), "in_broad": where(qs_broad)}
    sup = Counter(n["note"] for n in notes if n.get("status") == "SUPERSEDED")
    equity_floor = None
    cum, mn = 0.0, 0.0
    for r in sorted(income, key=lambda x: x["time"]):
        cum += float(r["income"]); mn = min(mn, cum)
    equity_floor = r2(-mn)
    report = {
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data": {"income_rows": len(income), "fill_rows": sum(len(v) for v in fills.values()), "notes": len(notes),
                 "income_totals": {k: r2(v) for k, v in inc_tot.items()}, "trading_net_excl_transfers": r2(trading_net),
                 "income_range_utc": [utc(min(r["time"] for r in income)).isoformat(), utc(max(r["time"] for r in income)).isoformat()],
                 "closed_trades": len(trades), "open_positions_at_end": [
                     {"symbol": t["symbol"], "side": t["side"], "qty": t["open_qty"], "open_vn": vn_str(t["open_ms"])} for t in open_left],
                 "carried_in_trades": sum(t["carried_in"] for t in trades),
                 "rebuilt_gross_vs_income": [r2(tot_gross), r2(inc_tot["REALIZED_PNL"])],
                 "unassigned_funding": r2(unf), "unassigned_liq_fee": r2(uni),
                 "note_time_offset_h": off, "notes_unmatched": unmatched_notes,
                 "source_counts": dict(Counter(t["source"] for t in trades)),
                 "trades_with_candles": n_c, "kline_archive_last_bar_utc": utc(last_bar).isoformat(),
                 "unlabeled_quick_geometry": dict(qtags), "superseded_note_counts": dict(sup),
                 "min_starting_equity_implied": equity_floor},
        "A": {"per_source": src_rows, "per_source_side": side_rows, "worst_k_sum": worst_share,
              "by_entry_orders": by_entries, "avg_entry_orders_per_source": label_bias,
              "recommended_rules": recommend(research), "worst_quick_short": wq,
              "top10_losers": top_losers, "liquidations": liq,
              "big_losses_rule": "net < -3 x overall avg win", "big_losses_n": len(big), "big_losses_sum": r2(big_loss_sum),
              "big_loss_mechanisms": dict(mech_count), "stop_status_counts": dict(stop_tab),
              "short_hold_actual": scalp_actual, "rule_research": research},
        "B": scalp,
        "trades": [trow(t) for t in trades],
    }
    OUT_JSON.parent.mkdir(exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, indent=1, ensure_ascii=False, default=str))
    OUT_MD.write_text(render_md(report))
    print(f"\nWrote {OUT_JSON.relative_to(ROOT)} and {OUT_MD.relative_to(ROOT)} in {time.time() - t_start:.0f}s")


SHORTLIST = ["sl_pct=3", "sl_pct=5", "max_loss=5", "pump_skip=30", "no_avg_down", "max_adds=2",
             "sl_pct=3, pump_skip=30", "sl_pct=3, pump_skip=30, no_avg_down", "tp_pct=0.5", "time_stop=60"]


def recommend(research):
    """Same fixed shortlist evaluated on both trade sets (no cherry-picking per set)."""
    out = []
    for name in SHORTLIST:
        row = {"rule": name}
        for label, Rr in research.items():
            if "families" not in Rr:
                continue
            for F in Rr["families"].values():
                for r in F["rows"]:
                    if r["rule"] == name:
                        row[label] = {"is_total": r["is_total"], "is_delta": r["is_delta"],
                                      "oos_total": r["oos_total"], "oos_delta": r["oos_delta"],
                                      "all_total": r["all_total"], "all_delta": r["all_delta"],
                                      "all_win_rate": r["all"].get("win_rate"), "all_pf": r["all"].get("profit_factor"),
                                      "all_largest_loss": r["all"].get("largest_loss"),
                                      "is_largest_loss": r["in_sample"].get("largest_loss"),
                                      "oos_largest_loss": r["out_of_sample"].get("largest_loss")}
                        break
        out.append(row)
    return out


def summary_vi(R):
    d, A, B = R["data"], R["A"], R["B"]
    ps, sd = A["per_source"], A["per_source_side"]
    q, qs, ql = ps.get("quick_trade", {}), sd.get("quick_trade SHORT", {}), sd.get("quick_trade LONG", {})
    bs = sd.get("quick+unlabeled SHORT", {})
    be = A["by_entry_orders"]
    rr = A["rule_research"]
    rec = {x["rule"]: x for x in A["recommended_rules"]}
    oos = B["results"]["out_of_sample"]
    ins = B["results"]["in_sample"]
    L = []
    L.append(f"- **Kết quả 90 ngày:** giao dịch lỗ ròng **{d['trading_net_excl_transfers']} $** (realized {d['income_totals'].get('REALIZED_PNL')} $, phí {d['income_totals'].get('COMMISSION')} $, funding {d['income_totals'].get('FUNDING_FEE')} $, phí thanh lý {d['income_totals'].get('INSURANCE_CLEAR')} $). {d['closed_trades']} lệnh, thắng {ps['ALL']['win_rate']}%, TB thắng {ps['ALL']['avg_win']} $, TB thua {ps['ALL']['avg_loss']} $, PF {ps['ALL']['profit_factor']}.")
    L.append(f"- **Vì sao thắng nhiều mà vẫn lỗ:** 1 lệnh tệ nhất = {A['worst_k_sum']['1']} $, 5 lệnh tệ nhất = {A['worst_k_sum']['5']} $, 10 lệnh tệ nhất = {A['worst_k_sum']['10']} $ (lỗ ròng cả kỳ {ps['ALL']['total']} $; {ps['ALL']['n'] - 10} lệnh còn lại cộng lại {r2(ps['ALL']['total'] - A['worst_k_sum']['10'])} $). Lệnh lỗ lớn nhất bằng {ps['ALL']['largest_loss_in_avg_wins']} lệnh thắng trung bình.")
    L.append(f"- **Quick Trade (nhãn chắc chắn):** {q.get('n')} lệnh, tổng {q.get('total')} $. Quick Short {qs.get('n')} lệnh: thắng {qs.get('win_rate')}%, TB thắng {qs.get('avg_win')} $, TB thua {qs.get('avg_loss')} $, lỗ lớn nhất {qs.get('largest_loss')} $ (= {qs.get('largest_loss_in_avg_wins')} lệnh thắng TB), tổng {qs.get('total')} $. Quick Long còn tệ hơn: tổng {ql.get('total')} $, lỗ lớn nhất {ql.get('largest_loss')} $. Tập rộng (Quick + lệnh mất nhãn) SHORT: {bs.get('n')} lệnh, thắng {bs.get('win_rate')}%, tổng {bs.get('total')} $.")
    k1 = be.get("quick+unlabeled SHORT 1 lệnh vào", {}); k4 = be.get("quick+unlabeled SHORT 4+ lệnh vào", {})
    l4 = be.get("quick+unlabeled LONG 4+ lệnh vào", {})
    L.append(f"- **Cơ chế chính = nhồi lệnh ngược + SL không hoạt động:** SHORT vào 1 lệnh: {k1.get('n')} lệnh, tổng {k1.get('total')} $; SHORT vào ≥4 lệnh: {k4.get('n')} lệnh, tổng {k4.get('total')} $; LONG vào ≥4 lệnh: {l4.get('n')} lệnh, tổng {l4.get('total')} $. Trong top 10 lệnh lỗ, SL ghi trong nhật ký bị giá xuyên qua nhưng vị thế vẫn mở (SL không có/đã huỷ/không đủ qty trên sàn) ở {sum(1 for x in A['top10_losers'] if (x['stop_status'] or '').startswith('SL bị xuyên'))}/10 lệnh; {sum(1 for x in A['top10_losers'] if x['liquidated'])}/10 bị thanh lý.")
    wq0 = A.get("worst_quick_short") or {}
    wrow = next((x for x in R["trades"] if x["symbol"] == wq0.get("symbol") and x["open_vn"] == wq0.get("open_vn")), None) if wq0 else None
    if wrow:
        L.append(f"- Lệnh Quick Short lỗ nặng nhất: {wrow['symbol']} {wrow['open_vn']} VN, coin đã tăng {wrow['pre24_pct']}% trong 24h trước khi short, {wrow['entries']} lệnh vào ({wrow['adds_worse']} lần nhồi ở giá tệ hơn), SL nhật ký {wrow['note_sl']} (cách {wrow['sl_dist_pct']}%) nhưng thoát ở {wrow['avg_exit']:.6g} (vượt SL {wrow['exit_beyond_sl_pct']}%), giá chạy ngược tối đa {wrow['mae_pct']}%, thanh lý = {wrow['liquidated']}, net {wrow['net']} $.")
    L.append(f"- **Đã đếm:** {A['big_losses_n']} lệnh lỗ lớn (< −3× lệnh thắng TB) tổng {A['big_losses_sum']} $; cơ chế: {A['big_loss_mechanisms']}.")
    for nm in ("sl_pct=3", "sl_pct=3, pump_skip=30", "no_avg_down", "pump_skip=30"):
        x = rec.get(nm, {})
        c, b = x.get("quick_short_confirmed", {}), x.get("quick_short_broad", {})
        if c and b:
            L.append(f"- Quy tắc `{nm}`: tập confirmed IS Δ {c['is_delta']:+} $ / OOS Δ {c['oos_delta']:+} $ (lỗ max IS {c['is_largest_loss']}, OOS {c['oos_largest_loss']}); tập broad IS Δ {b['is_delta']:+} $ / OOS Δ {b['oos_delta']:+} $ (lỗ max OOS {b['oos_largest_loss']}); cả kỳ broad Δ {b['all_delta']:+} $.")
    wq = A.get("worst_quick_short") or {}
    if wq:
        L.append(f"- **Lưu ý trung thực về in/out-of-sample:** lệnh Quick Short tệ nhất ({wq['symbol']} {wq['open_vn']} VN, {wq['net']} $) nằm trong **{wq['in_confirmed']}** của tập confirmed và **{wq['in_broad']}** của tập broad. Vì vậy mỗi quy tắc cho thấy hai mặt: cứu được bao nhiêu khi có biến và tốn bao nhiêu trong giai đoạn êm. Số lệnh nhỏ nên không khẳng định được tham số tối ưu; chỉ khẳng định được hướng đi.")
    base = oos["fee+slip 0.02% (base)"]
    L.append(f"- **Scalping (B):** trong 60 ngày train, **{B['grid_positive_net_in_sample']}/{B['grid_with_50+_trades']} tổ hợp có lãi sau phí** ({B['grid_positive_gross_in_sample']} tổ hợp có lãi trước phí). Tổ hợp tốt nhất train {B['chosen']}: train {ins['fee+slip 0.02% (base)']['net_mean_pct']}%/lệnh; 30 ngày test: {base['n']} lệnh, thắng {base['win_rate']}%, PF {base['profit_factor']}, TB {base['net_mean_pct']}%/lệnh (KTC95% {base['net_mean_ci95_pct']}), danh mục {base['portfolio_return_pct']}%, maxDD {base['portfolio_max_dd_pct']}%; nếu trượt 0.05%/chiều: {oos['fee+slip 0.05%']['net_mean_pct']}%/lệnh. Chi phí hoà vốn/chiều: train {ins['breakeven_cost_per_side_pct']}%, test {oos['breakeven_cost_per_side_pct']}%, chi phí giả định 0.07%/chiều.")
    ci = base.get("net_mean_ci95_pct") or [None, None]
    no_edge = B["grid_positive_net_in_sample"] == 0 or (ci[0] is not None and ci[0] <= 0)
    if no_edge:
        L.append("- **Kết luận scalping:** không có lợi thế đáng tin cậy sau phí. Bot làm được về kỹ thuật (luật rõ ràng), nhưng với phí taker 0.05% + trượt giá, kiểu \"bắt đáy/short đỉnh 1m/15m, chốt lời nhỏ, lặp lại\" trong dữ liệu này lỗ ở train và chỉ quanh hoà vốn ở test (khoảng tin cậy chứa 0).")
    else:
        L.append("- **Kết luận scalping:** test dương và khoảng tin cậy không chứa 0, nhưng cần xác nhận thêm trước khi chạy thật.")
    return "\n".join(L)


# ───────────────────────────── markdown ─────────────────────────────

def _st_row(name, st):
    if not st.get("n"):
        return f"| {name} | 0 | | | | | | | | |"
    return (f"| {name} | {st['n']} | {st['win_rate']} | {st['avg_win']} | {st['avg_loss']} | {st['profit_factor']} | "
            f"{st['total']} | {st['expectancy']} | {st['largest_loss']} | {st['largest_loss_in_avg_wins']} |")


ST_HDR = ("| nhóm | n | win % | TB thắng $ | TB thua $ | PF | tổng $ | kỳ vọng $/lệnh | lỗ lớn nhất $ | lỗ lớn nhất = x lệnh thắng TB |\n"
          "|---|---|---|---|---|---|---|---|---|---|")


def render_md(R):
    d, A, B = R["data"], R["A"], R["B"]
    L = []
    L.append("# Review lịch sử giao dịch thật Binance USD-M (90 ngày)\n")
    L.append(f"_Sinh lúc {R['generated_utc']} bởi `trade_review_research.py` (chỉ đọc dữ liệu, không đặt lệnh)._\n")
    L.append("## Tóm tắt (tiếng Việt)\n")
    L.append(summary_vi(R))
    L.append("\n### Đề xuất quy tắc cho Quick Short (cùng danh sách cố định áp lên cả hai tập)\n")
    L.append("| quy tắc | confirmed IS Δ $ | confirmed OOS Δ $ | confirmed lỗ max IS / OOS | broad IS Δ $ | broad OOS Δ $ | broad lỗ max IS / OOS | broad cả kỳ Δ $ | broad cả kỳ win % / PF |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for x in A["recommended_rules"]:
        c, b = x.get("quick_short_confirmed", {}), x.get("quick_short_broad", {})
        L.append(f"| {x['rule']} | {c.get('is_delta')} | {c.get('oos_delta')} | {c.get('is_largest_loss')} / {c.get('oos_largest_loss')} | {b.get('is_delta')} | {b.get('oos_delta')} | {b.get('is_largest_loss')} / {b.get('oos_largest_loss')} | {b.get('all_delta')} | {b.get('all_win_rate')} / {b.get('all_pf')} |")
    L.append("\n## Dữ liệu\n")
    L.append(f"- Income {d['income_rows']} dòng, fills {d['fill_rows']}, nhật ký bot {d['notes']} dòng; khoảng {d['income_range_utc'][0]} → {d['income_range_utc'][1]} (UTC).")
    L.append(f"- Tổng income: {d['income_totals']}; **kết quả giao dịch (không tính chuyển tiền): {d['trading_net_excl_transfers']} $**.")
    L.append(f"- Dựng lại {d['closed_trades']} lệnh khứ hồi đã đóng; gross dựng lại {d['rebuilt_gross_vs_income'][0]} $ = REALIZED_PNL {d['rebuilt_gross_vs_income'][1]} $. Funding chưa gán {d['unassigned_funding']} $, phí thanh lý chưa gán {d['unassigned_liq_fee']} $. Vị thế còn mở cuối kỳ: {d['open_positions_at_end']}.")
    L.append(f"- Giờ nhật ký bot khớp tốt nhất với fills khi coi là UTC{d['note_time_offset_h']:+d}. Ghi chú không khớp fill nào: {d['notes_unmatched']}.")
    L.append(f"- Nguồn lệnh: {d['source_counts']}.")
    L.append(f"- **Hạn chế quan trọng:** khi vị thế bị đóng ngoài bot, `bot.py` ghi đè `note` của dòng OPEN cuối cùng thành `closed_external` (bot.py ~dòng 2915-2922), nên nguồn gốc gốc bị mất. Nhóm `unlabeled_log` = lệnh có trong nhật ký bot nhưng mất nhãn. Tỉ lệ TP/SL: {d['unlabeled_quick_geometry']} (2.5 hoặc 4 = công thức Quick/scan). Phân bố SL/TP của nhóm này giống nhóm quick_trade, và các dòng còn giữ nhãn gốc (SUPERSEDED) có phân bố {d['superseded_note_counts']}, nên nhiều khả năng đa số là Quick Trade, nhưng không chứng minh được. Vì vậy phân tích Quick Short chạy trên 2 tập: `confirmed` (chắc chắn) và `broad` (confirmed + unlabeled).")
    L.append(f"- Nến 1m futures từ data.binance.vision; archive kết thúc {d['kline_archive_last_bar_utc']}, nên lệnh sau thời điểm đó không có nến ({d['trades_with_candles']}/{d['closed_trades']} lệnh có đủ nến). fapi.binance.com bị proxy chặn.")
    L.append("- Đòn bẩy từng lệnh, lịch sử đặt/huỷ/dời SL không có trong dump → \"có SL không / có bị dời không\" chỉ suy ra gián tiếp: so giá SL trong nhật ký với nến 1m (giá xuyên SL > 3 phút mà vị thế vẫn mở = SL không hoạt động).")
    L.append(f"- Vốn ban đầu không có trong dữ liệu; để số dư không âm cần tối thiểu {d['min_starting_equity_implied']} $ → không thể tính quy tắc \"% vốn\" chính xác, dùng quy tắc theo $.\n")
    L.append("## A. Thống kê theo nguồn (net = gross − phí + funding + phí thanh lý)\n")
    L.append(ST_HDR)
    for k, v in A["per_source"].items():
        L.append(_st_row(k, v))
    L.append("\nTheo chiều:\n")
    L.append(ST_HDR)
    for k, v in A["per_source_side"].items():
        L.append(_st_row(k, v))
    L.append("\nTheo số LỆNH vào (order, không phải fill) — Quick + unlabeled:\n")
    L.append(ST_HDR)
    for k, v in A["by_entry_orders"].items():
        L.append(_st_row(k, v))
    L.append(f"\nSố lệnh vào trung bình mỗi nguồn: {A['avg_entry_orders_per_source']}. (Nhãn `quick_trade` chỉ còn sống trên các dòng SUPERSEDED, tức lệnh có ≥2 dòng nhật ký → tập confirmed thiên về lệnh nhồi nhiều lần.)")
    L.append(f"\nTổng của 1/3/5/10 lệnh tệ nhất: {A['worst_k_sum']} $. Lệnh lỗ lớn (net < −3× lệnh thắng TB): {A['big_losses_n']} lệnh, tổng {A['big_losses_sum']} $. Cơ chế: {A['big_loss_mechanisms']}.")
    L.append(f"\nTrạng thái SL (lệnh có nến): {A['stop_status_counts']}\n")
    L.append("### Top 10 lệnh lỗ\n")
    L.append("| mở (VN) | coin | chiều | nguồn | entry | exit | biến động % | giữ (phút) | số lần vào | nhồi ngược | SL nhật ký | SL cách % | thoát vượt SL % | SL | MAE % | pump 24h trước % | 24h sau: ngược thêm % | net $ | = x lệnh thắng TB | thanh lý | cơ chế |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for x in A["top10_losers"]:
        L.append(f"| {x['open_vn']} | {x['symbol']} | {x['side']} | {x['source']} | {x['avg_entry']:.6g} | {x['avg_exit']:.6g} | {x['move_pct']} | {x['hold_min']} | {x['entries']} | {x['adds_worse']} | {x['note_sl'] or '-'} | {x['sl_dist_pct']} | {x['exit_beyond_sl_pct']} | {x['stop_status']} | {x['mae_pct']} | {x['pre24_pct']} | {x['post24_adverse_pct']} | {x['net']} | {x['loss_in_avg_wins']} | {x['liquidated']} | {'; '.join(x['mechanisms'])} |")
    L.append("\n### Các lần bị thanh lý\n")
    L.append("| mở (VN) | coin | chiều | nguồn | net $ | phí thanh lý $ | notional max $ | giữ phút | MAE % |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for x in A["liquidations"]:
        L.append(f"| {x['open_vn']} | {x['symbol']} | {x['side']} | {x['source']} | {x['net']} | {x['liq_fee']} | {x['max_notional']} | {x['hold_min']} | {x['mae_pct']} |")
    L.append("\n### Lệnh giữ ngắn thực tế của bạn\n")
    L.append(ST_HDR)
    for k, v in A["short_hold_actual"].items():
        L.append(_st_row(k, v))
    for label, Rr in A["rule_research"].items():
        if "families" not in Rr:
            continue
        L.append(f"\n### Backtest quy tắc trên Quick Short – tập `{label}`\n")
        L.append(f"n={Rr['n_total']} (in-sample {Rr['n_in_sample']} lệnh đầu, out-of-sample {Rr['n_out_of_sample']} lệnh từ {Rr['split_time_vn']} VN). Kiểm tra replay không quy tắc: lệch tối đa {Rr['replay_check_max_abs_diff']} $.")
        L.append(f"\nThực tế: IS {Rr['actual_in_sample']}  \nOOS {Rr['actual_out_of_sample']}\n")
        L.append("| họ quy tắc | quy tắc | IS tổng $ | IS Δ $ | IS win % | IS PF | IS lỗ max | OOS tổng $ | OOS Δ $ | OOS win % | OOS PF | OOS lỗ max | bỏ lệnh IS/OOS |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for fam, F in Rr["families"].items():
            rows = F["rows"] if fam != "combo" else sorted(F["rows"], key=lambda r: -r["is_total"])[:8]
            for r in rows:
                mark = " **(best IS)**" if r["rule"] == F["best_in_sample"] else ""
                i, o = r["in_sample"], r["out_of_sample"]
                L.append(f"| {fam} | {r['rule']}{mark} | {r['is_total']} | {r['is_delta']} | {i.get('win_rate')} | {i.get('profit_factor')} | {i.get('largest_loss')} | {r['oos_total']} | {r['oos_delta']} | {o.get('win_rate')} | {o.get('profit_factor')} | {o.get('largest_loss')} | {r['is_skipped']}/{r['oos_skipped']} |")
    L.append("\n## B. Scalping 1m/15m\n")
    L.append(f"Cửa sổ {B['window'][0]} → {B['window'][1]} (train < {B['split']} ≤ test). Coin: {B['universe']}.")
    L.append("\nQuy tắc: LONG khi nến 1m trước có low < Bollinger dưới (15m, 20, k) và RSI(1m,14) < ngưỡng thấp, nến hiện tại xanh và đóng cao hơn nến trước; SHORT đối xứng (high > BB trên, RSI > ngưỡng cao, nến đỏ). Vào ở giá mở nến 1m kế tiếp; TP/SL cố định %, time stop T phút; 1 vị thế/coin, tối đa 5 lệnh/coin/ngày; SL và TP cùng nến → tính SL. Phí taker 0.05%/chiều + trượt giá.")
    L.append(f"\nGrid {B['grid_size']} tổ hợp ({B['grid_with_50+_trades']} có ≥50 lệnh IS); số tổ hợp có lãi ròng IS: **{B['grid_positive_net_in_sample']}**; có lãi GỘP (trước phí) IS: **{B['grid_positive_gross_in_sample']}**. Chọn: {B['chosen']}.\n")
    for name in ("in_sample", "out_of_sample"):
        L.append(f"\n**{name}**\n")
        L.append("| chi phí / nhóm | n | win % | TB thắng % | TB thua % | PF | TB/lệnh % | tổng % (notional/lệnh) | danh mục % | maxDD danh mục % |")
        L.append("|---|---|---|---|---|---|---|---|---|---|")
        for c, st in B["results"][name].items():
            if isinstance(st, dict) and "n" in st:
                if not st["n"]:
                    continue
                L.append(f"| {c} | {st['n']} | {st['win_rate']} | {st['avg_win']} | {st['avg_loss']} | {st['profit_factor']} | {st['net_mean_pct']} | {st['total']} | {st['portfolio_return_pct']} | {st['portfolio_max_dd_pct']} |")
        L.append(f"\nChi phí hoà vốn mỗi chiều: {B['results'][name]['breakeven_cost_per_side_pct']}%. TB ròng/lệnh theo coin: {B['results'][name]['per_coin_net_mean_pct']}")
    L.append("\nTổ hợp tốt nhất (train) cho từng ngưỡng vào lệnh — ngưỡng lỏng hơn = nhiều lệnh hơn:\n")
    L.append("| ngưỡng | tp/sl/T | n | TB gộp %/lệnh | TB ròng %/lệnh | tổng ròng % | PF |")
    L.append("|---|---|---|---|---|---|---|")
    for k, g in B["best_per_entry_threshold_in_sample"].items():
        L.append(f"| {k} | {g['tp']}/{g['sl']}/{g['T']} | {g['n']} | {g['gross_mean_pct']} | {g['net_mean_pct']} | {g['total_pct']} | {g['pf']} |")
    L.append("\nTop 5 tổ hợp IS → OOS (chi phí cơ bản 0.07%/chiều):\n")
    L.append("| tham số | IS tổng % | IS PF | OOS n | OOS PF | OOS tổng % |")
    L.append("|---|---|---|---|---|---|")
    for x in B["top5_in_sample_then_oos"]:
        L.append(f"| {x['params']} | {x['is_total_pct']} | {x['is_pf']} | {x['oos'].get('n')} | {x['oos'].get('profit_factor')} | {x['oos'].get('total')} |")
    L.append("\n_\"danh mục %\": mỗi coin 1 slot bằng nhau, tổng exposure 1x, không lãi kép. Funding bỏ qua (giữ lệnh ≤ 2h)._")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
