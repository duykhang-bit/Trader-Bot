#!/usr/bin/env python3
"""Robustness check for the best Strategy Lab candidate (EMA+ADX + BTC filter, 4h).

1. Parameter neighbourhood: TEST result of every nearby parameter set, so a
   good number is not just one lucky combination.
2. Rolling yearly windows: result per calendar half-year with fixed params.
3. Cost stress: double fees+slippage.
Run after strategy_lab.py (uses its cached data):  py strategy_robustness.py
"""
import itertools
import json

import numpy as np

import strategy_lab as L


def portfolio_return(frames, params, lo_ms, hi_ms, cost_mult=1.0):
    bars, trades = [], []
    old = L.COST_PER_SIDE
    L.COST_PER_SIDE = old * cost_mult
    try:
        for b in frames.values():
            pos = L.strat_ema_adx_btc(b, btc=frames["BTCUSDT"], **params)
            lo, hi = np.searchsorted(b[:, 0], lo_ms), np.searchsorted(b[:, 0], hi_ms)
            bar, tr = L.simulate(b[max(lo - 1, 0):hi], pos[max(lo - 1, 0):hi])
            bars.append(bar)
            trades.append(tr)
    finally:
        L.COST_PER_SIDE = old
    m, _ = L.portfolio(bars, trades, "4h")
    return m


def main():
    data = {s: L.attach_funding(L.load_symbol(s, True), L.load_funding(s, True)) for s in L.SYMBOLS}
    frames = {s: L.resample(b, 4) for s, b in data.items()}
    split = L.SPLIT.timestamp() * 1000
    end = max(b[-1, 0] for b in frames.values()) + 1
    best = dict(fast=20, slow=100, adx_min=20, btc_ma=200)

    print("== Parameter neighbourhood (TEST window) ==")
    rows = []
    for fast, slow, adx_min, btc_ma in itertools.product([10, 20, 30], [100, 150, 200], [15, 20, 25], [100, 200]):
        p = dict(fast=fast, slow=slow, adx_min=adx_min, btc_ma=btc_ma)
        m = portfolio_return(frames, p, split, end)
        rows.append((p, m))
    rets = np.array([m["total_return_pct"] for _, m in rows])
    print(f"{len(rows)} combos: profitable {int((rets > 0).sum())}/{len(rows)}, "
          f"median {np.median(rets):.1f}%, worst {rets.min():.1f}%, best {rets.max():.1f}%")

    print("== Half-year windows (fixed best params) ==")
    halves = []
    for y in range(2023, 2027):
        for h in (1, 7):
            lo = L.datetime(y, h, 1, tzinfo=L.timezone.utc).timestamp() * 1000
            hi = L.datetime(y + (h == 7), 1 if h == 7 else 7, 1, tzinfo=L.timezone.utc).timestamp() * 1000
            if lo >= end:
                continue
            m = portfolio_return(frames, best, lo, min(hi, end))
            halves.append(dict(period=f"{y}-H{1 if h == 1 else 2}", **m))
            print(f"{y}-H{1 if h == 1 else 2}: ret {m['total_return_pct']:>7}%  DD {m['max_drawdown_pct']:>5}%  trades {m['trades']}")

    print("== Cost stress (TEST, 2x fees+slippage) ==")
    stress = portfolio_return(frames, best, split, end, cost_mult=2.0)
    print(f"ret {stress['total_return_pct']}%  DD {stress['max_drawdown_pct']}%")

    out = dict(best_params=best,
               neighbourhood=dict(combos=len(rows), profitable=int((rets > 0).sum()),
                                  median_pct=round(float(np.median(rets)), 2),
                                  worst_pct=round(float(rets.min()), 2), best_pct=round(float(rets.max()), 2)),
               half_years=halves, cost_stress_2x=stress)
    (L.ROOT / "reports" / "strategy_robustness.json").write_text(json.dumps(out, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
