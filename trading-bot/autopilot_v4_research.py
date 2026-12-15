#!/usr/bin/env python3
"""AutoPilot v4 research: pyramiding + multi-timeframe ensemble on top of deployed v2.

Base logic = deployed v2 (EMA50/200, ADX>20 to enter, hold until trend flips, BTC EMA200
regime, initial stop 4xATR, chandelier trail 3xATR, 6-bar cooldown after a loss,
1 unit = risk% of equity at the initial stop, notional cap 50%/unit).

New knobs (chosen on TRAIN only by return/DD; TEST printed once, plus calendar years):
  add_atr  : add one more unit each time price moves add_atr x ATR in favour (0 = off)
  max_units: max units per coin (1 = no pyramiding)
  On every add, the whole position's stop is raised to (add price - stop_atr x ATR) for longs
  (mirror for shorts) but never loosened, so open risk stays bounded.
  tf       : "4h" only, or "4h+1d" (two independent books, each with half the risk).
Costs: fees+slippage per side, funding. Stops fill at trigger (no gap) -> live can be worse.
"""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab

INITIAL = 200.0
COST = lab.COST_PER_SIDE
SYMS = tuple(lab.SYMBOLS)
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v4_research.json"


def build(hours):
    frames = {s: lab.resample(lab.attach_funding(lab.load_symbol(s, True), lab.load_funding(s, True)), hours)
              for s in SYMS}
    n = min(len(f) for f in frames.values())
    btc = frames["BTCUSDT"][-n:, 4]
    be = lab.ema(btc, 200)
    bull, bear = btc > be, btc < be
    ind = {}
    for s, raw in frames.items():
        b = raw[-n:]
        c = b[:, 4]
        f, sl = lab.ema(c, 50), lab.ema(c, 200)
        adx = lab.adx(b[:, 2], b[:, 3], c)
        kl, ks = (f > sl) & bull, (f < sl) & bear
        el, es = kl & (adx > 20), ks & (adx > 20)
        el[:200] = es[:200] = False
        ind[s] = {"b": b, "kl": kl, "ks": ks, "el": el, "es": es, "atr": lab.atr(b[:, 2], b[:, 3], c)}
    return ind["BTCUSDT"]["b"][:, 0], ind


def run(times, ind, *, risk=0.01, add_atr=0.0, max_units=1, cap=0.5, cool=6, trail=3.0, stop_atr=4.0):
    """Return per-bar portfolio returns (aligned to `times`)."""
    n = len(times)
    pos, blocked, wait = {}, {s: 0 for s in SYMS}, {s: -1 for s in SYMS}
    eq = 1.0
    rets = np.zeros(n)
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
                p["stop"] = max(p["stop"], hi - trail * a) if side > 0 else min(p["stop"], lo + trail * a)
                if not (d["kl"][i] if side > 0 else d["ks"][i]):
                    exit_px = c
                    r -= w * COST
                elif add_atr and p["units"] < max_units and side * (c - p["last_add"]) >= add_atr * a:
                    dist = min(stop_atr * a / c, 0.18)
                    add_w = min(risk * eq / dist, cap * eq) / max(eq, 1e-12)
                    p["w"] += add_w
                    p["units"] += 1
                    p["last_add"] = c
                    new_stop = c * (1 - side * dist)
                    p["stop"] = max(p["stop"], new_stop) if side > 0 else min(p["stop"], new_stop)
                    r -= add_w * COST
            if exit_px is not None:
                if stopped:
                    blocked[s] = side
                if side * (exit_px / p["avg"] - 1) < 0:
                    wait[s] = i + cool
                del pos[s]
            elif s in pos:
                pos[s]["avg"] = pos[s].get("avg", pos[s]["entry"])
        eq *= 1 + r
        rets[i] = r
        if eq <= 0:
            rets[i] = -1.0
            return rets
        for s in SYMS:
            d = ind[s]
            if blocked[s] == 1 and not d["el"][i]:
                blocked[s] = 0
            if blocked[s] == -1 and not d["es"][i]:
                blocked[s] = 0
            if s in pos or i < wait[s]:
                continue
            want = 1 if d["el"][i] and blocked[s] != 1 else (-1 if d["es"][i] and blocked[s] != -1 else 0)
            if not want:
                continue
            c = d["b"][i, 4]
            dist = min(stop_atr * d["atr"][i] / c, 0.18)
            w = min(risk / dist, cap)
            pos[s] = {"side": want, "w": w, "entry": c, "avg": c, "stop": c * (1 - want * dist),
                      "units": 1, "last_add": c}
            rets[i] -= w * COST
            eq *= 1 - w * COST
    return rets


def to_daily(times, rets):
    """Compound bar returns into UTC-day returns -> {day_ms: ret}."""
    out = {}
    for t, r in zip(times, rets):
        k = int(t // 86_400_000)
        out[k] = (1 + out.get(k, 0.0)) * (1 + r) - 1
    return out


def stats(daily):
    v = np.asarray(daily)
    eq = np.cumprod(1 + v)
    if (eq <= 0).any():
        return {"ret": -100.0, "dd": 100.0, "calmar": -1.0}
    dd = float((1 - eq / np.maximum.accumulate(eq)).max() * 100)
    ret = float((eq[-1] - 1) * 100)
    return {"ret": round(ret, 1), "dd": round(dd, 1), "calmar": round(ret / dd, 2) if dd else 0.0}


def main():
    t4, i4 = build(4)
    t1, i1 = build(24)
    split_day = int(lab.SPLIT.timestamp() * 1000 // 86_400_000)
    rows = []
    for tf, rk, add_atr, mu in itertools.product(("4h", "4h+1d"), (0.01, 0.015, 0.02),
                                                (0.0, 1.0, 2.0, 3.0), (1, 2, 3, 4)):
        if (add_atr == 0.0) != (mu == 1):
            continue
        if tf == "4h":
            d = to_daily(t4, run(t4, i4, risk=rk, add_atr=add_atr, max_units=mu))
        else:
            a = to_daily(t4, run(t4, i4, risk=rk / 2, add_atr=add_atr, max_units=mu))
            b = to_daily(t1, run(t1, i1, risk=rk / 2, add_atr=add_atr, max_units=mu))
            d = {k: (1 + a.get(k, 0.0)) * (1 + b.get(k, 0.0)) - 1 for k in sorted(set(a) | set(b))}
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
        n_te = len(te)
        te_eq = INITIAL * np.cumprod(1 + np.asarray(te))
        rows.append({"tf": tf, "risk": rk, "add_atr": add_atr, "max_units": mu, "train": stats(tr), "test": stats(te),
                     "test_per_day_usd": round(float((te_eq[-1] - INITIAL) / n_te), 2),
                     "test_min_usd": round(float(te_eq.min()), 0), "years": years})
    base = next(r for r in rows if r["tf"] == "4h" and r["risk"] == 0.01 and r["max_units"] == 1)
    print("DEPLOYED v2 (4h, 1%, no pyramiding):", base["train"], base["test"], f"${base['test_per_day_usd']}/day", base["years"])
    rows.sort(key=lambda r: r["train"]["calmar"], reverse=True)
    print("\nTop 15 by TRAIN return/DD (TEST never used to rank):")
    for r in rows[:15]:
        print(f"  {r['tf']:6s} risk{r['risk']*100:4.1f}% add{r['add_atr']:.0f}ATR units{r['max_units']} | "
              f"TRAIN {r['train']['ret']:+6.1f}%/DD{r['train']['dd']:4.1f} | TEST {r['test']['ret']:+6.1f}%/DD{r['test']['dd']:4.1f} "
              f"${r['test_per_day_usd']}/day min${r['test_min_usd']:.0f} | {r['years']}")
    OUTPUT.write_text(json.dumps({"deployed": base, "rows": rows}, indent=1), encoding="utf-8")
    print("Saved", OUTPUT)


if __name__ == "__main__":
    main()
