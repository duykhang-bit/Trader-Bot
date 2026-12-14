#!/usr/bin/env python3
"""Drawdown reducers for Trend AutoPilot (EMA20/100 + ADX20 + BTC EMA200, 4h, long-only).

Same data, costs and signals as autopilot_leverage_backtest.py. Each variant is a
portfolio-level rule; parameters are chosen on TRAIN only (best return/DD), then
TEST is reported once. Stops fill at trigger price (live can be worse).
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path

import numpy as np
import strategy_lab as lab
from autopilot_leverage_backtest import INITIAL, PARAMS, signals

OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_dd_research.json"


def simulate(frames, sigs, *, lev, stop=0.08, trail=0.0, slot=0.10, max_pos=10,
             breaker=0.0, cooldown=0, btc_fast=0):
    syms = list(frames)
    n = min(len(f) for f in frames.values())
    B = {s: frames[s][-n:] for s in syms}
    sig = {s: sigs[s].copy() for s in syms}
    if btc_fast:
        btc = B["BTCUSDT"][:, 4]
        ok = btc > lab.ema(btc, btc_fast)
        for s in syms:
            sig[s] &= ok
    cost = lab.COST_PER_SIDE
    active = {s: False for s in syms}
    blocked = {s: False for s in syms}
    stopp = {s: 0.0 for s in syms}
    rets = np.zeros(n)
    equity = peak = 1.0
    pause_until = -1
    for i in range(1, n):
        r = 0.0
        for s in syms:
            b = B[s]
            if not sig[s][i]:
                blocked[s] = False
            if not active[s]:
                continue
            w = slot * lev
            if b[i, 3] <= stopp[s]:
                r += w * (stopp[s] / b[i - 1, 4] - 1 - cost - b[i, 6])
                active[s] = False
                blocked[s] = True
                continue
            r += w * (b[i, 4] / b[i - 1, 4] - 1 - b[i, 6])
            if trail:
                stopp[s] = max(stopp[s], b[i, 2] * (1 - trail))
            if not sig[s][i]:
                r -= w * cost
                active[s] = False
        equity *= 1 + r
        if equity <= 0:
            rets[i] = -1.0
            return rets[: i + 1], True
        peak = max(peak, equity)
        if breaker and 1 - equity / peak >= breaker and i >= pause_until:
            for s in syms:
                if active[s]:
                    r -= slot * lev * cost
                    equity *= 1 - slot * lev * cost
                    active[s] = False
                    blocked[s] = True
            pause_until = i + cooldown
            peak = equity  # restart the drawdown clock after the cooldown
        rets[i] = r
        if i < pause_until:
            continue
        held = sum(active.values())
        for s in syms:
            if held >= max_pos:
                break
            if not active[s] and sig[s][i] and not blocked[s]:
                active[s] = True
                stopp[s] = B[s][i, 4] * (1 - stop)
                rets[i] -= slot * lev * cost
                equity *= 1 - slot * lev * cost
                held += 1
    return rets, False


def stats(values, ruined=False):
    eq = INITIAL * np.cumprod(1 + values)
    dd = 1 - eq / np.maximum.accumulate(eq)
    ret = (eq[-1] / INITIAL - 1) * 100 if not ruined else -100.0
    mdd = float(dd.max() * 100) if not ruined else 100.0
    return {"ret": round(float(ret), 2), "dd": round(mdd, 2),
            "calmar": round(float(ret / mdd), 3) if mdd > 0 else 0.0}


GRID = {
    "baseline": [{}],
    "trailing_stop": [{"trail": t} for t in (0.08, 0.10, 0.12, 0.15, 0.20)],
    "max_positions": [{"max_pos": k} for k in (3, 4, 5, 6)],
    "smaller_slots": [{"slot": w} for w in (0.05, 0.06, 0.07, 0.08)],
    "dd_breaker": [{"breaker": b, "cooldown": c} for b, c in itertools.product((0.10, 0.15, 0.20, 0.25), (6, 18, 42))],
    "btc_fast_filter": [{"btc_fast": m} for m in (50, 100)],
    "combo": [{"trail": t, "max_pos": k, "breaker": b, "cooldown": 18, "btc_fast": m}
              for t, k, b, m in itertools.product((0.0, 0.10, 0.15), (4, 6, 10), (0.0, 0.15, 0.20), (0, 50))],
}


def main():
    data = {s: lab.attach_funding(lab.load_symbol(s, True), lab.load_funding(s, True)) for s in lab.SYMBOLS}
    frames = {s: lab.resample(b, 4) for s, b in data.items()}
    n, sigs = signals(frames)
    times = frames[lab.SYMBOLS[0]][-n:, 0]
    split = int(np.searchsorted(times, lab.SPLIT.timestamp() * 1000))
    out = []
    for lev in (1, 2, 3, 4, 5):
        for family, grid in GRID.items():
            scored = []
            for params in grid:
                vals, ruined = simulate(frames, sigs, lev=lev, **params)
                if ruined:
                    continue
                scored.append((stats(vals[:split]), params, vals))
            if not scored:
                continue
            train, params, vals = max(scored, key=lambda x: (x[0]["calmar"], x[0]["ret"]))
            test = stats(vals[split:])
            out.append({"lev": lev, "family": family, "params": params, "train": train, "test": test})
            print(f"{lev}x {family:16s} {json.dumps(params):70s} TRAIN {train['ret']:+7.1f}% DD {train['dd']:5.1f}% | "
                  f"TEST {test['ret']:+7.1f}% DD {test['dd']:5.1f}% calmar {test['calmar']:.2f}")
    OUTPUT.write_text(json.dumps({"params": PARAMS, "results": out}, indent=2), encoding="utf-8")
    print("Saved", OUTPUT)


if __name__ == "__main__":
    main()
