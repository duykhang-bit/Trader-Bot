#!/usr/bin/env python3
"""Why does deployed AutoPilot v2 (pyramid, 1% risk) draw down, and what reduces it?

Base = deployed v2: EMA50/200, ADX>20 to enter, hold until trend flips, BTC EMA200 regime,
initial stop 4xATR, chandelier trail 3xATR, 6-bar cooldown after a loss, 1 add at +1xATR
(max 2 units, whole-position stop tightened on add), 1% risk/unit, notional cap 50%/unit.

Diagnosis: for the 5 deepest drawdowns, how many positions/units were open, how one-sided
the book was, and how much "open risk" (loss if every stop hit now) the book carried.

Fixes (chosen on TRAIN by return/DD; TEST 07/2025-11/2026 printed once + calendar years):
  heat     : max total open risk (% equity). New entries/adds that would exceed it are skipped.
  dir_heat : same, but per direction (longs and shorts counted separately).
  dd_scale : while equity is >= dd_at below its peak, new units use dd_mult x risk.
  band     : BTC regime hysteresis. Bull starts when BTC > EMA200 x (1+band), bear when
             BTC < EMA200 x (1-band); in between the previous regime is kept (latched).
  trail2   : chandelier multiple once a position holds max_units (tighter = less give-back).
  er_min   : chop filter, enter only if Kaufman efficiency ratio over 30 bars >= er_min.
  streak   : after `streak` consecutive losing trades (whole book) new units use 0.5 x risk
             until the next winning trade.
Costs: fees+slippage per side, funding. Stops fill at trigger (no gap) -> live can be worse.
"""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab
from autopilot_v4_research import SYMS, build as _build_plain


def build(hours, band=0.0):
    """Same as autopilot_v4_research.build, with optional latched BTC regime band."""
    times, ind = _build_plain(hours)
    if not band:
        return times, ind
    btc = ind["BTCUSDT"]["b"][:, 4]
    e = lab.ema(btc, 200)
    reg = np.zeros(len(btc), int)
    for i in range(len(btc)):
        prev = reg[i - 1] if i else 0
        reg[i] = 1 if btc[i] > e[i] * (1 + band) else (-1 if btc[i] < e[i] * (1 - band) else prev)
    bull, bear = reg == 1, reg == -1
    for s, d in ind.items():
        c = d["b"][:, 4]
        f, sl = lab.ema(c, 50), lab.ema(c, 200)
        adx = lab.adx(d["b"][:, 2], d["b"][:, 3], c)
        d["kl"], d["ks"] = (f > sl) & bull, (f < sl) & bear
        d["el"], d["es"] = d["kl"] & (adx > 20), d["ks"] & (adx > 20)
        d["el"][:200] = d["es"][:200] = False
    return times, ind

INITIAL = 200.0
COST = lab.COST_PER_SIDE
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v5_dd_research.json"


def open_risk(p, c):
    """Loss as fraction of equity-at-entry weight if the stop is hit from price c (0 if stop is in profit)."""
    return p["w"] * max(0.0, p["side"] * (c - p["stop"]) / c)


def run(times, ind, *, risk=0.01, add_atr=1.0, max_units=2, cap=0.5, cool=6, trail=3.0, stop_atr=4.0,
        heat=99.0, dir_heat=99.0, dd_at=1.0, dd_mult=1.0, trail2=None, er_min=0.0, streak=0, trace=False):
    n = len(times)
    pos, blocked, wait = {}, {s: 0 for s in SYMS}, {s: -1 for s in SYMS}
    eq = peak = 1.0
    rets = np.zeros(n)
    log = [] if trace else None
    losses_in_row = 0
    if er_min:
        for s in SYMS:
            if "er" not in ind[s]:
                c = ind[s]["b"][:, 4]
                k = 30
                change = np.abs(c - np.roll(c, k))
                path = np.convolve(np.abs(np.diff(c, prepend=c[0])), np.ones(k), "full")[:len(c)]
                er = np.where(path > 0, change / np.maximum(path, 1e-12), 0.0)
                er[:k] = 0.0
                ind[s]["er"] = er

    def book_heat(i, side=None):
        return sum(open_risk(p, ind[s]["b"][i, 4]) for s, p in pos.items() if side is None or p["side"] == side)

    for i in range(1, n):
        r = 0.0
        for s in list(pos):
            d, p = ind[s], pos[s]
            b, side, w = d["b"], p["side"], p["w"]
            hi, lo, c, prev = b[i, 2], b[i, 3], b[i, 4], b[i - 1, 4]
            exit_px, stopped = None, False
            if (lo <= p["stop"]) if side > 0 else (hi >= p["stop"]):
                exit_px, stopped = p["stop"], True
                r += w * (side * (exit_px / prev - 1) - COST - side * b[i, 6])
            else:
                r += w * (side * (c / prev - 1) - side * b[i, 6])
                a = d["atr"][i]
                tm = trail2 if (trail2 and p["units"] >= max_units) else trail
                p["stop"] = max(p["stop"], hi - tm * a) if side > 0 else min(p["stop"], lo + tm * a)
                if not (d["kl"][i] if side > 0 else d["ks"][i]):
                    exit_px = c
                    r -= w * COST
            if exit_px is not None:
                if stopped:
                    blocked[s] = side
                if side * (exit_px / p["avg"] - 1) < 0:
                    wait[s] = i + cool
                    losses_in_row += 1
                else:
                    losses_in_row = 0
                del pos[s]
        eq *= 1 + r
        rets[i] = r
        if eq <= 0:
            rets[i] = -1.0
            return (rets, log) if trace else rets
        peak = max(peak, eq)
        rk = risk * (dd_mult if 1 - eq / peak >= dd_at else 1.0)
        if streak and losses_in_row >= streak:
            rk *= 0.5
        # adds (on positions still open, judged on this closed bar)
        for s, p in list(pos.items()):
            d = ind[s]
            c, a, side = d["b"][i, 4], d["atr"][i], p["side"]
            if not (add_atr and p["units"] < max_units and side * (c - p["last_add"]) >= add_atr * a):
                continue
            dist = min(stop_atr * a / c, 0.18)
            add_w = min(rk / dist, cap)
            new_stop = c * (1 - side * dist)
            new_stop = max(p["stop"], new_stop) if side > 0 else min(p["stop"], new_stop)
            trial = {**p, "w": p["w"] + add_w, "stop": new_stop}
            h_all = book_heat(i) - open_risk(p, c) + open_risk(trial, c)
            h_dir = book_heat(i, side) - open_risk(p, c) + open_risk(trial, c)
            if h_all > heat or h_dir > dir_heat:
                continue
            p.update(w=p["w"] + add_w, units=p["units"] + 1, last_add=c, stop=new_stop,
                     avg=(p["avg"] * p["w"] + c * add_w) / (p["w"] + add_w))
            rets[i] -= add_w * COST
            eq *= 1 - add_w * COST
        for s in SYMS:
            d = ind[s]
            if blocked[s] == 1 and not d["el"][i]:
                blocked[s] = 0
            if blocked[s] == -1 and not d["es"][i]:
                blocked[s] = 0
            if s in pos or i < wait[s]:
                continue
            want = 1 if d["el"][i] and blocked[s] != 1 else (-1 if d["es"][i] and blocked[s] != -1 else 0)
            if not want or (er_min and d["er"][i] < er_min):
                continue
            c = d["b"][i, 4]
            dist = min(stop_atr * d["atr"][i] / c, 0.18)
            w = min(rk / dist, cap)
            new = {"side": want, "w": w, "entry": c, "avg": c, "stop": c * (1 - want * dist), "units": 1, "last_add": c}
            if book_heat(i) + open_risk(new, c) > heat or book_heat(i, want) + open_risk(new, c) > dir_heat:
                continue
            pos[s] = new
            rets[i] -= w * COST
            eq *= 1 - w * COST
        if trace:
            c_now = {s: ind[s]["b"][i, 4] for s in pos}
            log.append({"i": i, "eq": eq, "n": len(pos), "units": sum(p["units"] for p in pos.values()),
                        "long": sum(1 for p in pos.values() if p["side"] > 0),
                        "short": sum(1 for p in pos.values() if p["side"] < 0),
                        "heat": sum(open_risk(p, c_now[s]) for s, p in pos.items()),
                        "gross": sum(p["w"] for p in pos.values())})
    return (rets, log) if trace else rets


def to_daily(times, rets):
    out = {}
    for t, r in zip(times, rets):
        k = int(t // 86_400_000)
        out[k] = (1 + out.get(k, 0.0)) * (1 + r) - 1
    return out


def stats(v):
    eq = np.cumprod(1 + np.asarray(v))
    if (eq <= 0).any():
        return {"ret": -100.0, "dd": 100.0, "calmar": -1.0}
    dd = float((1 - eq / np.maximum.accumulate(eq)).max() * 100)
    ret = float((eq[-1] - 1) * 100)
    return {"ret": round(ret, 1), "dd": round(dd, 1), "calmar": round(ret / dd, 2) if dd else 0.0}


def summarize(times, rets, split_day):
    d = to_daily(times, rets)
    days = sorted(d)
    tr = [d[k] for k in days if k < split_day]
    te = [d[k] for k in days if k >= split_day]
    years = {}
    for y in (2023, 2024, 2025, 2026):
        lo = int(datetime(y, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
        hi = int(datetime(y + 1, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
        seg = [d[k] for k in days if lo <= k < hi]
        if len(seg) > 30:
            s = stats(seg)
            years[y] = f"{s['ret']:+.0f}%/DD{s['dd']:.0f}"
    te_eq = INITIAL * np.cumprod(1 + np.asarray(te))
    return {"train": stats(tr), "test": stats(te), "years": years,
            "test_per_month_usd": round(float((te_eq[-1] - INITIAL) / (len(te) / 30.44)), 1)}


def episodes(times, log, k=5):
    eq = np.array([x["eq"] for x in log])
    pk = np.maximum.accumulate(eq)
    dd = 1 - eq / pk
    out, used = [], np.zeros(len(eq), bool)
    for _ in range(k):
        j = int(np.argmax(np.where(used, -1, dd)))
        if dd[j] <= 0.03:
            break
        i0 = int(np.argmax(eq[: j + 1] == pk[j]))
        seg = log[i0: j + 1]
        used[i0: j + 1] = True
        fmt = lambda t: datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d")
        at_peak = log[i0]
        out.append({"from": fmt(times[seg[0]["i"]]), "to": fmt(times[seg[-1]["i"]]), "dd_pct": round(float(dd[j] * 100), 1),
                    "at_peak": {"positions": at_peak["n"], "units": at_peak["units"], "long": at_peak["long"],
                                "short": at_peak["short"], "open_risk_pct": round(at_peak["heat"] * 100, 1),
                                "gross_x": round(at_peak["gross"], 2)},
                    "max_open_risk_pct": round(max(x["heat"] for x in seg) * 100, 1),
                    "max_one_side_positions": max(max(x["long"], x["short"]) for x in seg)})
    return out


def main():
    t4, i4 = build(4)
    split_day = int(lab.SPLIT.timestamp() * 1000 // 86_400_000)
    rets, log = run(t4, i4, trace=True)
    base = summarize(t4, rets, split_day)
    heat_all = np.array([x["heat"] for x in log]) * 100
    one_side = np.array([max(x["long"], x["short"]) for x in log])
    print("DEPLOYED (pyramid, 1%):", base)
    print(f"Open risk across all bars: median {np.median(heat_all):.1f}%, 90th pct {np.percentile(heat_all, 90):.1f}%, max {heat_all.max():.1f}%")
    print(f"Bars with >=7 positions all on the same side: {np.mean(one_side >= 7) * 100:.1f}%")
    print("Deepest drawdowns:")
    eps = episodes(t4, log)
    for e in eps:
        print("  ", json.dumps(e, ensure_ascii=False))
    grid = []
    for er_min, streak, (dd_at, dd_mult), rk in itertools.product(
            (0.0, 0.1, 0.15, 0.2, 0.3), (0, 3, 4, 6, 8), ((1.0, 1.0), (0.10, 0.5), (0.15, 0.5), (0.20, 0.5)),
            (0.01, 0.0125, 0.015)):
        s_ = summarize(t4, run(t4, i4, risk=rk, er_min=er_min, streak=streak, dd_at=dd_at, dd_mult=dd_mult, heat=0.12), split_day)
        grid.append({"er_min": er_min, "streak": streak, "dd_at": dd_at, "dd_mult": dd_mult, "risk": rk, **s_})
    grid.sort(key=lambda r: r["train"]["calmar"], reverse=True)
    lab_ = lambda r: (f"er{r['er_min']:.2f} streak{r['streak']} dd{r['dd_at']*100 if r['dd_at'] < 1 else 0:3.0f}%x{r['dd_mult']} "
                      f"risk{r['risk']*100:5.2f}%")
    print(f"\n{len(grid)} configs (all with 12% open-risk cap). Top 15 by TRAIN return/DD (TEST never used to rank):")
    for r in grid[:15]:
        print(f"  {lab_(r)} | TRAIN {r['train']['ret']:+6.1f}%/DD{r['train']['dd']:4.1f} | TEST {r['test']['ret']:+6.1f}%/DD{r['test']['dd']:4.1f} "
              f"${r['test_per_month_usd']}/tháng | {r['years']}")
    print("\nOne change at a time (risk 1%, cap 12%):")
    for er_min, streak, dd_at in ((0.0, 0, 1.0), (0.1, 0, 1.0), (0.15, 0, 1.0), (0.2, 0, 1.0), (0.3, 0, 1.0),
                                  (0.0, 3, 1.0), (0.0, 4, 1.0), (0.0, 6, 1.0), (0.0, 8, 1.0),
                                  (0.0, 0, 0.10), (0.0, 0, 0.15), (0.0, 0, 0.20)):
        r = next(x for x in grid if x["er_min"] == er_min and x["streak"] == streak and x["dd_at"] == dd_at and x["risk"] == 0.01)
        print(f"  {lab_(r)} | TRAIN {r['train']['ret']:+6.1f}%/DD{r['train']['dd']:4.1f} | TEST {r['test']['ret']:+6.1f}%/DD{r['test']['dd']:4.1f} "
              f"${r['test_per_month_usd']}/tháng | {r['years']}")
    OUTPUT.write_text(json.dumps({"deployed": base, "episodes": eps, "grid": grid}, indent=1, ensure_ascii=False), encoding="utf-8")
    print("Saved", OUTPUT)


if __name__ == "__main__":
    main()
