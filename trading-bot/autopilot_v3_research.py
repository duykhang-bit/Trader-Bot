#!/usr/bin/env python3
"""AutoPilot v3 research: does a wider universe + portfolio limits beat deployed v2?

Entry/exit logic is exactly deployed v2 (EMA50/200, ADX>20 to enter, hold until trend flips,
BTC EMA200 regime, 4xATR stop, 3xATR trail, 6-bar cooldown after a loss, risk-sized).
Only portfolio-level knobs change:
  universe : 10 original coins vs 23 large caps (extra 13 picked by market cap, NOT by result;
             all still exist today -> survivorship bias, so treat wider-universe gains cautiously)
  max_pos  : cap on simultaneous positions; when capped, strongest ADX gets the slot
  max_gross: cap on total notional / equity
  risk     : % equity lost if a position hits its initial stop
Config is chosen on TRAIN only (return / max drawdown). TEST (07/2025-11/2026) is printed once,
plus calendar-year slices (2023, 2024, 2025, 2026) of the full run for consistency.
Costs: fees+slippage per side and funding, as in all other research here. Stops fill at trigger.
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
BASE10 = tuple(lab.SYMBOLS)
EXTRA13 = ("DOTUSDT", "TRXUSDT", "ATOMUSDT", "NEARUSDT", "UNIUSDT", "ETCUSDT", "BCHUSDT", "XLMUSDT",
           "FILUSDT", "AAVEUSDT", "OPUSDT", "APTUSDT", "INJUSDT")
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v3_research.json"


def build(symbols, fast=50, slow=200, adx_min=20.0, frames=None):
    frames = frames or {}
    for s in symbols:
        if s not in frames:
            raw = lab.attach_funding(lab.load_symbol(s, True), lab.load_funding(s, True))
            frames[s] = lab.resample(raw, 4)
    n = min(len(f) for f in frames.values())
    btc = frames["BTCUSDT"][-n:, 4]
    be = lab.ema(btc, 200)
    bull, bear = btc > be, btc < be
    ind = {}
    for s, raw in frames.items():
        b = raw[-n:]
        c = b[:, 4]
        f, sl = lab.ema(c, fast), lab.ema(c, slow)
        adx = lab.adx(b[:, 2], b[:, 3], c)
        keep_l, keep_s = (f > sl) & bull, (f < sl) & bear
        ent_l, ent_s = keep_l & (adx > adx_min), keep_s & (adx > adx_min)
        ent_l[:max(slow, 200)] = ent_s[:max(slow, 200)] = False
        ind[s] = {"b": b, "keep_l": keep_l, "keep_s": keep_s, "ent_l": ent_l, "ent_s": ent_s, "adx": adx,
                  "atr": lab.atr(b[:, 2], b[:, 3], c)}
    return n, ind, frames


def run(n, ind, symbols, *, risk=0.01, max_pos=99, max_gross=99.0, cap=0.5, cool=6, trail=3.0, stop_atr=4.0):
    syms = [s for s in symbols if s in ind]
    pos, blocked, wait = {}, {s: 0 for s in syms}, {s: -1 for s in syms}
    eq, gross = 1.0, 0.0
    curve = np.ones(n)
    ntr = 0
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
                p["stop"] = max(p["stop"], hi - trail * d["atr"][i]) if side > 0 else min(p["stop"], lo + trail * d["atr"][i])
                if not (d["keep_l"][i] if side > 0 else d["keep_s"][i]):
                    exit_px = c
                    r -= w * COST
            if exit_px is not None:
                ntr += 1
                if stopped:
                    blocked[s] = side
                if side * (exit_px / p["entry"] - 1) - 2 * COST < 0:
                    wait[s] = i + cool
                gross -= w
                del pos[s]
        eq *= 1 + r
        if eq <= 0:
            curve[i:] = 0
            return curve, ntr
        cands = []
        for s in syms:
            d = ind[s]
            if blocked[s] == 1 and not d["ent_l"][i]:
                blocked[s] = 0
            if blocked[s] == -1 and not d["ent_s"][i]:
                blocked[s] = 0
            if s in pos or i < wait[s]:
                continue
            want = 1 if d["ent_l"][i] and blocked[s] != 1 else (-1 if d["ent_s"][i] and blocked[s] != -1 else 0)
            if want:
                cands.append((d["adx"][i], s, want))
        for _, s, want in sorted(cands, reverse=True):
            if len(pos) >= max_pos:
                break
            d = ind[s]
            c = d["b"][i, 4]
            dist = min(stop_atr * d["atr"][i] / c, 0.18)
            w = min(risk / dist, cap)
            if gross + w > max_gross:
                continue
            pos[s] = {"side": want, "w": w, "entry": c, "stop": c * (1 - want * dist)}
            gross += w
            eq *= 1 - w * COST
        curve[i] = eq
    return curve, ntr


def stats(curve):
    c = curve / curve[0]
    if (c <= 0).any() or not np.isfinite(c).all():
        return {"ret": -100.0, "dd": 100.0, "calmar": -1.0}
    dd = float((1 - c / np.maximum.accumulate(c)).max() * 100)
    ret = float((c[-1] - 1) * 100)
    return {"ret": round(ret, 1), "dd": round(dd, 1), "calmar": round(ret / dd, 2) if dd else 0.0}


def yearly(times, curve):
    out = {}
    for y in (2023, 2024, 2025, 2026):
        a = int(np.searchsorted(times, datetime(y, 1, 1, tzinfo=timezone.utc).timestamp() * 1000))
        b = int(np.searchsorted(times, datetime(y + 1, 1, 1, tzinfo=timezone.utc).timestamp() * 1000))
        b = min(b, len(curve))
        if b - a > 100:
            s = stats(curve[a:b])
            out[y] = f"{s['ret']:+.0f}%/DD{s['dd']:.0f}"
    return out


def main():
    n, ind, _ = build(BASE10 + EXTRA13)
    times = ind["BTCUSDT"]["b"][:, 0]
    split = int(np.searchsorted(times, lab.SPLIT.timestamp() * 1000))
    universes = {"10": BASE10, "23": BASE10 + EXTRA13}
    rows = []
    for (uname, uni), mp, mg, rk in itertools.product(
            universes.items(), (5, 8, 12, 99), (1.5, 2.5, 99.0), (0.005, 0.01, 0.015)):
        if uname == "10" and mp == 12:
            continue
        cv, ntr = run(n, ind, uni, risk=rk, max_pos=mp, max_gross=mg)
        rows.append({"uni": uname, "max_pos": mp, "max_gross": mg, "risk": rk, "trades": ntr,
                     "train": stats(cv[:split]), "test": stats(cv[split:]), "years": yearly(times, cv)})
    base = next(r for r in rows if r["uni"] == "10" and r["max_pos"] == 99 and r["max_gross"] == 99.0 and r["risk"] == 0.01)
    print("DEPLOYED v2 (10 coins, no caps, 1%):", base["train"], base["test"], base["years"])
    rows.sort(key=lambda r: r["train"]["calmar"], reverse=True)
    print("\nTop 12 by TRAIN return/DD (TEST was never used to rank):")
    for r in rows[:12]:
        print(f"  uni{r['uni']:>2} pos{r['max_pos']:>2} gross{r['max_gross']:>4} risk{r['risk']*100:4.1f}% | "
              f"TRAIN {r['train']['ret']:+6.1f}%/DD{r['train']['dd']:4.1f} | TEST {r['test']['ret']:+6.1f}%/DD{r['test']['dd']:4.1f} "
              f"| {r['years']}")
    for uname in ("10", "23"):
        sub = [r for r in rows if r["uni"] == uname and r["max_pos"] == 99 and r["max_gross"] == 99.0]
        print(f"\nUniverse {uname}, no caps:", [(r['risk'], r['test']['ret'], r['test']['dd']) for r in sorted(sub, key=lambda x: x['risk'])])
    OUTPUT.write_text(json.dumps({"deployed": base, "rows": rows}, indent=1), encoding="utf-8")
    print("Saved", OUTPUT)


def tune():
    """Core-parameter grid on the 10 deployed coins (selection on TRAIN only)."""
    cache = {}
    rows = []
    for fast, slow, adx_min in itertools.product((20, 30, 50), (100, 150, 200), (15.0, 20.0, 25.0)):
        if fast >= slow:
            continue
        n, ind, cache = build(BASE10, fast, slow, adx_min, cache)
        times = ind["BTCUSDT"]["b"][:, 0]
        split = int(np.searchsorted(times, lab.SPLIT.timestamp() * 1000))
        for trail, stop_atr in itertools.product((2.0, 3.0, 4.0, 5.0), (3.0, 4.0, 6.0)):
            cv, ntr = run(n, ind, BASE10, trail=trail, stop_atr=stop_atr)
            rows.append({"fast": fast, "slow": slow, "adx": adx_min, "trail": trail, "stop_atr": stop_atr,
                         "trades": ntr, "train": stats(cv[:split]), "test": stats(cv[split:]), "years": yearly(times, cv)})
    rows.sort(key=lambda r: r["train"]["calmar"], reverse=True)
    dep = next(r for r in rows if (r["fast"], r["slow"], r["adx"], r["trail"], r["stop_atr"]) == (50, 200, 20.0, 3.0, 4.0))
    rank = rows.index(dep) + 1
    print(f"\n{len(rows)} core-parameter configs. Deployed (50/200, ADX20, trail3, stop4) ranks #{rank} on TRAIN: "
          f"TRAIN {dep['train']['ret']:+.1f}%/DD{dep['train']['dd']:.1f} TEST {dep['test']['ret']:+.1f}%/DD{dep['test']['dd']:.1f}")
    print("Top 10 by TRAIN return/DD:")
    for r in rows[:10]:
        print(f"  EMA{r['fast']}/{r['slow']} ADX{r['adx']:.0f} trail{r['trail']:.0f} stop{r['stop_atr']:.0f} | "
              f"TRAIN {r['train']['ret']:+6.1f}%/DD{r['train']['dd']:4.1f} | TEST {r['test']['ret']:+6.1f}%/DD{r['test']['dd']:4.1f} | {r['years']}")
    pos = sum(1 for r in rows if r["test"]["ret"] > 0)
    print(f"TEST profitable in {pos}/{len(rows)} configs; median TEST {np.median([r['test']['ret'] for r in rows]):+.1f}%, "
          f"median DD {np.median([r['test']['dd'] for r in rows]):.1f}%")
    (OUTPUT.with_name("autopilot_v3_tune.json")).write_text(json.dumps(rows, indent=1), encoding="utf-8")


if __name__ == "__main__":
    import sys
    tune() if "tune" in sys.argv else main()
