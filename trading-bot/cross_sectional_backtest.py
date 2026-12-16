#!/usr/bin/env python3
"""Backtest of the DEPLOYED Cross-Sectional rule (cross_sectional.py) plus simple variants.

Deployed rule, every UTC 00/08/16h on closed 1h bars:
  score = last 1h return / (ATR14(1h) / close) for 15 coins
  skip unless max(score) - min(score) >= DISPERSION_MIN
  BTC close > EMA72(1h) and EMA72 rising vs 12h ago -> LONG strongest
  BTC close < EMA72 and EMA72 falling             -> SHORT weakest
  hold exactly 8h; emergency exchange SL at 4%; cost 0.13% round trip.
Variants (chosen on TRAIN only, TEST reported once):
  fade    : same filters, but trade the OPPOSITE coin (short strongest / long weakest)
  lookback: score on the last N hours return/ATR instead of 1 hour
Fills: entry/exit at the boundary close; SL at trigger (no gap) -> live can be worse.
"""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab
from cross_sectional import DISPERSION_MIN, TOTAL_TRADE_COST_RATE, UNIVERSE

OUTPUT = Path(__file__).resolve().parent / "reports" / "cross_sectional_backtest.json"
STOP = 0.04


def load():
    data = {}
    for s in tuple(UNIVERSE) + ("BTCUSDT",):
        data[s] = lab.load_symbol(s, False)
    t0 = max(a[0, 0] for a in data.values())
    t1 = min(a[-1, 0] for a in data.values())
    grid = np.arange(t0, t1 + 1, 3_600_000)
    out = {}
    for s, a in data.items():
        idx = np.searchsorted(a[:, 0], grid)
        idx = np.clip(idx, 0, len(a) - 1)
        ok = a[idx, 0] == grid
        b = a[idx].copy()
        # forward-fill rare gaps
        for i in np.where(~ok)[0]:
            b[i] = b[i - 1] if i else b[i]
        out[s] = b
    return grid, out


def atr_series(b, n=14):
    h, l, c = b[:, 2], b[:, 3], b[:, 4]
    pc = np.roll(c, 1)
    pc[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    out = np.full(len(c), np.nan)
    out[n] = tr[1:n + 1].mean()
    for i in range(n + 1, len(c)):
        out[i] = (out[i - 1] * (n - 1) + tr[i]) / n
    return out


def run(grid, B, *, fade=False, lookback=1, disp=DISPERSION_MIN, hold=8, stop=STOP):
    syms = list(UNIVERSE)
    C = np.column_stack([B[s][:, 4] for s in syms])
    H = np.column_stack([B[s][:, 2] for s in syms])
    L = np.column_stack([B[s][:, 3] for s in syms])
    A = np.column_stack([atr_series(B[s]) for s in syms])
    btc = B["BTCUSDT"][:, 4]
    e = lab.ema(btc, 72)
    trades = []
    i = 100
    n = len(grid)
    while i < n - hold:
        if int(grid[i] // 3_600_000) % 8 != 7:          # bar i closes at an 8h boundary
            i += 1
            continue
        score = (C[i] / C[i - lookback] - 1) / (A[i] / C[i])
        if not np.isfinite(score).all() or score.max() - score.min() < disp:
            i += 1
            continue
        up = btc[i] > e[i] and e[i] > e[i - 12]
        dn = btc[i] < e[i] and e[i] < e[i - 12]
        if not (up or dn):
            i += 1
            continue
        if up:
            j, side = (int(np.argmin(score)), -1) if fade else (int(np.argmax(score)), 1)
        else:
            j, side = (int(np.argmax(score)), 1) if fade else (int(np.argmin(score)), -1)
        entry = C[i, j]
        sl = entry * (1 - side * stop)
        exit_px, how = C[i + hold, j], "time"
        for k in range(i + 1, i + hold + 1):
            if (side > 0 and L[k, j] <= sl) or (side < 0 and H[k, j] >= sl):
                exit_px, how = sl, "SL"
                break
        r = side * (exit_px / entry - 1) - TOTAL_TRADE_COST_RATE
        trades.append({"t": int(grid[i]), "sym": syms[j], "side": side, "ret": r, "how": how})
        i += hold
    return trades


def stats(trades, a, b):
    T = [x for x in trades if a <= x["t"] < b]
    if not T:
        return {"n": 0, "ret": 0.0, "dd": 0.0, "win": 0.0}
    r = np.array([x["ret"] for x in T])
    eq = np.cumprod(1 + r)                    # full margin x 1 per trade (unlevered)
    dd = float((1 - eq / np.maximum.accumulate(eq)).max() * 100)
    return {"n": len(T), "ret": round(float((eq[-1] - 1) * 100), 1), "dd": round(dd, 1),
            "win": round(float((r > 0).mean() * 100), 1), "avg_bp": round(float(r.mean() * 1e4), 1),
            "sl_pct": round(float(np.mean([x["how"] == "SL" for x in T]) * 100), 1)}


def main():
    grid, B = load()
    split = lab.SPLIT.timestamp() * 1000
    start, end = grid[0], grid[-1] + 1
    print("data", datetime.fromtimestamp(start / 1000, timezone.utc).date(), "->",
          datetime.fromtimestamp(end / 1000, timezone.utc).date(), "| unlevered, 1 trade at a time")
    dep = run(grid, B)
    print("DEPLOYED  TRAIN", stats(dep, start, split), "\n          TEST ", stats(dep, split, end))
    rows = []
    for fade, lb, disp in itertools.product((False, True), (1, 4, 8, 24), (0.0, DISPERSION_MIN, 2.0)):
        tr = run(grid, B, fade=fade, lookback=lb, disp=disp)
        rows.append({"fade": fade, "lookback": lb, "disp": disp, "train": stats(tr, start, split), "test": stats(tr, split, end)})
    rows.sort(key=lambda r: (r["train"]["ret"] / max(r["train"]["dd"], 1)), reverse=True)
    print("\nVariants ranked by TRAIN ret/DD (TEST never used to rank):")
    for r in rows[:10]:
        print(f"  fade={r['fade']!s:5} lookback={r['lookback']:2d}h disp={r['disp']:.2f} | TRAIN {r['train']} | TEST {r['test']}")
    pos = sum(1 for r in rows if r["test"]["ret"] > 0)
    print(f"\nTEST profitable: {pos}/{len(rows)} variants")
    OUTPUT.write_text(json.dumps({"deployed": {"train": stats(dep, start, split), "test": stats(dep, split, end)},
                                  "rows": rows}, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
