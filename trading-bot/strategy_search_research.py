#!/usr/bin/env python3
"""Strategy search: find a crypto futures strategy profitable OUT-OF-SAMPLE and in every calendar year.

Universe: 26 cached USDT-M perps (BTC ETH SOL BNB XRP DOGE LINK AVAX ADA LTC DOT TRX ATOM NEAR UNI ETC
BCH XLM FIL AAVE OP APT INJ SUI ARB 1000PEPE), 1h klines 2023-01-01 .. 2026-11-30 on one UTC grid,
NaN before a coin lists (SUI, ARB, PEPE) -> coin is not tradable there.
Funding: archive funding per coin; ARB and 1000PEPE have no cached funding file, so their funding is
proxied by the cross-sectional median funding of the other coins in the same hour (not zero, to avoid a
favourable bias for longs).
Costs: lab.COST_PER_SIDE (0.07%) on every change of notional, funding paid by longs / received by shorts.
Stops fill at the trigger price (no gap), same as the AutoPilot references -> live can be worse.

Protocol: parameters chosen on TRAIN (< lab.SPLIT = 2025-07-01) only, objective TRAIN return / max DD,
>= 100 TRAIN trades. For each family's TRAIN-best: TEST shown once, calendar years 2023-2026, 2x cost,
one-step neighbours on every numeric grid axis (must be TRAIN-profitable), daily-return correlation with
the deployed AutoPilot v2 baseline. Grid rows store TRAIN only.

Gate (all): TEST ret > 0 and TEST ret/DD >= 1.5; every year 2023..2026 > 0; TEST ret > 0 at 2x cost;
>= 75% of one-step neighbours TRAIN-profitable.

Families (see FAMILIES and the log reports/strategy_search_log.md):
  F1 xsec_daily : market-neutral cross-sectional on DAILY multi-day returns. Score = L-day return / 30d
                  vol ("tot") or L-day BTC-beta residual return / residual vol ("resid", residual momentum,
                  Blitz-Huij-Martens 2011). Long top-k / short bottom-k ("mom") or mirror ("rev"),
                  inverse-vol weights inside each leg, 0.5 gross per leg, rebalanced every R days.
Run: nice python3 strategy_search_research.py F1 [F2 ...]
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "reports" / "strategy_search_research.json"
COINS = ("BTC ETH SOL BNB XRP DOGE LINK AVAX ADA LTC DOT TRX ATOM NEAR UNI ETC BCH XLM FIL AAVE OP APT INJ "
         "SUI ARB 1000PEPE").split()
SYMS = [c + "USDT" for c in COINS]
COST = lab.COST_PER_SIDE
H1, DAY = 3_600_000, 86_400_000
SPLIT_MS = int(lab.SPLIT.timestamp() * 1000)
YEARS = (2023, 2024, 2025, 2026)


# ───────────────────────── data ─────────────────────────
def load_universe():
    raw = {s: lab.load_symbol(s, True) for s in SYMS}
    t0 = min(a[0, 0] for a in raw.values())
    t1 = max(a[-1, 0] for a in raw.values())
    grid = np.arange(t0, t1 + 1, H1)
    T, N = len(grid), len(SYMS)
    X = np.full((6, T, N), np.nan)  # o h l c v f
    fund_ok = np.zeros(N, bool)
    for j, s in enumerate(SYMS):
        a = lab.attach_funding(raw[s], lab.load_funding(s, True))
        idx = np.searchsorted(grid, a[:, 0])
        for k in range(5):
            X[k, idx, j] = a[:, k + 1]
        X[5, idx, j] = a[:, 6]
        fund_ok[j] = len(lab.load_funding(s, True)) > 0
    med = np.nanmedian(X[5][:, fund_ok], axis=1)
    for j in np.where(~fund_ok)[0]:
        live = np.isfinite(X[3, :, j])
        X[5, live, j] = med[live]
    return grid, X, fund_ok


def resample(grid, X, hours):
    T = len(grid) // hours * hours
    Z = X[:, :T].reshape(6, T // hours, hours, X.shape[2])
    o, h, l, c, v = Z[0, :, 0], Z[1].max(1), Z[2].min(1), Z[3, :, -1], Z[4].sum(1)
    f = np.nan_to_num(Z[5]).sum(1)
    bad = np.isnan(Z[3]).any(1)  # partial bar (listing) -> not tradable
    for a in (o, h, l, c, v):
        a[bad] = np.nan
    return grid[:T:hours], {"o": o, "h": h, "l": l, "c": c, "v": v, "f": f}


# ───────────────────────── stats ─────────────────────────
def to_daily(times, rets):
    d = {}
    for t, r in zip(times, rets):
        k = int(t // DAY)
        d[k] = (1 + d.get(k, 0.0)) * (1 + r) - 1
    return d


def stats(v):
    eq = np.cumprod(1 + np.asarray(v, float))
    if not len(eq) or (eq <= 0).any():
        return {"ret": -100.0, "dd": 100.0, "calmar": -1.0}
    dd = float((1 - eq / np.maximum.accumulate(eq)).max() * 100)
    ret = float((eq[-1] - 1) * 100)
    return {"ret": round(ret, 1), "dd": round(dd, 1), "calmar": round(ret / dd, 2) if dd else 0.0}


def summarize(times, rets, entries_t):
    d = to_daily(times, rets)
    days = sorted(d)
    sd = SPLIT_MS // DAY
    out = {"train": stats([d[k] for k in days if k < sd]), "test": stats([d[k] for k in days if k >= sd])}
    yrs = {}
    for y in YEARS:
        lo = int(datetime(y, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
        hi = int(datetime(y + 1, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
        yrs[y] = stats([d[k] for k in days if lo <= k < hi])
    out["years"] = yrs
    et = np.asarray(entries_t)
    out["train_trades"] = int((et < SPLIT_MS).sum())
    out["test_trades"] = int((et >= SPLIT_MS).sum())
    return out, d


# ───────────────────────── engines ─────────────────────────
def run_weights(D, W, cost=COST):
    """W[t, j] = target weight (fraction of equity) decided at close of bar t, held over bar t+1.
    Returns per-bar returns and entry timestamps (a coin going from flat/opposite to a new side)."""
    c, f = D["c"], D["f"]
    W = np.where(np.isfinite(c), np.nan_to_num(W), 0.0)
    r = np.zeros_like(c)
    r[1:] = c[1:] / c[:-1] - 1
    r = np.nan_to_num(r)
    held = np.zeros_like(W)
    held[1:] = W[:-1]
    turn = np.abs(np.diff(W, axis=0, prepend=0.0))
    bar = (held * r).sum(1) - (held * f).sum(1) - cost * turn.sum(1)
    sg = np.sign(W)
    prev = np.vstack([np.zeros((1, W.shape[1])), sg[:-1]])
    ent = (sg != 0) & (sg != prev)
    entries = np.repeat(D["t"][:, None], W.shape[1], 1)[ent]
    return bar, entries


def vol(D, n=30):
    c = D["c"]
    lr = np.full_like(c, np.nan)
    lr[1:] = np.log(c[1:] / c[:-1])
    out = np.full_like(c, np.nan)
    for t in range(n, len(c)):
        w = lr[t - n + 1:t + 1]
        ok = np.isfinite(w).all(0)
        out[t, ok] = w[:, ok].std(0)
    return out, lr


# ───────────────────────── F1: daily cross-sectional ─────────────────────────
def f1_weights(D, cache, L, R, k, score, direction):
    c = D["c"]
    T, N = c.shape
    sig, lr = cache["vol30"], cache["lr"]
    if score == "tot":
        s = np.full_like(c, np.nan)
        s[L:] = (c[L:] / c[:-L] - 1) / (sig[L:] * np.sqrt(L))
    else:
        key = ("resid", L)
        if key not in cache:
            b = lr[:, 0]
            s = np.full_like(c, np.nan)
            Wb = 60
            for t in range(max(L, Wb), T):
                y = lr[t - Wb + 1:t + 1]
                x = b[t - Wb + 1:t + 1]
                ok = np.isfinite(y).all(0)
                xm = x - x.mean()
                beta = (xm[:, None] * (y - y.mean(0))).sum(0) / (xm @ xm)
                res = y - beta * x[:, None]
                rs = res[-L:].sum(0)
                rv = res.std(0) * np.sqrt(L)
                s[t] = np.where(ok, rs / np.maximum(rv, 1e-12), np.nan)
            s[:, 0] = np.nan  # BTC residual is identically 0
            cache[key] = s
        s = cache[key]
    W = np.zeros_like(c)
    cur = np.zeros(N)
    for t in range(T):
        if t % R == 0:
            ok = np.isfinite(s[t]) & np.isfinite(sig[t]) & (sig[t] > 0)
            cur = np.zeros(N)
            if ok.sum() >= 2 * k + 2:
                idx = np.where(ok)[0]
                order = idx[np.argsort(s[t, idx])]
                lo, hi = order[:k], order[-k:]
                if direction == "rev":
                    lo, hi = hi, lo
                for leg, sgn in ((hi, 1.0), (lo, -1.0)):
                    iv = 1 / sig[t, leg]
                    cur[leg] = sgn * 0.5 * iv / iv.sum()
        W[t] = np.where(np.isfinite(c[t]), cur, 0.0)
    return W


def family_f1():
    subs = [({"L": (3, 7, 14, 30, 60), "R": (1, 3, 7), "k": (3, 5)}, {"score": sc, "direction": dr})
            for sc in ("tot", "resid") for dr in ("mom", "rev")]

    def runner(D, cache, params, fixed, cost=COST):
        W = f1_weights(D, cache, **params, **fixed)
        return run_weights(D, W, cost)
    return subs, runner, "1d"


# ───────────────────────── F2: daily time-series trend, risk parity ─────────────────────────
def f2_weights(D, cache, L, R, signal, mode, tgt=0.8):
    """Per coin: side = sign(L-day return) ("mom") or sign(EMA(L/4) - EMA(L)) ("ema");
    size = tgt / annualised 30d vol / N_eligible (risk parity, capped at 2/N); rebalanced every R days."""
    c = D["c"]
    T, N = c.shape
    sig = cache["vol30"] * np.sqrt(365)
    if signal == "mom":
        s = np.full_like(c, np.nan)
        s[L:] = np.sign(c[L:] / c[:-L] - 1)
    else:
        key = ("ema", L)
        if key not in cache:
            s = np.full_like(c, np.nan)
            for j in range(N):
                ok = np.where(np.isfinite(c[:, j]))[0]
                if len(ok) <= L:
                    continue
                x = c[ok, j]
                e = np.sign(lab.ema(x, max(L // 4, 2)) - lab.ema(x, L))
                e[:L] = np.nan
                s[ok, j] = e
            cache[key] = s
        s = cache[key]
    if mode == "long":
        s = np.maximum(s, 0)
    W = np.zeros_like(c)
    cur = np.zeros(N)
    for t in range(T):
        if t % R == 0:
            ok = np.isfinite(s[t]) & np.isfinite(sig[t]) & (sig[t] > 0)
            n = max(int(ok.sum()), 1)
            cur = np.where(ok, np.nan_to_num(s[t]) * np.minimum(tgt / np.where(ok, sig[t], 1), 2.0) / n, 0.0)
        W[t] = np.where(np.isfinite(c[t]), cur, 0.0)
    return W


def family_f2():
    subs = [({"L": (20, 30, 60, 90, 120), "R": (1, 3, 7)}, {"signal": sg, "mode": md})
            for sg in ("mom", "ema") for md in ("ls", "long")]

    def runner(D, cache, params, fixed, cost=COST):
        return run_weights(D, f2_weights(D, cache, **params, **fixed), cost)
    return subs, runner, "1d"


# ───────────────────────── trade engine (stops at trigger) ─────────────────────────
def per_coin(D, fn, *cols):
    """Apply fn(*1d arrays) on each coin's finite (post-listing) segment; NaN elsewhere."""
    c = D["c"]
    out = np.full_like(c, np.nan)
    for j in range(c.shape[1]):
        ok = np.where(np.isfinite(c[:, j]))[0]
        if len(ok) > 30:
            out[ok, j] = fn(*[D[k][ok, j] for k in cols])
    return out


def cached(D, cache, key, fn, *cols):
    if key not in cache:
        cache[key] = per_coin(D, fn, *cols)
    return cache[key]


def run_trades(D, A, el, es, xl, xs, *, stop_mult, trail, risk=0.01, cap=0.5, heat=0.15, max_bars=0, cost=COST):
    """Per-coin positions, conventions as autopilot_v6_research.run: entry at bar close, weight
    w = min(risk / stop_dist, cap) of equity (constant weight), initial stop stop_mult x ATR (max 25%),
    chandelier trail x ATR (0 = off), stop fills at trigger, exit signal / time stop at close,
    new entries skipped when total open risk would exceed `heat`. Funding paid on held weight."""
    h, l, c, f = D["h"], D["l"], D["c"], D["f"]
    T, N = c.shape
    pos = {}
    rets = np.zeros(T)
    entries = []
    for i in range(1, T):
        r = 0.0
        for j in list(pos):
            p = pos[j]
            side, w, prev = p["side"], p["w"], c[i - 1, j]
            if not np.isfinite(c[i, j]):
                continue
            if (l[i, j] <= p["stop"]) if side > 0 else (h[i, j] >= p["stop"]):
                r += w * (side * (p["stop"] / prev - 1) - cost - side * f[i, j])
                del pos[j]
                continue
            r += w * (side * (c[i, j] / prev - 1) - side * f[i, j])
            if trail:
                p["stop"] = max(p["stop"], h[i, j] - trail * A[i, j]) if side > 0 else min(p["stop"], l[i, j] + trail * A[i, j])
            if (xl[i, j] if side > 0 else xs[i, j]) or (max_bars and i - p["i0"] >= max_bars):
                r -= w * cost
                del pos[j]
        rets[i] = r
        book = sum(p["w"] * max(0.0, p["side"] * (c[i, j] - p["stop"]) / c[i, j]) for j, p in pos.items())
        for j in range(N):
            if j in pos or not np.isfinite(c[i, j]) or not np.isfinite(A[i, j]):
                continue
            want = 1 if el[i, j] else (-1 if es[i, j] else 0)
            if not want:
                continue
            dist = min(stop_mult * A[i, j] / c[i, j], 0.25)
            w = min(risk / dist, cap)
            if book + w * dist > heat:
                continue
            book += w * dist
            pos[j] = {"side": want, "w": w, "stop": c[i, j] * (1 - want * dist), "i0": i}
            entries.append(D["t"][i])
            rets[i] -= w * cost
    return rets, entries


# ───────────────────────── F3: N-day breakout + volume confirmation ─────────────────────────
def f3_signals(D, cache, N, m, sides):
    from numpy.lib.stride_tricks import sliding_window_view as swv

    def prior(x, n, fn):
        out = np.full_like(x, np.nan)
        out[n:] = fn(swv(x[:-1], n), 1)
        return out
    hi = cached(D, cache, ("hi", N), lambda x: prior(x, N, np.max), "h")
    lo = cached(D, cache, ("lo", N), lambda x: prior(x, N, np.min), "l")
    xh = cached(D, cache, ("hi", max(N // 2, 5)), lambda x: prior(x, max(N // 2, 5), np.max), "h")
    xlw = cached(D, cache, ("lo", max(N // 2, 5)), lambda x: prior(x, max(N // 2, 5), np.min), "l")
    va = cached(D, cache, ("vavg", 20), lambda x: prior(x, 20, np.mean), "v")
    c, v = D["c"], D["v"]
    with np.errstate(invalid="ignore"):
        vol_ok = v > m * va
        el = (c > hi) & vol_ok
        es = (c < lo) & vol_ok & (sides == "ls")
        xl, xs = c < xlw, c > xh
    return el, es, xl, xs


def family_f3():
    subs = [({"N": (10, 20, 40, 55), "m": (1.0, 1.5, 2.0), "trail": (2.0, 3.0, 4.0)}, {"sides": sd})
            for sd in ("ls", "long")]

    def runner(D, cache, params, fixed, cost=COST):
        A = cached(D, cache, "atr", lab.atr, "h", "l", "c")
        el, es, xl, xs = f3_signals(D, cache, params["N"], params["m"], fixed["sides"])
        return run_trades(D, A, el, es, xl, xs, stop_mult=2.0, trail=params["trail"], cost=cost)
    return subs, runner, "1d"


# ───────────────────────── F4: 4h mean reversion only when ADX is low ─────────────────────────
def roll_std(x, n=20):
    from numpy.lib.stride_tricks import sliding_window_view as swv
    out = np.full_like(x, np.nan)
    out[n - 1:] = swv(x, n).std(1)
    return out


def family_f4():
    subs = [({"adx_max": (12, 15, 18), "k": (1.5, 2.0, 2.5), "T": (3, 6, 12), "stop": (1.5, 2.5)}, {})]

    def runner(D, cache, params, fixed, cost=COST):
        A = cached(D, cache, "atr", lab.atr, "h", "l", "c")
        X = cached(D, cache, "adx", lab.adx, "h", "l", "c")
        m = cached(D, cache, "sma20", lambda x: lab.sma(x, 20), "c")
        sd = cached(D, cache, "sd20", roll_std, "c")
        c, k = D["c"], params["k"]
        with np.errstate(invalid="ignore"):
            calm = X < params["adx_max"]
            el, es = calm & (c < m - k * sd), calm & (c > m + k * sd)
            xl, xs = c >= m, c <= m
        return run_trades(D, A, el, es, xl, xs, stop_mult=params["stop"], trail=0.0, max_bars=params["T"], cost=cost)
    return subs, runner, "4h"


# ───────────────────────── F5: regime switching (BTC trend strength) ─────────────────────────
def family_f5():
    """Strong regime (BTC daily ADX(14) > thr at the decision close): trend sleeve = F2 TSMOM long/short,
    sign of L-day return, risk parity. Weak regime: mean-reversion sleeve = F1 cross-sectional reversal
    (short top-5 / long bottom-5 by Lmr-day vol-scaled return), market-neutral. Rebalanced every 3 days."""
    subs = [({"thr": (15, 20, 25, 30), "L": (20, 30, 60), "Lmr": (3, 7)}, {})]

    def runner(D, cache, params, fixed, cost=COST):
        if "btc_adx" not in cache:
            cache["btc_adx"] = lab.adx(D["h"][:, 0], D["l"][:, 0], D["c"][:, 0])
        strong = (cache["btc_adx"] > params["thr"])[:, None]
        Wt = f2_weights(D, cache, params["L"], 3, "mom", "ls")
        Wm = f1_weights(D, cache, params["Lmr"], 3, 5, "tot", "rev")
        return run_weights(D, np.where(strong, Wt, Wm), cost)
    return subs, runner, "1d"


# ───────────────────────── F6: betting against beta (Frazzini & Pedersen 2014, JFE) ─────────────────────────
def btc_beta(D, cache, Wb):
    key = ("beta", Wb)
    if key not in cache:
        lr = cache["lr"]
        T, N = lr.shape
        B = np.full((T, N), np.nan)
        for t in range(Wb, T):
            y, x = lr[t - Wb + 1:t + 1], lr[t - Wb + 1:t + 1, 0]
            ok = np.isfinite(y).all(0)
            xm = x - x.mean()
            B[t] = np.where(ok, (xm[:, None] * (y - y.mean(0))).sum(0) / (xm @ xm), np.nan)
        cache[key] = B
    return cache[key]


def rank_book(D, score, sig, k, R, long_low, scale=None):
    """Long the k lowest-score coins / short the k highest (long_low) or mirror; inverse-vol weights
    inside each leg (or 1/beta-scaled legs if `scale` given); 1.0 gross; rebalance every R bars."""
    c = D["c"]
    T, N = c.shape
    W = np.zeros_like(c)
    cur = np.zeros(N)
    for t in range(T):
        if t % R == 0:
            ok = np.isfinite(score[t]) & np.isfinite(sig[t]) & (sig[t] > 0)
            cur = np.zeros(N)
            if ok.sum() >= 2 * k + 2:
                idx = np.where(ok)[0]
                order = idx[np.argsort(score[t, idx])]
                lo, hi = order[:k], order[-k:]
                if not long_low:
                    lo, hi = hi, lo
                if scale is None:
                    for leg, sgn in ((lo, 1.0), (hi, -1.0)):
                        iv = 1 / sig[t, leg]
                        cur[leg] = sgn * 0.5 * iv / iv.sum()
                else:
                    bl, bh = scale[t, lo].mean(), scale[t, hi].mean()
                    if bl > 0.05 and bh > 0.05:
                        cur[lo], cur[hi] = (1 / bl) / k, -(1 / bh) / k
                        cur /= np.abs(cur).sum()
        W[t] = np.where(np.isfinite(c[t]), cur, 0.0)
    return W


def family_f6():
    subs = [({"Wb": (30, 60, 90), "k": (3, 5, 7), "R": (1, 7, 14)}, {})]

    def runner(D, cache, params, fixed, cost=COST):
        B = btc_beta(D, cache, params["Wb"]).copy()
        B[:, 0] = np.nan  # BTC is the market factor itself
        W = rank_book(D, B, cache["vol30"], params["k"], params["R"], True, scale=B)
        return run_weights(D, W, cost)
    return subs, runner, "1d"


# ───────────────────────── F7: MAX effect (Bali, Cakici & Whitelaw 2011, JFE) ─────────────────────────
def family_f7():
    """Lottery-like coins (largest single-day return in the last N days) underperform: long lowest MAX,
    short highest MAX, inverse-vol legs, dollar-neutral."""
    subs = [({"N": (7, 14, 30), "k": (3, 5), "R": (1, 3, 7)}, {})]

    def runner(D, cache, params, fixed, cost=COST):
        from numpy.lib.stride_tricks import sliding_window_view as swv
        key = ("max", params["N"])
        if key not in cache:
            r = np.full_like(D["c"], np.nan)
            r[1:] = D["c"][1:] / D["c"][:-1] - 1
            m = np.full_like(r, np.nan)
            n = params["N"]
            m[n:] = swv(r[1:], n, axis=0).max(-1)[: len(r) - n]
            cache[key] = m
        W = rank_book(D, cache[key], cache["vol30"], params["k"], params["R"], True)
        return run_weights(D, W, cost)
    return subs, runner, "1d"


FAMILIES = {"F1": ("xsec_daily", family_f1), "F2": ("tsmom_daily_risk_parity", family_f2),
            "F3": ("breakout_volume_daily", family_f3), "F4": ("mr_4h_low_adx_timestop", family_f4),
            "F5": ("regime_switch_trend_or_reversal", family_f5), "F6": ("betting_against_beta", family_f6),
            "F7": ("max_effect", family_f7)}


# ───────────────────────── driver ─────────────────────────
def baseline_daily():
    import autopilot_v4_research as v4
    import autopilot_v6_research as v6
    t4, ind = v4.build(4)
    v6.prep(ind)
    rets, _ = v6.run(t4, ind)
    return to_daily(t4, rets)


def corr(a, b, test_only=False):
    ks = sorted(set(a) & set(b))
    if test_only:
        ks = [k for k in ks if k >= SPLIT_MS // DAY]
    x, y = np.array([a[k] for k in ks]), np.array([b[k] for k in ks])
    return round(float(np.corrcoef(x, y)[0, 1]), 3)


def fmt(s):
    return f"{s['ret']:+.1f}%/DD{s['dd']:.1f}"


def search(fam_id, data_tf, base_d):
    name, maker = FAMILIES[fam_id]
    subs, runner, tf = maker()
    D, cache = data_tf[tf]
    key = lambda r: r["train"]["calmar"] if r["train_trades"] >= 100 else -9 + r["train"]["calmar"] / 1e3
    rows, n_cfg = [], 0
    t0 = time.time()
    for si, (axes, fixed) in enumerate(subs):
        for vals in itertools.product(*axes.values()):
            params = dict(zip(axes, vals))
            bar, ent = runner(D, cache, params, fixed)
            s, _ = summarize(D["t"], bar, ent)
            n_cfg += 1
            rows.append({"sub": si, "params": params, "fixed": fixed, "train": s["train"],
                         "train_trades": s["train_trades"]})
    rows.sort(key=key, reverse=True)
    print(f"\n[{fam_id} {name}] {n_cfg} configs in {time.time() - t0:.0f}s; top 5 by TRAIN ret/DD (>=100 trades):")
    for r in rows[:5]:
        print(f"   {r['fixed']} {r['params']} | TRAIN {fmt(r['train'])} c{r['train']['calmar']:.2f} n{r['train_trades']}")
    best = rows[0]
    axes, fixed = subs[best["sub"]]
    nbrs = []
    for ax, vals in axes.items():
        j = vals.index(best["params"][ax])
        for jj in (j - 1, j + 1):
            if 0 <= jj < len(vals):
                p = {**best["params"], ax: vals[jj]}
                hit = next(x for x in rows if x["sub"] == best["sub"] and x["params"] == p)
                nbrs.append({"params": p, "train": hit["train"], "train_trades": hit["train_trades"]})
    bar, ent = runner(D, cache, best["params"], fixed)
    s, d = summarize(D["t"], bar, ent)
    bar2, ent2 = runner(D, cache, best["params"], fixed, cost=2 * COST)
    s2, _ = summarize(D["t"], bar2, ent2)
    nb_ok = sum(1 for x in nbrs if x["train"]["ret"] > 0)
    checks = {
        "test_ret_gt_0": s["test"]["ret"] > 0,
        "test_ret_dd_ge_1.5": s["test"]["calmar"] >= 1.5,
        "all_years_positive": all(s["years"][y]["ret"] > 0 for y in YEARS),
        "test_positive_2x_cost": s2["test"]["ret"] > 0,
        "neighbours_75pct_train_profitable": bool(nbrs) and nb_ok / len(nbrs) >= 0.75,
    }
    res = {"family": name, "n_configs": n_cfg, "best": {"params": best["params"], "fixed": fixed},
           "train": s["train"], "test": s["test"], "years": s["years"], "train_trades": s["train_trades"],
           "test_trades": s["test_trades"], "cost2x": {"train": s2["train"], "test": s2["test"]},
           "neighbours": nbrs, "neighbours_train_profitable": f"{nb_ok}/{len(nbrs)}",
           "corr_autopilot_v2_full": corr(d, base_d), "corr_autopilot_v2_test": corr(d, base_d, True),
           "checks": checks, "PASS": all(checks.values()), "grid_train_only": rows,
           "run_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
    print(f"=== {fam_id} TRAIN-best {fixed} {best['params']}")
    print(f"   TRAIN {fmt(s['train'])} c{s['train']['calmar']} n{s['train_trades']} | TEST {fmt(s['test'])} "
          f"c{s['test']['calmar']} n{s['test_trades']}")
    print("   years " + " ".join(f"{y}:{fmt(s['years'][y])}" for y in YEARS))
    print(f"   2x cost TRAIN {fmt(s2['train'])} TEST {fmt(s2['test'])}")
    print(f"   neighbours TRAIN-profitable {nb_ok}/{len(nbrs)}: "
          + "; ".join(f"{x['params']} {fmt(x['train'])}" for x in nbrs))
    print(f"   corr with AutoPilot v2 daily: full {res['corr_autopilot_v2_full']} TEST {res['corr_autopilot_v2_test']}")
    print(f"   checks {checks} -> {'PASS' if res['PASS'] else 'FAIL'}")
    return res


def f6_diagnostics(data_tf, store, X_fund_ok):
    """POST-HOC robustness checks of the F6 TRAIN-best (Wb=30, k=3, R=1). Informational only: nothing here
    is used to choose parameters."""
    D, cache = data_tf["1d"]
    p = store["families"]["F6"]["best"]["params"]
    out = {}

    def weights(Wb, k, R, drop=()):
        B = btc_beta(D, cache, Wb).copy()
        B[:, 0] = np.nan
        for j in drop:
            B[:, j] = np.nan
        return rank_book(D, B, cache["vol30"], k, R, True, scale=B)

    def show(label, bar, ent):
        s, d = summarize(D["t"], bar, ent)
        out[label] = {"train": s["train"], "test": s["test"], "years": s["years"]}
        print(f"   {label:42s} TRAIN {fmt(s['train'])} TEST {fmt(s['test'])} c{s['test']['calmar']} | "
              + " ".join(f"{y}:{s['years'][y]['ret']:+.1f}" for y in YEARS))
        return d

    print("\n=== F6 post-hoc diagnostics (NOT used for selection) ===")
    W = weights(**p)
    d0 = show("as selected", *run_weights(D, W))
    Wd = np.vstack([np.zeros((1, W.shape[1])), W[:-1]])
    show("execution delayed 1 day", *run_weights(D, Wd))
    show("3x cost", *run_weights(D, W, 3 * COST))
    nofund = [j for j, ok in enumerate(X_fund_ok) if not ok]
    show("ARB+1000PEPE excluded", *run_weights(D, weights(**p, drop=nofund)))
    D0 = {**D, "f": D["f"].copy()}
    D0["f"][:, nofund] = 0.0
    show("ARB+1000PEPE funding = 0", *run_weights(D0, W))
    D1 = {**D, "f": np.zeros_like(D["f"])}
    show("no funding at all", *run_weights(D1, W))
    show("long leg only", *run_weights(D, np.maximum(W, 0)))
    show("short leg only", *run_weights(D, np.minimum(W, 0)))
    # whole-grid TEST distribution (shows whether the family, not just one config, holds up)
    tests = []
    for Wb, k, R in itertools.product((30, 60, 90), (3, 5, 7), (1, 7, 14)):
        s, _ = summarize(D["t"], *run_weights(D, weights(Wb, k, R)))
        tests.append({"Wb": Wb, "k": k, "R": R, "train": s["train"], "test": s["test"],
                      "years_all_pos": all(s["years"][y]["ret"] > 0 for y in YEARS)})
    pos = sum(1 for x in tests if x["test"]["ret"] > 0)
    print(f"   whole grid: TEST profitable {pos}/{len(tests)}, all years positive "
          f"{sum(x['years_all_pos'] for x in tests)}/{len(tests)}, TEST ret/DD>=1.5 "
          f"{sum(x['test']['calmar'] >= 1.5 for x in tests)}/{len(tests)}")
    for x in tests:
        print(f"     Wb{x['Wb']:3d} k{x['k']} R{x['R']:2d} TRAIN {fmt(x['train'])} TEST {fmt(x['test'])}")
    out["grid_test_posthoc"] = tests
    ks = sorted(d0)
    months = {}
    for k_ in ks:
        m = datetime.fromtimestamp(k_ * 86400, timezone.utc).strftime("%Y-%m")
        months[m] = (1 + months.get(m, 0.0)) * (1 + d0[k_]) - 1
    te_m = {m: v for m, v in months.items() if m >= "2025-07"}
    print(f"   TEST months positive {sum(v > 0 for v in te_m.values())}/{len(te_m)}: "
          + " ".join(f"{m[2:]}:{v * 100:+.0f}" for m, v in te_m.items()))
    out["months"] = {m: round(v * 100, 2) for m, v in months.items()}
    store["F6_posthoc_diagnostics"] = out


def main():
    if sys.argv[1:] == ["F6diag"]:
        grid, X, fund_ok = load_universe()
        t, D = resample(grid, X, 24)
        D["t"] = t
        v, lr = vol(D)
        store = json.loads(OUT.read_text())
        f6_diagnostics({"1d": (D, {"vol30": v, "lr": lr})}, store, fund_ok)
        OUT.write_text(json.dumps(store, indent=1, default=str), encoding="utf-8")
        return
    fams = sys.argv[1:] or list(FAMILIES)
    grid, X, fund_ok = load_universe()
    print("no funding file (median proxy):", [s for s, ok in zip(SYMS, fund_ok) if not ok])
    data_tf = {}
    for tf, hrs in (("1d", 24), ("4h", 4)):
        t, D = resample(grid, X, hrs)
        D["t"] = t
        v, lr = vol(D) if tf == "1d" else (None, None)
        data_tf[tf] = (D, {"vol30": v, "lr": lr})
    base_d = baseline_daily()
    ks = sorted(base_d)
    print("AutoPilot v2 baseline TEST", fmt(stats([base_d[k] for k in ks if k >= SPLIT_MS // DAY])))
    store = json.loads(OUT.read_text()) if OUT.exists() else {"families": {}}
    for f in fams:
        store["families"][f] = search(f, data_tf, base_d)
        OUT.write_text(json.dumps(store, indent=1, default=str), encoding="utf-8")
    print("Saved", OUT)


if __name__ == "__main__":
    main()
