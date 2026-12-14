#!/usr/bin/env python3
"""Drawdown reducers for AutoPilot v2 (long+short EMA50/200 + ADX20, BTC EMA200
regime, 4h, initial stop 4xATR, chandelier trail 3xATR).

Portfolio-level simulation (all 10 coins share one equity curve):
  * sizing "fixed": each trade uses 10% margin x leverage (= v2 baseline).
  * sizing "risk": each trade risks `risk` of current equity at its stop,
    notional capped at `cap` x equity and at 0.10 x MAX_LEV.
  * max_dir: max simultaneous positions in the same direction.
  * breaker: equity drawdown from peak >= X -> flatten, pause `cool` bars.
  * be_atr: once price moved be_atr x ATR in favour, stop goes to entry.
Parameters chosen on TRAIN only (return/DD, >=30 trades); TEST printed once.
Stops fill at trigger (no gaps) -> live can be worse.
"""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab
from autopilot_v2_research import prepare

INITIAL = 200.0
MAX_LEV = 5
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v2_dd_research.json"


def simulate(n, prep, *, sizing="fixed", lev=2, risk=0.01, cap=0.3, max_dir=10,
             breaker=0.0, cool=0, be_atr=0.0, stop_atr=4.0, trail_atr=3.0):
    cost = lab.COST_PER_SIDE
    syms = list(prep)
    pos = {}  # sym -> dict(side, w, entry, stop)
    blocked = {s: 0 for s in syms}
    eq = peak = 1.0
    curve = np.ones(n)
    pause_until = -1
    trades = []
    for i in range(1, n):
        r = 0.0
        for s in list(pos):
            b, ls, ss, atr = prep[s]
            p = pos[s]
            side, w = p["side"], p["w"]
            hi, lo, c, prev = b[i, 2], b[i, 3], b[i, 4], b[i - 1, 4]
            hit = lo <= p["stop"] if side > 0 else hi >= p["stop"]
            if hit:
                r += w * (side * (p["stop"] / prev - 1) - cost - side * b[i, 6])
                trades.append(side * (p["stop"] / p["entry"] - 1))
                blocked[s] = side
                del pos[s]
                continue
            r += w * (side * (c / prev - 1) - side * b[i, 6])
            if be_atr and side * (c - p["entry"]) >= be_atr * p["atr0"]:
                p["stop"] = max(p["stop"], p["entry"]) if side > 0 else min(p["stop"], p["entry"])
            if trail_atr:
                p["stop"] = max(p["stop"], hi - trail_atr * atr[i]) if side > 0 else min(p["stop"], lo + trail_atr * atr[i])
            if not (ls[i] if side > 0 else ss[i]):
                r -= w * cost
                trades.append(side * (c / p["entry"] - 1))
                del pos[s]
        eq *= 1 + r
        if eq <= 0:
            curve[i:] = 0
            return curve, trades
        peak = max(peak, eq)
        if breaker and pos and 1 - eq / peak >= breaker:
            for s, p in pos.items():
                eq *= 1 - p["w"] * cost
                blocked[s] = p["side"]
            pos.clear()
            pause_until = i + cool
            peak = eq
        for s in syms:
            _, ls, ss, _ = prep[s]
            if blocked[s] == 1 and not ls[i]:
                blocked[s] = 0
            if blocked[s] == -1 and not ss[i]:
                blocked[s] = 0
        if i >= pause_until:
            for s in syms:
                if s in pos:
                    continue
                b, ls, ss, atr = prep[s]
                want = 1 if ls[i] and blocked[s] != 1 else (-1 if ss[i] and blocked[s] != -1 else 0)
                if not want or sum(1 for p in pos.values() if p["side"] == want) >= max_dir:
                    continue
                c = b[i, 4]
                dist = min(stop_atr * atr[i] / c, 0.9 / MAX_LEV)
                if sizing == "fixed":
                    w = 0.10 * lev
                else:
                    w = min(risk / dist, cap, 0.10 * MAX_LEV)
                pos[s] = {"side": want, "w": w, "entry": c, "stop": c * (1 - want * dist), "atr0": atr[i]}
                eq *= 1 - w * cost
        curve[i] = eq
    return curve, trades


def stats(curve):
    c = curve / curve[0]
    if (c <= 0).any():
        return {"ret": -100.0, "dd": 100.0, "calmar": -1.0}
    dd = float((1 - c / np.maximum.accumulate(c)).max() * 100)
    ret = float((c[-1] - 1) * 100)
    return {"ret": round(ret, 2), "dd": round(dd, 2), "calmar": round(ret / dd, 3) if dd else 0.0}


def months(times, curve):
    out, last_k, start = [], None, INITIAL
    eq = INITIAL * curve / curve[0]
    for t, e in zip(times, eq):
        k = datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%y-%m")
        if last_k and k != last_k:
            out.append((last_k, round(prev - start, 1)))
            start = prev
        last_k, prev = k, e
    out.append((last_k, round(prev - start, 1)))
    return out


GRID = {
    "baseline_fixed": [{"sizing": "fixed", "lev": l} for l in (1, 2, 3)],
    "risk_sizing": [{"sizing": "risk", "risk": r, "cap": c} for r, c in itertools.product((0.005, 0.01, 0.015, 0.02), (0.2, 0.3, 0.5))],
    "max_same_dir": [{"sizing": "fixed", "lev": 2, "max_dir": k} for k in (2, 3, 4, 5, 6)],
    "breaker": [{"sizing": "fixed", "lev": 2, "breaker": b, "cool": c} for b, c in itertools.product((0.10, 0.15, 0.20), (6, 18, 42))],
    "breakeven": [{"sizing": "fixed", "lev": 2, "be_atr": x} for x in (1.0, 2.0, 3.0)],
    "combo": [{"sizing": "risk", "risk": r, "cap": 0.5, "max_dir": k, "breaker": b, "cool": 18, "be_atr": be}
              for r, k, b, be in itertools.product((0.01, 0.015, 0.02), (3, 4, 6, 10), (0.0, 0.15), (0.0, 2.0))],
}


def main():
    data = {s: lab.attach_funding(lab.load_symbol(s, True), lab.load_funding(s, True)) for s in lab.SYMBOLS}
    frames = {s: lab.resample(b, 4) for s, b in data.items()}
    n, prep = prepare(frames, 50, 200, 20)
    times = next(iter(prep.values()))[0][:, 0]
    split = int(np.searchsorted(times, lab.SPLIT.timestamp() * 1000))
    report = []
    for fam, grid in GRID.items():
        scored = []
        for p in grid:
            curve, tr = simulate(n, prep, **p)
            if len(tr) < 30:
                continue
            scored.append((stats(curve[:split]), stats(curve[split:]), p, curve))
        pick = [max(scored, key=lambda x: x[0]["calmar"])] if fam != "baseline_fixed" else scored
        for train, test, p, curve in pick:
            eq = INITIAL * curve[split:] / curve[split]
            m = months(times[split:], curve[split:])
            row = {"family": fam, "params": p, "train": train, "test": test,
                   "test_min_usd": round(float(eq.min()), 1), "test_end_usd": round(float(eq[-1]), 1),
                   "months_up": f"{sum(x > 0 for _, x in m)}/{len(m)}", "worst_month": min(x for _, x in m), "months": m}
            report.append(row)
            print(f"{fam:15s} {json.dumps(p):110s} TRAIN {train['ret']:+7.1f}%/DD{train['dd']:5.1f} | "
                  f"TEST {test['ret']:+6.1f}%/DD{test['dd']:5.1f} calmar {test['calmar']:.2f} min ${row['test_min_usd']:.0f} "
                  f"end ${row['test_end_usd']:.0f} up {row['months_up']} worst {row['worst_month']:+.0f}")
    OUTPUT.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print("Saved", OUTPUT)


if __name__ == "__main__":
    main()
