#!/usr/bin/env python3
"""Why does AutoPilot v2 lose? Trade-level attribution + targeted fixes.

Baseline = deployed v2: EMA50/200 + ADX>20 + BTC EMA200 regime, long+short, 4h,
stop 4xATR, trail 3xATR, 1% risk per trade, notional cap 50% equity per coin.

Fixes tested (selected on TRAIN by return/DD, TEST reported once):
  hold   : enter needs ADX>20, but stay in while EMA trend + BTC regime hold
           (do not exit just because ADX dips) -> fewer whipsaw exits/re-entries.
  confirm: entry signal must be on for k consecutive closed bars.
  adx_in : stricter entry ADX threshold.
  cool   : after a losing trade, the coin waits N bars before re-entry.
"""
from __future__ import annotations

import itertools
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab

INITIAL = 200.0
COST = lab.COST_PER_SIDE
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v2_loss_research.json"


def indicators(frames):
    n = min(len(f) for f in frames.values())
    btc = frames["BTCUSDT"][-n:, 4]
    be = lab.ema(btc, 200)
    out = {}
    for s, raw in frames.items():
        b = raw[-n:]
        c = b[:, 4]
        out[s] = {"b": b, "f": lab.ema(c, 50), "sl": lab.ema(c, 200), "adx": lab.adx(b[:, 2], b[:, 3], c),
                  "atr": lab.atr(b[:, 2], b[:, 3], c), "bull": btc > be, "bear": btc < be}
    return n, out


def run(n, ind, *, hold=False, confirm=1, adx_in=20.0, cool=0, risk=0.01, cap=0.5):
    syms = list(ind)
    warm = 200
    trend_l = {s: (ind[s]["f"] > ind[s]["sl"]) & ind[s]["bull"] for s in syms}
    trend_s = {s: (ind[s]["f"] < ind[s]["sl"]) & ind[s]["bear"] for s in syms}
    ent_l, ent_s = {}, {}
    for s in syms:
        el = trend_l[s] & (ind[s]["adx"] > adx_in)
        es = trend_s[s] & (ind[s]["adx"] > adx_in)
        if confirm > 1:
            el = np.array([el[max(0, i - confirm + 1): i + 1].all() for i in range(n)])
            es = np.array([es[max(0, i - confirm + 1): i + 1].all() for i in range(n)])
        el[:warm] = es[:warm] = False
        ent_l[s], ent_s[s] = el, es
    # stay-in rule
    if hold:
        keep_l, keep_s = trend_l, trend_s
    else:
        keep_l = {s: trend_l[s] & (ind[s]["adx"] > 20) for s in syms}
        keep_s = {s: trend_s[s] & (ind[s]["adx"] > 20) for s in syms}
    pos, blocked, wait = {}, {s: 0 for s in syms}, {s: -1 for s in syms}
    eq = 1.0
    curve = np.ones(n)
    trades = []
    for i in range(1, n):
        r = 0.0
        for s in list(pos):
            b, p = ind[s]["b"], pos[s]
            side, w = p["side"], p["w"]
            hi, lo, c, prev = b[i, 2], b[i, 3], b[i, 4], b[i - 1, 4]
            exit_px = reason = None
            if (lo <= p["stop"]) if side > 0 else (hi >= p["stop"]):
                exit_px, reason = p["stop"], "SL" if p["stop"] == p["stop0"] else "trail"
                r += w * (side * (exit_px / prev - 1) - COST - side * b[i, 6])
            else:
                r += w * (side * (c / prev - 1) - side * b[i, 6])
                p["stop"] = max(p["stop"], hi - 3 * ind[s]["atr"][i]) if side > 0 else min(p["stop"], lo + 3 * ind[s]["atr"][i])
                if not (keep_l[s][i] if side > 0 else keep_s[s][i]):
                    exit_px, reason = c, "signal"
                    r -= w * COST
            if exit_px is not None:
                ret = side * (exit_px / p["entry"] - 1) - 2 * COST
                R = ret / p["dist"]
                trades.append({"sym": s, "side": side, "t_in": int(b[p["i"], 0]), "t_out": int(b[i, 0]),
                               "bars": i - p["i"], "R": R, "pnl_eq": R * risk * p["eq0"] if p["w"] < cap else ret * w * p["eq0"],
                               "reason": reason, "adx_in": p["adx"]})
                if reason in ("SL", "trail"):  # same as deployed v2: any stop hit blocks the side
                    blocked[s] = side
                if R < 0 and cool:
                    wait[s] = i + cool
                del pos[s]
        eq *= 1 + r
        if eq <= 0:
            curve[i:] = 0
            return curve, trades
        for s in syms:
            if blocked[s] == 1 and not ent_l[s][i]:
                blocked[s] = 0
            if blocked[s] == -1 and not ent_s[s][i]:
                blocked[s] = 0
            if s in pos or i < wait[s]:
                continue
            want = 1 if ent_l[s][i] and blocked[s] != 1 else (-1 if ent_s[s][i] and blocked[s] != -1 else 0)
            if not want:
                continue
            c = ind[s]["b"][i, 4]
            dist = min(4 * ind[s]["atr"][i] / c, 0.18)
            w = min(risk / dist, cap)
            pos[s] = {"side": want, "w": w, "entry": c, "stop": c * (1 - want * dist), "dist": dist,
                      "i": i, "eq0": eq * INITIAL, "adx": float(ind[s]["adx"][i])}
            pos[s]["stop0"] = pos[s]["stop"]
            eq *= 1 - w * COST
        curve[i] = eq
    return curve, trades


def stats(curve):
    c = curve / curve[0]
    if (c <= 0).any():
        return {"ret": -100.0, "dd": 100.0, "calmar": -1.0}
    dd = float((1 - c / np.maximum.accumulate(c)).max() * 100)
    ret = float((c[-1] - 1) * 100)
    return {"ret": round(ret, 2), "dd": round(dd, 2), "calmar": round(ret / dd, 3) if dd else 0.0}


def attribution(trades, t_from, t_to):
    T = [t for t in trades if t_from <= t["t_out"] < t_to]
    if not T:
        return {}
    R = np.array([t["R"] for t in T])
    out = {"trades": len(T), "win_pct": round(float((R > 0).mean() * 100), 1),
           "avg_win_R": round(float(R[R > 0].mean()), 2) if (R > 0).any() else 0,
           "avg_loss_R": round(float(R[R <= 0].mean()), 2) if (R <= 0).any() else 0,
           "sum_R": round(float(R.sum()), 1)}
    for key in ("reason", "side", "sym"):
        g = defaultdict(list)
        for t in T:
            g[t[key]].append(t["R"])
        out["by_" + key] = {str(k): {"n": len(v), "sum_R": round(float(np.sum(v)), 1),
                                     "win": round(float(np.mean(np.array(v) > 0) * 100), 0)} for k, v in g.items()}
    short = [t["R"] for t in T if t["bars"] <= 6]
    out["held_<=1day"] = {"n": len(short), "sum_R": round(float(np.sum(short)), 1)}
    sig_loss = [t for t in T if t["reason"] == "signal" and t["R"] < 0]
    out["signal_exit_losses"] = {"n": len(sig_loss), "sum_R": round(float(sum(t["R"] for t in sig_loss)), 1)}
    return out


def main():
    data = {s: lab.attach_funding(lab.load_symbol(s, True), lab.load_funding(s, True)) for s in lab.SYMBOLS}
    frames = {s: lab.resample(b, 4) for s, b in data.items()}
    n, ind = indicators(frames)
    times = ind["BTCUSDT"]["b"][:, 0]
    split = int(np.searchsorted(times, lab.SPLIT.timestamp() * 1000))
    t_split, t_end = times[split], times[-1] + 1

    curve, trades = run(n, ind)
    base = {"train": stats(curve[:split]), "test": stats(curve[split:]),
            "attr_train": attribution(trades, 0, t_split), "attr_test": attribution(trades, t_split, t_end)}
    print("BASELINE v2", base["train"], base["test"])
    for seg in ("attr_train", "attr_test"):
        a = base[seg]
        print(seg, {k: a[k] for k in ("trades", "win_pct", "avg_win_R", "avg_loss_R", "sum_R")})
        print("   theo lý do thoát:", a["by_reason"])
        print("   theo chiều:", a["by_side"])
        print("   giữ <=1 ngày:", a["held_<=1day"], "| thoát theo tín hiệu mà lỗ:", a["signal_exit_losses"])

    grid = [dict(hold=h, confirm=c, adx_in=a, cool=k)
            for h, c, a, k in itertools.product((False, True), (1, 2, 3), (20.0, 25.0, 30.0), (0, 6, 18))]
    rows = []
    for g in grid:
        cv, tr = run(n, ind, **g)
        ntr = sum(1 for t in tr if t["t_out"] < t_split)
        if ntr < 30:
            continue
        rows.append({"params": g, "train": stats(cv[:split]), "test": stats(cv[split:]),
                     "train_trades": ntr, "test_trades": sum(1 for t in tr if t["t_out"] >= t_split),
                     "attr_test": attribution(tr, t_split, t_end)})
    rows.sort(key=lambda r: r["train"]["calmar"], reverse=True)
    print("\nTop 10 by TRAIN return/DD:")
    for r in rows[:10]:
        a = r["attr_test"]
        print(f"  {json.dumps(r['params'])} TRAIN {r['train']['ret']:+6.1f}%/DD{r['train']['dd']:4.1f} | "
              f"TEST {r['test']['ret']:+6.1f}%/DD{r['test']['dd']:4.1f} | test trades {r['test_trades']} "
              f"win {a.get('win_pct')}% avgW {a.get('avg_win_R')}R avgL {a.get('avg_loss_R')}R")
    print("\nOne change at a time vs baseline (TEST):")
    for g in ({"hold": True}, {"confirm": 2}, {"confirm": 3}, {"adx_in": 25.0}, {"adx_in": 30.0}, {"cool": 6}, {"cool": 18}):
        p = {**dict(hold=False, confirm=1, adx_in=20.0, cool=0), **g}
        r = next(x for x in rows if x["params"] == p) if any(x["params"] == p for x in rows) else None
        if r:
            print(f"  {json.dumps(g):20s} TRAIN {r['train']['ret']:+6.1f}%/DD{r['train']['dd']:4.1f} | TEST {r['test']['ret']:+6.1f}%/DD{r['test']['dd']:4.1f} trades {r['test_trades']}")
    OUTPUT.write_text(json.dumps({"baseline": base, "rows": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    print("Saved", OUTPUT)


if __name__ == "__main__":
    main()
