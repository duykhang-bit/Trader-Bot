#!/usr/bin/env python3
"""AutoPilot v2 research: can the 10-coin 4h trend bot trade "better"?

Ideas tested on the same data/costs as autopilot_leverage_backtest.py:
  * direction: long-only (current), long+short, short-only. Short side uses the
    mirror rule: EMA fast < slow, ADX > th, BTC below its EMA.
  * stop: fixed 8% or k x ATR(14) at entry; optional ATR chandelier trailing.
  * EMA pair and ADX threshold.
Each coin gets 10% margin x leverage. Configs are ranked on TRAIN only
(return / max drawdown, min 30 trades), then TEST is reported once.
Stops fill at the trigger (no gap), so live results can be worse.
"""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab

INITIAL = 200.0
SLOT = 0.10
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v2_research.json"


def prepare(frames, fast, slow, adx_min, btc_ma=200):
    n = min(len(f) for f in frames.values())
    btc = frames["BTCUSDT"][-n:, 4]
    btc_e = lab.ema(btc, btc_ma)
    bull, bear = btc > btc_e, btc < btc_e
    out = {}
    for s, raw in frames.items():
        b = raw[-n:]
        c = b[:, 4]
        f, sl = lab.ema(c, fast), lab.ema(c, slow)
        strong = lab.adx(b[:, 2], b[:, 3], c) > adx_min
        warm = np.arange(n) >= max(slow, btc_ma)
        out[s] = (b, (f > sl) & strong & bull & warm, (f < sl) & strong & bear & warm, lab.atr(b[:, 2], b[:, 3], c))
    return n, out


def simulate(n, prep, *, direction, lev, stop_kind, stop_val, trail_atr):
    cost = lab.COST_PER_SIDE
    rets = np.zeros(n)
    trades = []
    w = SLOT * lev
    max_dist = 0.9 / lev  # keep the stop well before liquidation
    for s, (b, long_sig, short_sig, atr) in prep.items():
        hi, lo, c, fund = b[:, 2], b[:, 3], b[:, 4], b[:, 6]
        if direction == "L":
            short_sig = np.zeros(n, bool)
        elif direction == "S":
            long_sig = np.zeros(n, bool)
        side = 0
        stop = entry = 0.0
        blocked = 0
        for i in range(1, n):
            if blocked == 1 and not long_sig[i]:
                blocked = 0
            if blocked == -1 and not short_sig[i]:
                blocked = 0
            if side:
                hit = lo[i] <= stop if side > 0 else hi[i] >= stop
                if hit:
                    move = side * (stop / c[i - 1] - 1)
                    rets[i] += w * (move - cost - side * fund[i])
                    trades.append(side * (stop / entry - 1) - 2 * cost)
                    blocked, side = side, 0
                    continue
                rets[i] += w * (side * (c[i] / c[i - 1] - 1) - side * fund[i])
                if trail_atr:
                    if side > 0:
                        stop = max(stop, hi[i] - trail_atr * atr[i])
                    else:
                        stop = min(stop, lo[i] + trail_atr * atr[i])
                still = long_sig[i] if side > 0 else short_sig[i]
                if not still:
                    rets[i] -= w * cost
                    trades.append(side * (c[i] / entry - 1) - 2 * cost)
                    side = 0
            if not side:
                want = 1 if long_sig[i] and blocked != 1 else (-1 if short_sig[i] and blocked != -1 else 0)
                if want:
                    entry = c[i]
                    dist = stop_val if stop_kind == "pct" else stop_val * atr[i] / entry
                    dist = min(dist, max_dist)
                    stop = entry * (1 - want * dist)
                    side = want
                    rets[i] -= w * cost
    return rets, trades


def stats(v, trades=None):
    eq = INITIAL * np.cumprod(1 + v)
    if (eq <= 0).any():
        return {"ret": -100.0, "dd": 100.0, "calmar": -1.0, "trades": len(trades or [])}
    dd = float((1 - eq / np.maximum.accumulate(eq)).max() * 100)
    ret = float((eq[-1] / INITIAL - 1) * 100)
    out = {"ret": round(ret, 2), "dd": round(dd, 2), "calmar": round(ret / dd, 3) if dd else 0.0}
    if trades is not None:
        t = np.asarray(trades)
        out.update(trades=len(t), win=round(float((t > 0).mean() * 100), 1) if len(t) else 0.0)
    return out


def monthly(times, v):
    eq, rows, cur, acc = INITIAL, [], None, 1.0
    for t, x in zip(times, v):
        k = datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%y-%m")
        if cur and k != cur:
            rows.append((cur, round(eq * (acc - 1), 1)))
            eq *= acc
            acc = 1.0
        cur = k
        acc *= 1 + x
    rows.append((cur, round(eq * (acc - 1), 1)))
    return rows


def main():
    data = {s: lab.attach_funding(lab.load_symbol(s, True), lab.load_funding(s, True)) for s in lab.SYMBOLS}
    frames = {s: lab.resample(b, 4) for s, b in data.items()}
    rows = []
    for (fast, slow), adx_min in itertools.product(((20, 100), (10, 50), (20, 50), (50, 200)), (20, 25)):
        n, prep = prepare(frames, fast, slow, adx_min)
        times = next(iter(prep.values()))[0][:, 0]
        split = int(np.searchsorted(times, lab.SPLIT.timestamp() * 1000))
        for direction, lev, (sk, sv), trail in itertools.product(
                ("L", "LS", "S"), (1, 2, 3),
                (("pct", 0.08), ("atr", 2.0), ("atr", 3.0), ("atr", 4.0)), (0.0, 3.0)):
            v, tr = simulate(n, prep, direction=direction, lev=lev, stop_kind=sk, stop_val=sv, trail_atr=trail)
            # split trades by when they closed is not tracked; count share by bars instead
            train, test = stats(v[:split], []), stats(v[split:])
            train["trades"] = len(tr)
            rows.append({"fast": fast, "slow": slow, "adx": adx_min, "dir": direction, "lev": lev,
                         "stop": f"{sk}:{sv}", "trail_atr": trail, "train": train, "test": test,
                         "win_all": round(float((np.asarray(tr) > 0).mean() * 100), 1) if tr else 0.0,
                         "_v": v, "_t": times, "_split": split})
    eligible = [r for r in rows if r["train"]["trades"] >= 30]
    print(f"{len(rows)} configs. Baseline (current AutoPilot):")
    base = [r for r in rows if (r["fast"], r["slow"], r["adx"], r["dir"], r["stop"], r["trail_atr"]) ==
            (20, 100, 20, "L", "pct:0.08", 0.0)]
    for r in base:
        print(f"  {r['lev']}x TRAIN {r['train']['ret']:+.1f}%/DD{r['train']['dd']:.0f}  TEST {r['test']['ret']:+.1f}%/DD{r['test']['dd']:.0f}")
    print("\nTop 12 by TRAIN return/DD (then TEST, never used to choose):")
    top = sorted(eligible, key=lambda r: r["train"]["calmar"], reverse=True)[:12]
    for r in top:
        print(f"  EMA{r['fast']}/{r['slow']} ADX{r['adx']} {r['dir']:2s} {r['lev']}x {r['stop']:8s} trail{r['trail_atr']:.0f} "
              f"| TRAIN {r['train']['ret']:+7.1f}% DD{r['train']['dd']:5.1f} | TEST {r['test']['ret']:+7.1f}% DD{r['test']['dd']:5.1f} "
              f"| win {r['win_all']}% trades {r['train']['trades']}")
    print("\nDirection summary on TEST (median over all configs):")
    for d in ("L", "LS", "S"):
        sub = [r["test"] for r in rows if r["dir"] == d]
        print(f"  {d:2s} median ret {np.median([x['ret'] for x in sub]):+.1f}%  median DD {np.median([x['dd'] for x in sub]):.1f}%  "
              f"profitable {sum(x['ret'] > 0 for x in sub)}/{len(sub)}")
    best = top[0]
    print("\nTEST months of TRAIN-best:", monthly(best["_t"][best["_split"]:], best["_v"][best["_split"]:]))
    for r in rows:
        for k in ("_v", "_t", "_split"):
            r.pop(k)
    OUTPUT.write_text(json.dumps({"rows": rows}, indent=1), encoding="utf-8")
    print("Saved", OUTPUT)


if __name__ == "__main__":
    main()
