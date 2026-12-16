#!/usr/bin/env python3
"""Cross-Sectional v2 research: targeted fixes for "shorts the bottom / longs the top".

Base = deployed rule (cross_sectional.py), replicated in cross_sectional_backtest.py.
Knobs (chosen on TRAIN = before 2025-07-01 by return/DD with >= 100 trades; TEST once):
  rank      : 0 = most extreme coin (deployed), 1/2 = 2nd/3rd from the extreme
  max_abs   : skip the candidate if |1h score| > max_abs (do not chase a blow-off bar); 99 = off
  trend     : candidate must agree with its own 4h trend (close vs EMA50 of 4h closes) and be
              no further than ext ATR(4h) away from that EMA; 0 = off
  hold      : hours held (4 / 8 / 24); stop 4% (as deployed); cost 0.13% round trip
Unlevered, one trade at a time. Stops fill at trigger (no gap) -> live can be worse.
"""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab
import cross_sectional_backtest as xb

OUTPUT = Path(__file__).resolve().parent / "reports" / "cross_sectional_v2_research.json"


def prep(grid, B):
    syms = list(xb.UNIVERSE)
    C = np.column_stack([B[s][:, 4] for s in syms])
    H = np.column_stack([B[s][:, 2] for s in syms])
    L = np.column_stack([B[s][:, 3] for s in syms])
    A = np.column_stack([xb.atr_series(B[s]) for s in syms])
    # 4h EMA50 and ATR, evaluated on 1h grid using the last 200h of closes (EMA of every 4th close)
    E4 = np.full_like(C, np.nan)
    A4 = np.full_like(C, np.nan)
    for j in range(C.shape[1]):
        c4 = C[3::4, j]
        e = lab.ema(c4, 50)
        hi4 = np.maximum.reduceat(H[:, j], np.arange(0, len(H), 4))[: len(c4)]
        lo4 = np.minimum.reduceat(L[:, j], np.arange(0, len(L), 4))[: len(c4)]
        a = lab.atr(hi4, lo4, c4)
        idx = (np.arange(len(C)) - 3) // 4
        ok = idx >= 0
        E4[ok, j] = e[idx[ok]]
        A4[ok, j] = a[idx[ok]]
    btc = B["BTCUSDT"][:, 4]
    return syms, C, H, L, A, E4, A4, btc, lab.ema(btc, 72)


def run(grid, P, *, rank=0, max_abs=99.0, trend=0, ext=99.0, hold=8, stop=0.04):
    syms, C, H, L, A, E4, A4, btc, e = P
    out, i, n = [], 300, len(grid)
    while i < n - hold:
        if int(grid[i] // 3_600_000) % 8 != 7:
            i += 1
            continue
        score = (C[i] / C[i - 1] - 1) / (A[i] / C[i])
        if not np.isfinite(score).all() or score.max() - score.min() < xb.DISPERSION_MIN:
            i += 1
            continue
        up = btc[i] > e[i] and e[i] > e[i - 12]
        dn = btc[i] < e[i] and e[i] < e[i - 12]
        if not (up or dn):
            i += 1
            continue
        side = 1 if up else -1
        order = np.argsort(-score) if up else np.argsort(score)    # strongest first (LONG) / weakest first (SHORT)
        pick = None
        for j in order[rank:]:
            if abs(score[j]) > max_abs:
                continue
            if trend:
                if not np.isfinite(E4[i, j]) or not np.isfinite(A4[i, j]):
                    continue
                if side * (C[i, j] - E4[i, j]) <= 0:              # must be on the trend side of its own 4h EMA50
                    continue
                if abs(C[i, j] - E4[i, j]) > ext * A4[i, j]:      # not over-extended from it
                    continue
            pick = int(j)
            break
        if pick is None:
            i += 1
            continue
        j = pick
        en = C[i, j]
        sl = en * (1 - side * stop)
        px = C[i + hold, j]
        for k in range(i + 1, i + hold + 1):
            if (side > 0 and L[k, j] <= sl) or (side < 0 and H[k, j] >= sl):
                px = sl
                break
        out.append({"t": int(grid[i]), "ret": side * (px / en - 1) - xb.TOTAL_TRADE_COST_RATE, "how": ""})
        i += hold
    return out


def years(trades):
    res = {}
    for y in (2023, 2024, 2025, 2026):
        a = datetime(y, 1, 1, tzinfo=timezone.utc).timestamp() * 1000
        b = datetime(y + 1, 1, 1, tzinfo=timezone.utc).timestamp() * 1000
        s = xb.stats(trades, a, b)
        res[y] = f"{s['ret']:+.0f}%/DD{s['dd']:.0f} n{s['n']}"
    return res


def main():
    grid, B = xb.load()
    P = prep(grid, B)
    split = lab.SPLIT.timestamp() * 1000
    start, end = grid[0], grid[-1] + 1
    base = run(grid, P)
    print("DEPLOYED TRAIN", xb.stats(base, start, split), "TEST", xb.stats(base, split, end), years(base))
    rows = []
    for rank, max_abs, (trend, ext), hold in itertools.product(
            (0, 1, 2), (99.0, 3.0, 2.0), ((0, 99.0), (1, 99.0), (1, 3.0), (1, 2.0)), (4, 8, 24)):
        tr = run(grid, P, rank=rank, max_abs=max_abs, trend=trend, ext=ext, hold=hold)
        a, b = xb.stats(tr, start, split), xb.stats(tr, split, end)
        rows.append({"rank": rank, "max_abs": max_abs, "trend": trend, "ext": ext, "hold": hold,
                     "train": a, "test": b, "years": years(tr)})
    ok = [r for r in rows if r["train"]["n"] >= 100]
    ok.sort(key=lambda r: r["train"]["ret"] / max(r["train"]["dd"], 1), reverse=True)
    print(f"\n{len(rows)} configs. Top 12 by TRAIN ret/DD (TEST never used to rank):")
    for r in ok[:12]:
        print(f"  rank{r['rank']} maxabs{r['max_abs']:>4} trend{r['trend']} ext{r['ext']:>4} hold{r['hold']:>2}h | "
              f"TRAIN {r['train']['ret']:+7.1f}%/DD{r['train']['dd']:4.1f} win{r['train']['win']} n{r['train']['n']} | "
              f"TEST {r['test']['ret']:+6.1f}%/DD{r['test']['dd']:4.1f} win{r['test']['win']} | {r['years']}")
    pos = sum(1 for r in rows if r["test"]["ret"] > 0)
    print(f"\nTEST profitable: {pos}/{len(rows)}; TEST profitable among TRAIN top-12: "
          f"{sum(1 for r in ok[:12] if r['test']['ret'] > 0)}/12")
    OUTPUT.write_text(json.dumps({"deployed": {"train": xb.stats(base, start, split), "test": xb.stats(base, split, end)},
                                  "rows": rows}, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
