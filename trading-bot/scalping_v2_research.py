#!/usr/bin/env python3
"""Scalping research v2 — research only, no orders, no keys, no server.

Round 1 diagnosis: gross reversal edges exist on 1m but are smaller than the
0.16 %/round-trip taker cost, so nothing survived after fees. This round attacks
that gap with five levers, each a "family" in the report:

  L1 MAKER     post-only limit entry k*ATR beyond the trigger (dip below / spike
               above), maker fee 0.02 %/side, fill only if price trades THROUGH
               the limit by >= 1 tick within N minutes, else cancel; maker TP
               limit, taker SL. Reports fill rate + adverse selection.
  L2 HOLD      same reversal on 15m bars, TP 1-3*ATR(15m), holds 1-4 h, so the
               per-trade edge is many times the ~0.1-0.16 % cost.
  L3 REGIME    15m reversal gated by 1h/4h trend (dip-buys only in up-trend,
               spike-shorts only in down-trend) and/or a realized-vol bucket
               chosen on TRAIN.
  L4 USER      reconstruct the user's own short-hold Quick trades, extract entry
               conditions, encode the WINNING pattern as an explicit rule with a
               hard % stop and a pump filter, backtest on all coins/days.
  L5 COMBINE   the best <=3 settings from L1-L4.

Data   : public Binance USD-M 1m klines (data.binance.vision) cached under
         data/live/klines/ (gitignored); daily 1d for the auto universe; real
         funding where available (strategy_lab.load_funding) else assumption.
Splits : majors from 2026-03-01, everything else from 2026-06-01, all to
         2026-12-15. Chronological TRAIN ..2026-08-31 / VAL 2026-09..10 /
         TEST 2026-11-01..2026-12-15. Params chosen on TRAIN, finalists ranked
         on VALIDATION, TEST evaluated once.
Costs  : taker 0.05 %/side + slippage 0.03 %/side (sensitivity 0.05 %); maker
         0.02 %/side; funding real-where-available else -0.01 %/crossing.

Run    : nice python3 scalping_v2_research.py   [--quick]
Output : reports/scalping_v2_research.json, reports/scalping_v2_research.md
"""
import json
import math
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import scalping_research as sr
import strategy_lab as lab

ROOT = Path(__file__).resolve().parent
OUT_JSON = ROOT / "reports" / "scalping_v2_research.json"
OUT_MD = ROOT / "reports" / "scalping_v2_research.md"
DUMP = ROOT / "data" / "live" / "trades_dump.json"
DAY = sr.DAY
MIN = sr.MIN
QUICK = "--quick" in sys.argv

# ── split / universe config (override sr globals so its loaders + risk tables use our dates) ──
START_MAJ = date(2026, 3, 1)
START_ALT = date(2026, 6, 1)
END = date(2026, 12, 15)
TRAIN_END = date(2026, 8, 31)
VAL_END = date(2026, 10, 31)
MAJORS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT", "BNBUSDT", "XRPUSDT"]
USER_COINS = sr.FIXED_USER            # 10 coins the user actually traded
AUTO_N = 8
AUTO_FLOOR = 30e6
TAKER, MAKER, SLIP, SLIP_HI, FUND = sr.TAKER, sr.MAKER, sr.SLIP, sr.SLIP_HI, sr.FUND
SLOTS, MAX_PER_DAY, MM = sr.SLOTS, sr.MAX_PER_DAY, sr.MM
VAL_MONTH0 = "2026-09"
SEED = 7

sr.START = START_MAJ
sr.END = END
sr.TRAIN_END = TRAIN_END
sr.VAL_END = VAL_END
sr.T_START = sr.ts(START_MAJ)
sr.T_TRAIN_END = sr.ts(TRAIN_END) + DAY
sr.T_VAL_END = sr.ts(VAL_END) + DAY
sr.T_END = sr.ts(END) + DAY
T_START, T_TRAIN_END, T_VAL_END, T_END = sr.T_START, sr.T_TRAIN_END, sr.T_VAL_END, sr.T_END

shift, roll_mean, roll_max, roll_min = sr.shift, sr.roll_mean, sr.roll_max, sr.roll_min

# Guard sr's bootstrap against empty/fractional-to-zero sample sizes (short splits).
_orig_rpt = sr.ruin_prob_trades


def _safe_ruin_prob_trades(rr, n_per_month, *a, **k):
    if rr is None or len(rr) == 0 or int(n_per_month) < 1:
        return 0.0
    return _orig_rpt(rr, n_per_month, *a, **k)


sr.ruin_prob_trades = _safe_ruin_prob_trades


# ───────────────────────────── bar container ─────────────────────────────

def resample(a1m, mult):
    """1m [t,o,h,l,c,v,tb] -> mult-minute bars aligned to epoch."""
    if mult == 1:
        return a1m
    step = mult * MIN
    g = (a1m[:, 0] // step).astype(np.int64)
    df = pd.DataFrame({"g": g, "o": a1m[:, 1], "h": a1m[:, 2], "l": a1m[:, 3],
                       "c": a1m[:, 4], "v": a1m[:, 5], "tb": a1m[:, 6]})
    agg = df.groupby("g").agg(o=("o", "first"), h=("h", "max"), l=("l", "min"),
                              c=("c", "last"), v=("v", "sum"), tb=("tb", "sum"))
    t = agg.index.values.astype(np.int64) * step
    return np.column_stack([t, agg.o, agg.h, agg.l, agg.c, agg.v, agg.tb])


class Bars:
    """OHLCV bars at a given timeframe with reversal features + ATR units."""

    def __init__(self, sym, a, mask, tf_min, fund=None):
        self.sym = sym
        self.tf = tf_min
        self.t = a[:, 0].astype(np.int64)
        self.o, self.h, self.l, self.c, self.v, self.tb = (a[:, i].copy() for i in range(1, 7))
        n = len(self.t)
        nxt_ok = np.zeros(n, bool)
        nxt_ok[:-1] = (self.t[1:] - self.t[:-1]) == tf_min * MIN
        self.mask = mask.copy() & nxt_ok
        pc = shift(self.c, 1)
        tr = np.fmax(self.h, pc) - np.fmin(self.l, pc)
        tr[0] = self.h[0] - self.l[0]
        atr_n = 60 if tf_min == 1 else 14
        self.atrp = roll_mean(tr, atr_n) / self.c                      # per-bar ATR / price
        self.U = self.atrp * (math.sqrt(15) if tf_min == 1 else 1.0)   # exit unit
        vwin = 120 if tf_min == 1 else 20
        self.vavg = shift(roll_mean(self.v, vwin), 1)
        rng = np.where(self.h > self.l, self.h - self.l, 1.0)
        self.body_pos = np.clip((self.c - self.l) / rng, 0, 1)
        self.green = self.c > self.o
        self.red = self.c < self.o
        self.rev_bull = self.green & (self.c > shift(self.h, 1))
        self.rev_bear = self.red & (self.c < shift(self.l, 1))
        lb = max(1, 1440 // tf_min)
        self.pre24 = self.c / shift(self.c, lb) - 1
        e1 = 60 // tf_min
        e4 = 240 // tf_min
        self.ema1h = pd.Series(self.c).ewm(span=max(2, e1), adjust=False).mean().values
        self.ema4h = pd.Series(self.c).ewm(span=max(2, e4), adjust=False).mean().values
        self.up1h = (self.c > self.ema1h) & (self.ema1h > shift(self.ema1h, e1))
        self.dn1h = (self.c < self.ema1h) & (self.ema1h < shift(self.ema1h, e1))
        # prevailing trend from a slow (~48h) EMA whose slope a short dip/spike cannot flip,
        # so "dip-buy only when the trend is up" is a real, non-contradictory filter
        e_slow = max(2, 2880 // tf_min)
        self.ema_slow = pd.Series(self.c).ewm(span=e_slow, adjust=False).mean().values
        self.trend_up = self.ema_slow > shift(self.ema_slow, e4)
        self.trend_dn = self.ema_slow < shift(self.ema_slow, e4)
        u = np.unique(np.round(self.c[-20000:], 10))
        dif = np.diff(u)
        self.tick = float(dif[dif > 0].min()) if len(dif) and (dif > 0).any() else 0.0
        self.day = self.t // DAY
        self.fund = fund   # (times, rates) or None


# ───────────────────────────── signals ─────────────────────────────

def reversal(B, j, m, volx=0.0, body=0.6):
    """Dip-buy / spike-short: |move over j bars| >= m*ATR*sqrt(j) then reversal candle."""
    ret = B.c / shift(B.c, j) - 1
    thr = m * B.atrp * math.sqrt(j)
    prev = shift(ret, 1)
    if volx > 0:
        spike = roll_max(B.v, j + 1) >= volx * shift(B.vavg, j)
    else:
        spike = np.ones(len(B.t), bool)
    L = (prev <= -thr) & B.green & (B.body_pos >= body) & spike
    S = (prev >= thr) & B.red & (B.body_pos <= 1 - body) & spike
    return L, S


def apply_regime(B, L, S, trend=False, vol_bucket=None):
    if trend:
        L = L & B.trend_up
        S = S & B.trend_dn
    if vol_bucket is not None:
        lo, hi = vol_bucket
        inb = (B.atrp >= lo) & (B.atrp < hi)
        L = L & inb
        S = S & inb
    return L, S


def apply_pump(B, L, S, pump):
    """Skip shorts after >= pump 24h unless 15m bearish reversal; mirror for longs."""
    if pump is None:
        return L, S
    S = S & ~((B.pre24 >= pump) & ~B.rev_bear)
    L = L & ~((B.pre24 <= -pump) & ~B.rev_bull)
    return L, S


# ───────────────────────────── simulator ─────────────────────────────

def sim(B, L, S, entry="taker", k_entry=0.0, nfill=5, tp_u=1.0, sl_u=1.0, T=30,
        tp_maker=False, sl_pct=None, tp_pct=None):
    """Vectorised exits + sequential one-position-per-coin filter.
    Returns (trades_dict | None, fill_info_dict). All returns are on notional (1x)."""
    n = len(B.t)
    good = B.mask & np.isfinite(B.U) & np.isfinite(B.atrp)
    sigL = np.where(L & good)[0]
    sigS = np.where(S & good)[0]
    idx = np.concatenate([sigL, sigS])
    side = np.concatenate([np.ones(len(sigL)), -np.ones(len(sigS))])
    fillinfo = dict(n_sig=0, n_fill=0, fwd_fill=0.0, fwd_unfill=0.0)
    if not len(idx):
        return None, fillinfo
    o = np.argsort(idx, kind="stable")
    idx, side = idx[o], side[o]
    dup = np.zeros(len(idx), bool)
    dup[1:] = idx[1:] == idx[:-1]
    dup[:-1] |= idx[:-1] == idx[1:]
    idx, side = idx[~dup], side[~dup]
    fillinfo["n_sig"] = int(len(idx))

    ref = B.c[idx]
    af = B.atrp[idx]
    if entry == "maker":
        W = nfill
        base = idx + 1
        ar = np.arange(W)
        J = np.clip(base[:, None] + ar[None, :], 0, n - 1)
        valid = (base[:, None] + ar[None, :]) < n
        lim = ref * (1 - side * k_entry * af)
        lw, hw = B.l[J], B.h[J]
        hit = np.where((side > 0)[:, None], lw <= (lim[:, None] - B.tick),
                       hw >= (lim[:, None] + B.tick)) & valid
        first = np.where(hit.any(1), hit.argmax(1), -1)
        filled = first >= 0
        fbar = np.where(filled, base + np.clip(first, 0, None), base)
        ent = lim.copy()
    else:
        filled = (idx + 1) < n
        fbar = np.clip(idx + 1, 0, n - 1)
        ent = B.o[fbar]

    # forward favorable excursion over T (adverse-selection diagnostic)
    fend = np.clip(idx + T, 0, n - 1)
    fwd = side * (B.c[fend] / ref - 1)
    fillinfo["n_fill"] = int(filled.sum())
    fillinfo["fwd_fill"] = float(np.nanmean(fwd[filled]) * 100) if filled.any() else 0.0
    fillinfo["fwd_unfill"] = float(np.nanmean(fwd[~filled]) * 100) if (~filled).any() else 0.0

    fi = np.where(filled)[0]
    if not len(fi):
        return None, fillinfo
    idx_f, side_f, e, En = idx[fi], side[fi], fbar[fi], ent[fi]
    U = B.U[idx_f]
    tpr = (tp_pct if tp_pct is not None else tp_u * U)
    slr = (sl_pct if sl_pct is not None else sl_u * U)
    tpr = np.broadcast_to(tpr, (len(fi),)).astype(float)
    slr = np.broadcast_to(slr, (len(fi),)).astype(float)
    J = np.clip(e[:, None] + np.arange(T)[None, :], 0, n - 1)
    sd = side_f[:, None]
    base = En[:, None]
    H, Lo, O, C = B.h[J], B.l[J], B.o[J], B.c[J]
    fav = np.where(sd > 0, H / base - 1, 1 - Lo / base)
    adv = np.where(sd > 0, 1 - Lo / base, H / base - 1)
    cls = np.where(sd > 0, C / base - 1, 1 - C / base)
    tick_r = B.tick / En
    tp_need = tpr + (tick_r if tp_maker else 0.0)
    hit_tp = fav >= tp_need[:, None]
    hit_sl = adv >= slr[:, None]
    BIG = T + 5
    ftp = np.where(hit_tp.any(1), hit_tp.argmax(1), BIG)
    fsl = np.where(hit_sl.any(1), hit_sl.argmax(1), BIG)
    is_sl = (fsl <= ftp) & (fsl < BIG)
    is_tp = (~is_sl) & (ftp < BIG)
    jj = np.where(is_sl, fsl, np.where(is_tp, ftp, T - 1))
    r = np.arange(len(fi))
    opn = np.where(sd > 0, O / base - 1, 1 - O / base)[r, jj]
    g_sl = np.minimum(-slr, opn)
    gross = np.where(is_sl, g_sl, np.where(is_tp, tpr, cls[r, T - 1]))
    etype = np.where(is_sl, 1, np.where(is_tp, 2, 0))
    mae = np.maximum.accumulate(adv, axis=1)[r, jj]
    xbar = J[r, jj]

    # sequential: one position per coin, day cap
    keep = np.zeros(len(fi), bool)
    busy, day_cnt = -1, defaultdict(int)
    for q in range(len(fi)):
        i = e[q]
        if i < busy:
            continue
        dk = B.day[idx_f[q]]
        if day_cnt[dk] >= MAX_PER_DAY:
            continue
        keep[q] = True
        day_cnt[dk] += 1
        busy = xbar[q]
    q = keep
    nkeep = int(q.sum())
    if not nkeep:
        return None, fillinfo
    t_in = B.t[e[q]]
    t_out = B.t[xbar[q]] + B.tf * MIN
    ein_taker = np.full(nkeep, entry != "maker")
    eout_taker = ~(tp_maker & (etype[q] == 2))
    nfund, fcost = funding_cost(B, t_in, t_out, side_f[q])
    return dict(sym=np.array([B.sym] * nkeep), side=side_f[q], t_in=t_in, t_out=t_out,
                gross=gross[q], etype=etype[q], mae=mae[q], nfund=nfund, fcost=fcost,
                ein_taker=ein_taker, eout_taker=eout_taker), fillinfo


def funding_cost(B, t_in, t_out, side):
    """Signed funding paid over the hold. Real rates if cached for the symbol, else assumption."""
    ncross = (t_out // 28_800_000) - (t_in // 28_800_000)
    if B.fund is None or not len(B.fund[0]):
        return ncross, FUND * ncross * np.ones(len(t_in))  # assumption: adverse, magnitude FUND
    ft, fr = B.fund
    cost = np.zeros(len(t_in))
    for i in range(len(t_in)):
        lo, hi = t_in[i], t_out[i]
        sel = (ft > lo) & (ft <= hi)
        if sel.any():
            cost[i] = side[i] * fr[sel].sum()   # long pays positive funding
    return ncross, cost


def netf(tr, slip=SLIP):
    cin = np.where(tr["ein_taker"], TAKER + slip, MAKER)
    cout = np.where(tr["eout_taker"], TAKER + slip, MAKER)
    return tr["gross"] - cin - cout - tr["fcost"]


def merge_portfolio(parts):
    parts = [p for p in parts if p is not None and len(p["t_in"])]
    if not parts:
        return None
    m = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    o = np.argsort(m["t_in"], kind="stable")
    m = {k: v[o] for k, v in m.items()}
    keep = np.zeros(len(o), bool)
    open_out = []
    for q in range(len(o)):
        ti = m["t_in"][q]
        open_out = [x for x in open_out if x > ti]
        if len(open_out) < SLOTS:
            keep[q] = True
            open_out.append(m["t_out"][q])
    return {k: v[keep] for k, v in m.items()}


# ───────────────────────────── evaluation ─────────────────────────────

def split_mask(tr, which):
    return sr.split_mask(tr, which)


def pstats(net):
    return sr.pstats(net)


def daily_series(tr, net, which):
    m = split_mask(tr, which)
    if not m.sum():
        return dict(n_days=0, pct_positive=None, worst=None, best=None, series=[])
    day = pd.to_datetime(tr["t_out"][m], unit="ms", utc=True).floor("D")
    s = pd.Series(net[m] / SLOTS * 100).groupby(day.values).sum()
    vals = s.values
    return dict(n_days=int(len(vals)), pct_positive=round(float((vals > 0).mean()) * 100, 1),
                worst=round(float(vals.min()), 3), best=round(float(vals.max()), 3),
                series=[[str(pd.Timestamp(d).date()), round(float(v), 4)] for d, v in s.items()])


def monthly_1x(tr, net):
    mo = pd.to_datetime(tr["t_out"], unit="ms", utc=True).strftime("%Y-%m")
    s = pd.Series(net / SLOTS * 100).groupby(mo.values).sum()
    return {k: round(v, 2) for k, v in s.items()}


def evaluate(tr, fillinfo=None):
    """Full metric bundle for a chosen config's merged portfolio trades."""
    net = netf(tr, SLIP)
    net_hi = netf(tr, SLIP_HI)
    out = dict(stats={w: pstats(net[split_mask(tr, w)]) for w in ("train", "val", "test")},
               stats_slip05={w: pstats(net_hi[split_mask(tr, w)]) for w in ("train", "val", "test")},
               gross={w: (round(float(tr["gross"][split_mask(tr, w)].mean()) * 100, 4)
                          if split_mask(tr, w).sum() else None) for w in ("train", "val", "test")},
               monthly=monthly_1x(tr, net),
               daily={w: daily_series(tr, net, w) for w in ("train", "val", "test")},
               leverage={w: sr.leverage_table(tr, net, w) for w in ("val", "test")},
               exits={})
    mt = split_mask(tr, "test")
    if mt.sum():
        et = tr["etype"][mt]
        out["exits"] = dict(time=int((et == 0).sum()), stop=int((et == 1).sum()), tp=int((et == 2).sum()),
                            long=int((tr["side"][mt] > 0).sum()), short=int((tr["side"][mt] < 0).sum()))
        g = tr["gross"][mt] - tr["fcost"][mt]
        out["breakeven_per_side_test"] = round(float(g.mean()) / 2 * 100, 4)
    if fillinfo:
        out["fill"] = fillinfo
    return out


def neighbour_frac(runner, base_params, grid, builder):
    """Fraction of one-step grid neighbours that are TRAIN-profitable (mean net>0, n>=50)."""
    rows, keys = [], list(grid)
    for k in keys:
        vals = grid[k]
        if base_params[k] not in vals:
            continue
        i = vals.index(base_params[k])
        for jj in (i - 1, i + 1):
            if 0 <= jj < len(vals):
                p = dict(base_params)
                p[k] = vals[jj]
                rows.append(p)
    ok = 0
    for p in rows:
        tr = builder(p)
        if tr is None:
            continue
        net = netf(tr, SLIP)
        m = split_mask(tr, "train")
        if m.sum() >= 50 and net[m].mean() > 0:
            ok += 1
    return round(ok / len(rows), 3) if rows else 0.0, len(rows)


def gate(ev, neigh_frac, is_maker=False, tr=None):
    te = ev["stats"]["test"]
    g = {}
    g["test_net_pf_n"] = bool(te.get("n", 0) >= 200 and te.get("mean_pct", -1) > 0 and (te.get("pf") or 0) >= 1.3)
    vt = {k: v for k, v in ev["monthly"].items() if k >= VAL_MONTH0}
    g["months_vt_positive"] = bool(vt) and all(v > 0 for v in vt.values())
    g["neighbours_70"] = neigh_frac >= 0.7
    g["profitable_slip05"] = bool(ev["stats_slip05"]["test"].get("n", 0) and ev["stats_slip05"]["test"]["mean_pct"] > 0)
    # maker: still profitable at 30% lower fill rate (drop 30% of filled trades at random)
    if is_maker and tr is not None:
        rng = np.random.default_rng(SEED)
        net = netf(tr, SLIP)
        m = split_mask(tr, "test")
        idx = np.where(m)[0]
        keep = rng.random(len(idx)) >= 0.30
        sub = net[idx][keep]
        g["profitable_fill_minus30"] = bool(len(sub) and sub.mean() > 0)
    else:
        g["profitable_fill_minus30"] = True
    lt = sr.lev_to_target(ev["leverage"].get("test", []))
    g["lev_target_row_test"] = lt
    g["target_risk_ok"] = bool(lt and lt["maxdd_pct"] < 35 and lt["n_liq"] == 0
                               and lt["p_half_day_boot"] < 0.05 and lt["p_half_trade_boot"] < 0.05)
    g["pass"] = all(g[k] for k in ("test_net_pf_n", "months_vt_positive", "neighbours_70",
                                   "profitable_slip05", "profitable_fill_minus30"))
    bv = sr.best_realistic(ev["leverage"].get("val", []))
    g["best_realistic_lev_from_val"] = bv["lev"] if bv else None
    g["best_realistic_test_at_val_lev"] = next((r for r in ev["leverage"].get("test", [])
                                                 if bv and r["lev"] == bv["lev"]), None)
    g["best_realistic_test_hindsight"] = sr.best_realistic(ev["leverage"].get("test", []))
    return g


def score_train(st):
    if st.get("n", 0) < 100:
        return -1e9
    return st.get("t_stat", -1e9)


# ───────────────────────────── universes / data ─────────────────────────────

def load_funding_safe(sym):
    try:
        a = lab.load_funding(sym, offline=True)
        if len(a):
            return (a[:, 0].astype(np.int64), a[:, 1].astype(float))
    except Exception:
        pass
    return None


def load_fixed_from(sym, start):
    """Full-period 1m for one coin from `start` (reuses sr.load_fixed window = sr.T_START..T_END)."""
    saved = sr.T_START
    sr.T_START = sr.ts(start)
    try:
        a = sr.load_fixed(sym)
    finally:
        sr.T_START = saved
    return a


def build_universe_fixed(log):
    """USER14 = user coins (from 2026-06) + majors (from 2026-03), 1m + 15m Bars."""
    coins1, coins15 = {}, {}
    cov = {}
    want = USER_COINS + [m for m in MAJORS if m not in USER_COINS]
    if QUICK:
        want = ["BTCUSDT", "XRPUSDT", "ONEUSDT", "SOLUSDT"]
    for s in want:
        start = START_MAJ if s in MAJORS else START_ALT
        a = load_fixed_from(s, start)
        if len(a) < 1440 * 20:
            log(f"  {s}: only {len(a)} bars -> skip")
            continue
        fund = load_funding_safe(s)
        m1 = np.ones(len(a), bool)
        coins1[s] = Bars(s, a, m1, 1, fund)
        a15 = resample(a, 15)
        coins15[s] = Bars(s, a15, np.ones(len(a15), bool), 15, fund)
        cov[s] = round(len(a) / 1440, 1)
        log(f"  {s}: {len(a)} 1m bars ({cov[s]}d) from {datetime.fromtimestamp(a[0,0]/1000,timezone.utc).date()} tick~{coins1[s].tick:g}")
    return coins1, coins15, cov


def build_universe_auto(log):
    """AUTO = per-day top-N USDT perps by trailing-7d mean quote volume (crypto-only,
    weekend/weekday volume ratio > 0.4), known as of D-1. Union loaded full-period 1m."""
    stats = sr.daily_stats()
    rows = []
    for s, a in stats.items():
        for r in a:
            rows.append((int(r[0]), s, r[6]))
    df = pd.DataFrame(rows, columns=["t", "s", "qv"]).sort_values(["s", "t"])
    df["we"] = pd.to_datetime(df.t, unit="ms", utc=True).dt.dayofweek >= 5
    ratio = df.groupby(["s", "we"]).qv.mean().unstack()
    crypto = set(ratio.index[(ratio.get(True, 0) / ratio.get(False, 1)).fillna(0) > 0.4])
    excl = {"USDCUSDT", "FDUSDUSDT", "BTCDOMUSDT", "USDTUSDT"}
    crypto -= excl
    df = df[df.s.isin(crypto)].copy()
    df["tv"] = df.groupby("s").qv.transform(lambda x: x.rolling(7, min_periods=3).mean())
    # top-N by trailing volume as of D-1, for each trading day D
    sel = defaultdict(list)
    union = set()
    d = START_ALT
    while d <= END:
        prev = sr.ts(d) - DAY
        x = df[(df.t == prev) & (df.tv >= AUTO_FLOOR)].sort_values("tv", ascending=False).head(AUTO_N)
        for s in x.s:
            sel[d].append(s)
            union.add(s)
        d += timedelta(days=1)
    if QUICK:
        union = set(list(union)[:6])
    log(f"  auto: {len(union)} distinct coins over {sum(1 for v in sel.values() if v)} days")
    coins1, coins15 = {}, {}
    sel_days = defaultdict(set)
    for d, lst in sel.items():
        for s in lst:
            sel_days[s].add(sr.ts(d))
    for s in sorted(union):
        start = START_MAJ if s in MAJORS else START_ALT
        a = load_fixed_from(s, start)
        if len(a) < 1440 * 20:
            continue
        days = np.array(sorted(sel_days[s]))
        dayk = (a[:, 0] // DAY * DAY).astype(np.int64)
        hour = ((a[:, 0] % DAY) // 3_600_000).astype(int)
        m1 = np.isin(dayk, days) & (hour < 23)
        if m1.sum() < 500:
            continue
        fund = load_funding_safe(s)
        coins1[s] = Bars(s, a, m1, 1, fund)
        a15 = resample(a, 15)
        d15 = (a15[:, 0] // DAY * DAY).astype(np.int64)
        h15 = ((a15[:, 0] % DAY) // 3_600_000).astype(int)
        coins15[s] = Bars(s, a15, np.isin(d15, days) & (h15 < 23), 15, fund)
    log(f"  auto: loaded {len(coins1)} coins with tradable bars")
    return coins1, coins15


# ───────────────────────────── user-pattern reconstruction (for L4) ─────────────────────────────

def reconstruct_user(log):
    """Reconstruct the user's short-hold Quick trades and summarise entry conditions."""
    import trade_review_research as trv
    D = json.loads(DUMP.read_text())
    trades, _, _, _ = trv.rebuild(D["fills"], D["income"])
    idx = trv.entry_index(trades)
    off, _ = trv.best_offset(D["notes"], idx)
    trv.attribute(trades, D["notes"], off)
    need = defaultdict(set)
    for t in trades:
        if "_" in t["symbol"]:
            continue
        need[t["symbol"]] |= trv.days_between(t["open_ms"] - 3 * 86_400_000, t["close_ms"] + 86_400_000)
    KL = {s: trv.load_1m(s, ds) for s, ds in need.items()}
    trv.enrich_with_candles(trades, KL)
    quick = [t for t in trades if t["source"] in ("quick_trade", "unlabeled_log")
             and t.get("has_candles") and t["hold_min"] <= 60]
    feats = []
    for t in quick:
        feats.append(dict(side=t["side"], win=t["net"] > 0, net=t["net"], hold=t["hold_min"],
                          pre24=t.get("pre24_pct"), pre1h=t.get("pre1h_pct"), mae=t.get("mae_pct"),
                          adds=t["adds_worse"], n_entries=t["n_entries"]))
    df = pd.DataFrame(feats)
    summ = {}
    if len(df):
        for side in ("LONG", "SHORT"):
            d = df[df.side == side]
            if not len(d):
                continue
            w, l = d[d.win], d[~d.win]
            summ[side] = dict(
                n=int(len(d)), win_rate=round(float(d.win.mean()) * 100, 1),
                pre24_win=round(float(w.pre24.median()), 2) if len(w) else None,
                pre24_loss=round(float(l.pre24.median()), 2) if len(l) else None,
                pre1h_win=round(float(w.pre1h.median()), 2) if len(w) else None,
                pre1h_loss=round(float(l.pre1h.median()), 2) if len(l) else None,
                mae_win=round(float(w.mae.median()), 2) if len(w) else None,
                mae_loss=round(float(l.mae.median()), 2) if len(l) else None,
                hold_med=round(float(d.hold.median()), 1),
                avg_adds=round(float(d.adds.mean()), 2),
                frac_short_after_pump20=round(float(((d.pre24 >= 20)).mean()) * 100, 1) if side == "SHORT" else None,
            )
    log(f"  user short-hold Quick trades reconstructed: {len(df)}; summary={json.dumps(summ, ensure_ascii=False)}")
    return dict(n=len(df), summary=summ)


# ───────────────────────────── lever drivers ─────────────────────────────

def run_coins(coins, sig_fn, sim_kw):
    parts = []
    tot = dict(n_sig=0, n_fill=0, fwd_fill_acc=0.0, fwd_unfill_acc=0.0, nf_fill=0, nf_unfill=0)
    for B in coins.values():
        L, S = sig_fn(B)
        trc, fi = sim(B, L, S, **sim_kw)
        parts.append(trc)
        tot["n_sig"] += fi["n_sig"]
        tot["n_fill"] += fi["n_fill"]
        nu = fi["n_sig"] - fi["n_fill"]
        tot["fwd_fill_acc"] += fi["fwd_fill"] * fi["n_fill"]
        tot["fwd_unfill_acc"] += fi["fwd_unfill"] * nu
        tot["nf_fill"] += fi["n_fill"]
        tot["nf_unfill"] += nu
    merged = merge_portfolio(parts)
    fill = dict(n_sig=tot["n_sig"], n_fill=tot["n_fill"],
                fill_rate=round(tot["n_fill"] / tot["n_sig"] * 100, 1) if tot["n_sig"] else None,
                fwd_fill_pct=round(tot["fwd_fill_acc"] / tot["nf_fill"], 4) if tot["nf_fill"] else None,
                fwd_unfill_pct=round(tot["fwd_unfill_acc"] / tot["nf_unfill"], 4) if tot["nf_unfill"] else None)
    return merged, fill


def select_and_eval(build_tr, grid, is_maker, name, log):
    items = sr.grid_items(grid)
    rows = []
    for p in items:
        tr, fi = build_tr(p)
        if tr is None:
            rows.append([p, None, None, {"n": 0}])
            continue
        net = netf(tr, SLIP)
        m = split_mask(tr, "train")
        st = pstats(net[m]) if m.sum() else {"n": 0}
        rows.append([p, tr, fi, st])
    rows.sort(key=lambda r: score_train(r[3]), reverse=True)
    n_train_net = sum(1 for r in rows if r[3].get("n", 0) and r[3].get("mean_pct", -1) > 0)
    finalists = rows[:3]
    best, bestval = None, -1e9
    fin_info = []
    for p, tr, fi, st in finalists:
        vm = {"n": 0}
        if tr is not None:
            net = netf(tr, SLIP)
            mv = split_mask(tr, "val")
            vm = pstats(net[mv]) if mv.sum() else {"n": 0}
        fin_info.append(dict(params=p, train=st, val=vm))
        v = vm.get("mean_pct", -1e9) if vm.get("n", 0) >= 20 else -1e9
        if v > bestval and tr is not None:
            bestval, best = v, (p, tr, fi)
    if best is None:
        c = next((r for r in rows if r[1] is not None), rows[0])
        best = (c[0], c[1], c[2])
    p, tr, fi = best
    ev = evaluate(tr, fi)
    nf, nn = neighbour_frac(None, p, grid, lambda pp: build_tr(pp)[0])
    g = gate(ev, nf, is_maker, tr)
    log(f"  [{name}] {len(items)} cfgs, TRAIN net>0: {n_train_net}/{len(items)} | chosen {p}")
    for w in ("train", "val", "test"):
        s = ev["stats"][w]
        if s.get("n"):
            log(f"      {w:5s} n={s['n']:5d} win={s['win_rate']:5.1f}% PF={s['pf']} "
                f"mean={s['mean_pct']:.4f}%/trade port1x={s['portfolio_1x_pct']:.2f}% gross={ev['gross'][w]}")
        else:
            log(f"      {w:5s} n=0")
    if fi:
        log(f"      fill_rate={fi.get('fill_rate')}% fwd_fill={fi.get('fwd_fill_pct')}% fwd_unfill={fi.get('fwd_unfill_pct')}%")
    log(f"      monthly 1x: {ev['monthly']} | neighbours TRAIN+: {nf:.0%} | GATE: {'PASS' if g['pass'] else 'FAIL'}")
    return dict(chosen=p, n_configs=len(items), n_train_profitable_net=n_train_net,
                finalists=fin_info, ev=ev, neigh_frac=nf, neigh_n=nn, gate=g)


def vol_buckets(coins):
    """Low-two-terciles ATR bucket computed on TRAIN (for L3 vol filter)."""
    vals = []
    for B in coins.values():
        m = split_mask_bars(B, "train") & np.isfinite(B.atrp)
        vals.append(B.atrp[m])
    v = np.concatenate([x for x in vals if len(x)]) if vals else np.array([0.0, 1.0])
    q = np.nanpercentile(v, [33, 67])
    return (0.0, float(q[1]))   # trade only when ATR below the top tercile


def split_mask_bars(B, which):
    t = B.t
    if which == "train":
        return t < T_TRAIN_END
    if which == "val":
        return (t >= T_TRAIN_END) & (t < T_VAL_END)
    return t >= T_VAL_END


def run_levers(coins1, coins15, log):
    res = {}

    # L1 MAKER (1m reversal, post-only limit entry, maker TP / taker SL)
    def l1_build(p):
        def sig(B):
            return reversal(B, j=p["j"], m=p["m"], volx=3.0, body=0.6)
        return run_coins(coins1, sig, dict(entry="maker", k_entry=p["k"], nfill=p["nfill"],
                                           tp_u=p["tp"], sl_u=p["sl"], T=p["T"], tp_maker=True))
    g1 = dict(j=[5, 15], m=[3.0], k=[0.25, 0.5], nfill=[10], tp=[1.0, 2.0], sl=[1.0, 2.0], T=[60])
    res["L1_maker"] = select_and_eval(l1_build, g1, True, "L1_maker", log)

    # L2 LONGER HOLDS (15m reversal, taker, TP 2-3*ATR15, hold 2-4h)
    def l2_build(p):
        def sig(B):
            return reversal(B, j=p["j"], m=p["m"], volx=0.0, body=0.55)
        return run_coins(coins15, sig, dict(entry="taker", tp_u=p["tp"], sl_u=p["sl"], T=p["T"], tp_maker=False))
    g2 = dict(j=[2, 4], m=[1.5, 2.5], tp=[2.0, 3.0], sl=[1.5], T=[8, 16])
    res["L2_hold"] = select_and_eval(l2_build, g2, False, "L2_hold", log)

    # L3 REGIME (15m reversal + 1h trend and/or low-vol bucket)
    vb = vol_buckets(coins15)

    def l3_build(p):
        def sig(B):
            L, S = reversal(B, j=4, m=2.0, volx=0.0, body=0.55)
            return apply_regime(B, L, S, trend=bool(p["trend"]),
                                vol_bucket=(vb if p["volb"] else None))
        return run_coins(coins15, sig, dict(entry="taker", tp_u=p["tp"], sl_u=1.5, T=16, tp_maker=False))
    g3 = dict(trend=[0, 1], volb=[0, 1], tp=[2.0, 3.0])
    res["L3_regime"] = select_and_eval(l3_build, g3, False, "L3_regime", log)

    # L4 USER-PATTERN (1m short-hold reversal, hard % stop, pump filter, single entry)
    def l4_build(p):
        def sig(B):
            L, S = reversal(B, j=p["j"], m=p["m"], volx=2.0, body=0.6)
            return apply_pump(B, L, S, pump=p["pump"])
        return run_coins(coins1, sig, dict(entry="taker", tp_pct=p["tp_pct"], sl_pct=p["sl_pct"],
                                           T=p["T"], tp_maker=False))
    g4 = dict(j=[5, 15], m=[2.5], tp_pct=[0.005, 0.01], sl_pct=[0.02, 0.03], T=[30], pump=[0.30])
    res["L4_user"] = select_and_eval(l4_build, g4, False, "L4_user", log)

    # L5 COMBINE (<=3 combos from the winning settings)
    c2 = res["L2_hold"]["chosen"]
    c4 = res["L4_user"]["chosen"]

    def comboA(_):   # L2 hold signal + 1h trend filter + maker TP (cut exit cost)
        def sig(B):
            L, S = reversal(B, j=c2["j"], m=c2["m"], volx=0.0, body=0.55)
            return apply_regime(B, L, S, trend=True)
        return run_coins(coins15, sig, dict(entry="taker", tp_u=c2["tp"], sl_u=c2["sl"],
                                            T=c2["T"], tp_maker=True))

    def comboB(_):   # L2 hold signal + 1h trend + low-vol bucket + maker TP
        def sig(B):
            L, S = reversal(B, j=c2["j"], m=c2["m"], volx=0.0, body=0.55)
            return apply_regime(B, L, S, trend=True, vol_bucket=vb)
        return run_coins(coins15, sig, dict(entry="taker", tp_u=c2["tp"], sl_u=c2["sl"],
                                            T=c2["T"], tp_maker=True))

    def comboC(_):   # L4 user rule + 1h trend filter (1m)
        def sig(B):
            L, S = reversal(B, j=c4["j"], m=c4["m"], volx=2.0, body=0.6)
            L, S = apply_pump(B, L, S, pump=c4["pump"])
            return apply_regime(B, L, S, trend=True)
        return run_coins(coins1, sig, dict(entry="taker", tp_pct=c4["tp_pct"], sl_pct=c4["sl_pct"],
                                           T=c4["T"], tp_maker=False))
    combos = {"A_hold+trend+makerTP": comboA, "B_hold+trend+lowvol": comboB, "C_user+trend": comboC}
    best = None
    combo_all = {}
    for nm, fn in combos.items():
        tr, fi = fn(None)
        if tr is None:
            combo_all[nm] = None
            continue
        ev = evaluate(tr, fi)
        g = gate(ev, 1.0, "maker" in nm, tr)   # neighbours n/a for fixed combos -> set 1.0, still gated by others
        g["neighbours_70"] = True
        g["pass"] = all(g[k] for k in ("test_net_pf_n", "months_vt_positive", "profitable_slip05", "profitable_fill_minus30"))
        combo_all[nm] = dict(chosen={"combo": nm}, ev=ev, gate=g, neigh_frac=None, n_configs=1,
                             n_train_profitable_net=None, finalists=[])
        mv = ev["stats"]["val"]
        v = mv.get("mean_pct", -1e9) if mv.get("n", 0) >= 20 else -1e9
        if best is None or v > best[0]:
            best = (v, nm)
        log(f"  [L5 {nm}] test n={ev['stats']['test'].get('n',0)} PF={ev['stats']['test'].get('pf')} "
            f"mean={ev['stats']['test'].get('mean_pct')} GATE {'PASS' if g['pass'] else 'FAIL'}")
    res["L5_combine"] = dict(combos=combo_all, best=best[1] if best else None,
                             **(combo_all[best[1]] if best and combo_all.get(best[1]) else
                                dict(chosen={"combo": None}, ev=None, gate={"pass": False}, neigh_frac=None,
                                     n_configs=len(combos), n_train_profitable_net=None, finalists=[])))
    return res


# ───────────────────────────── report ─────────────────────────────

def fmt(x, nd=2):
    if x is None:
        return "-"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


LEVER_DESC = {
    "L1_maker": "Maker: vào bằng limit post-only k·ATR dưới (mua đáy)/trên (short đỉnh) trigger, phí maker 0.02%/chiều, chỉ khớp khi giá xuyên qua ≥1 tick trong N phút, nếu không thì huỷ; TP limit maker, SL taker.",
    "L2_hold": "Giữ lâu: cùng tín hiệu đảo chiều nhưng trên nến 15m, TP 2-3·ATR(15m), giữ 2-4 giờ → lợi thế mỗi lệnh >> phí.",
    "L3_regime": "Lọc chế độ: reversal 15m chỉ vào theo xu hướng 1h (mua đáy khi xu hướng lên / short đỉnh khi xuống) và/hoặc chỉ khi biến động thực dưới tercile cao (chọn trên TRAIN).",
    "L4_user": "Theo mẫu người dùng: reversal giữ ngắn trên 1m, SL cứng theo %, lọc pump (bỏ short sau pump ≥30%/24h trừ khi 15m đảo chiều), không nhồi lệnh.",
    "L5_combine": "Kết hợp (≤3 tổ hợp) các cấu hình thắng nhất của L1-L4.",
}


def render_md(R):
    L = []
    A = L.append
    A("# Nghiên cứu Scalping v2 — tấn công khe hở phí (maker/giữ lâu/lọc chế độ/mẫu người dùng)")
    A("")
    A(f"_Sinh lúc {R['generated_utc']} bởi `scalping_v2_research.py` (chỉ nghiên cứu, không đặt lệnh, không key, không server)._")
    A("")
    A("## Kết luận")
    A("")
    for s in R["conclusion_vi"]:
        A(f"- {s}")
    A("")
    A("## Thiết lập")
    A("")
    d = R["setup"]
    A(f"- Dữ liệu: nến 1m futures USD-M (data.binance.vision), majors từ {d['start_maj']}, còn lại từ {d['start_alt']} → {d['end']} (UTC). Nến 15m resample từ 1m.")
    A(f"- Chia thời gian: **TRAIN** ..{d['train_end']}, **VALIDATION** {d['val']}, **TEST** {d['test']}. Chọn tham số trên TRAIN (t-stat ròng/lệnh, ≥100 lệnh), 3 ứng viên → chọn 1 theo VALIDATION, TEST chạy 1 lần.")
    A(f"- Universe USER14: {', '.join(d['user'])} (+ majors từ {d['start_maj']}).")
    A(f"- Universe AUTO: mỗi ngày top-{AUTO_N} USDT perp theo volume trung bình 7 ngày (chỉ coin crypto 24/7, lọc token cổ phiếu bằng tỉ lệ volume cuối tuần/ngày thường >0.4), biết trước ngày D; {d['auto_coins']} coin.")
    A(f"- Chi phí: taker {TAKER*100:.2f}%/chiều + trượt {SLIP*100:.2f}%/chiều (kiểm tra thêm {SLIP_HI*100:.2f}%); maker {MAKER*100:.2f}%/chiều; funding thật khi có (nếu không: −{FUND*100:.2f}%/lần qua mốc 8h).")
    A(f"- Danh mục tối đa {SLOTS} vị thế, mỗi vị thế 1/{SLOTS} vốn; ≤{MAX_PER_DAY} lệnh/coin/ngày; nến chạm cả TP+SL tính SL (bảo thủ). \"1x\" = tổng ròng/{SLOTS}.")
    A("")
    A(f"## Mẫu giao dịch thật của người dùng (dùng cho L4)")
    A("")
    us = R.get("user_pattern", {})
    A(f"- Số lệnh Quick/giữ ngắn (≤60m) dựng lại được: {us.get('n')}.")
    for side, s in (us.get("summary") or {}).items():
        A(f"- {side}: n={s['n']}, thắng {s['win_rate']}%, giữ median {s['hold_med']}m, nhồi TB {s['avg_adds']} lệnh; "
          f"pre24 thắng/thua median {s['pre24_win']}/{s['pre24_loss']}%, MAE thắng/thua {s['mae_win']}/{s['mae_loss']}%"
          + (f", short sau pump≥20%: {s['frac_short_after_pump20']}%" if s.get('frac_short_after_pump20') is not None else ""))
    A("")

    for un, res in R["universes"].items():
        A(f"## Universe {un}")
        A("")
        A("### Thống kê từng lever (cấu hình được chọn)")
        A("")
        A("| lever | cấu hình chọn | tập | lệnh | thắng % | TB thắng % | TB thua % | PF | ròng %/lệnh | danh mục 1x % | gộp %/lệnh (trước phí) |")
        A("|---|---|---|---|---|---|---|---|---|---|---|")
        for lev, c in res.items():
            ev = c.get("ev")
            if ev is None:
                A(f"| {lev} | (không có tổ hợp hợp lệ) | | | | | | | | | |")
                continue
            cfg = c["chosen"]
            for w in ("train", "val", "test"):
                s = ev["stats"][w]
                first = w == "train"
                A(f"| {lev if first else ''} | {json.dumps(cfg, ensure_ascii=False) if first else ''} | {w} | "
                  f"{s.get('n',0)} | {fmt(s.get('win_rate'),1)} | {fmt(s.get('avg_win_pct'),3)} | {fmt(s.get('avg_loss_pct'),3)} | "
                  f"{fmt(s.get('pf'))} | {fmt(s.get('mean_pct'),4)} | {fmt(s.get('portfolio_1x_pct'))} | {fmt(ev['gross'].get(w),4)} |")
        A("")
        A("### Theo tháng (danh mục 1x %), daily P&L, fill, cổng")
        A("")
        months = sorted({m for c in res.values() if c.get("ev") for m in c["ev"]["monthly"]})
        A("| lever | " + " | ".join(months) + " | %ngày + (TEST) | ngày tệ/ tốt nhất (TEST) | fill% | fwd fill/unfill % | láng giềng+ | slip05+ | GATE |")
        A("|---|" + "---|" * len(months) + "---|---|---|---|---|---|---|")
        for lev, c in res.items():
            ev = c.get("ev")
            if ev is None:
                A(f"| {lev} | " + " | ".join("-" for _ in months) + " | - | - | - | - | - | - | - |")
                continue
            g = c["gate"]
            dly = ev["daily"]["test"]
            fi = ev.get("fill") or {}
            A(f"| {lev} | " + " | ".join(fmt(ev["monthly"].get(m)) for m in months) +
              f" | {fmt(dly.get('pct_positive'),1)} | {fmt(dly.get('worst'),2)}/{fmt(dly.get('best'),2)} | "
              f"{fmt(fi.get('fill_rate'),1)} | {fmt(fi.get('fwd_fill_pct'),3)}/{fmt(fi.get('fwd_unfill_pct'),3)} | "
              f"{fmt(c['neigh_frac']*100,0) if c.get('neigh_frac') is not None else 'n/a'}{'%' if c.get('neigh_frac') is not None else ''} | "
              f"{'✔' if g.get('profitable_slip05') else '✘'} | **{'PASS' if g['pass'] else 'FAIL'}** |")
        A("")
        A("### Đòn bẩy cho +100%/tháng (TEST) và mức thực tế tốt nhất (maxDD<35%, P(−50%)<5%, không thanh lý)")
        A("")
        A("| lever | L cho +100%/th | maxDD% | thanh lý | P(−50%) ngày/lệnh | rủi ro OK | L thực tế (từ VAL) | TEST %/th tại L đó | TEST maxDD% | hindsight L / %/th / DD% |")
        A("|---|---|---|---|---|---|---|---|---|---|")
        for lev, c in res.items():
            ev = c.get("ev")
            if ev is None:
                A(f"| {lev} | - | - | - | - | - | - | - | - | - |")
                continue
            g = c["gate"]
            lt = g.get("lev_target_row_test")
            tv = g.get("best_realistic_test_at_val_lev")
            th = g.get("best_realistic_test_hindsight")
            A(f"| {lev} | {lt['lev'] if lt else 'không đạt (≤200x)'} | {fmt(lt['maxdd_pct']) if lt else '-'} | "
              f"{lt['n_liq'] if lt else '-'} | {(fmt(lt['p_half_day_boot'],3)+'/'+fmt(lt['p_half_trade_boot'],3)) if lt else '-'} | "
              f"{'✔' if g.get('target_risk_ok') else '✘'} | {g.get('best_realistic_lev_from_val') or 'không có'} | "
              f"{fmt(tv['monthly_pct']) if tv else '-'} | {fmt(tv['maxdd_pct']) if tv else '-'} | "
              f"{(str(th['lev'])+' / '+fmt(th['monthly_pct'])+' / '+fmt(th['maxdd_pct'])) if th else 'không có'} |")
        A("")
        A("### Bảng đòn bẩy TEST đầy đủ (%/tháng quy đổi 30 ngày / maxDD / thanh lý / P(−50%) ngày)")
        A("")
        A("| lever | " + " | ".join(f"{x}x" for x in sr.LEVS) + " |")
        A("|---|" + "---|" * len(sr.LEVS))
        for lev, c in res.items():
            ev = c.get("ev")
            if ev is None:
                A(f"| {lev} | " + " | ".join("-" for _ in sr.LEVS) + " |")
                continue
            rows = ev["leverage"].get("test", [])
            A(f"| {lev} | " + " | ".join(f"{r['monthly_pct']:.1f}/DD{r['maxdd_pct']:.0f}/liq{r['n_liq']}/P{r['p_half_day_boot']:.2f}" for r in rows) + " |")
        A("")
        A("### Ứng viên TRAIN→VAL")
        A("")
        A("| lever | cấu hình | TRAIN n | TRAIN ròng %/lệnh | TRAIN PF | VAL n | VAL ròng %/lệnh | VAL PF |")
        A("|---|---|---|---|---|---|---|---|")
        for lev, c in res.items():
            for f in c.get("finalists", []):
                A(f"| {lev} | {json.dumps(f['params'], ensure_ascii=False)} | {f['train'].get('n',0)} | "
                  f"{fmt(f['train'].get('mean_pct'),4)} | {fmt(f['train'].get('pf'))} | {f['val'].get('n',0)} | "
                  f"{fmt(f['val'].get('mean_pct'),4)} | {fmt(f['val'].get('pf'))} |")
        A("")
        # L5 combos detail
        l5 = res.get("L5_combine")
        if l5 and l5.get("combos"):
            A("### L5 — chi tiết các tổ hợp")
            A("")
            A("| tổ hợp | TEST n | TEST win% | TEST PF | TEST ròng %/lệnh | TEST danh mục 1x % | GATE |")
            A("|---|---|---|---|---|---|---|")
            for nm, cc in l5["combos"].items():
                if cc is None:
                    A(f"| {nm} | - | - | - | - | - | - |")
                    continue
                s = cc["ev"]["stats"]["test"]
                A(f"| {nm} | {s.get('n',0)} | {fmt(s.get('win_rate'),1)} | {fmt(s.get('pf'))} | "
                  f"{fmt(s.get('mean_pct'),4)} | {fmt(s.get('portfolio_1x_pct'))} | {'PASS' if cc['gate']['pass'] else 'FAIL'} |")
            A("")

    A("## Hạn chế")
    A("")
    for s in R["limitations_vi"]:
        A(f"- {s}")
    A("")
    return "\n".join(L)


# ───────────────────────────── main ─────────────────────────────

def main():
    t0 = time.time()
    logs = []

    def log(s):
        print(s, flush=True)
        logs.append(s)

    log(f"== scalping_v2: majors {START_MAJ}.. / alts {START_ALT}.. .. {END} | "
        f"TRAIN ..{TRAIN_END} | VAL ..{VAL_END} | TEST ..{END} | quick={QUICK}")
    log("== Build USER14 universe (1m + 15m) ...")
    u1, u15, cov = build_universe_fixed(log)
    log("== Build AUTO universe ...")
    a1, a15 = build_universe_auto(log)
    log("== Reconstruct user Quick-trade pattern (for L4) ...")
    try:
        user_pattern = reconstruct_user(log)
    except Exception as e:
        log(f"  [warn] user reconstruction failed: {e!r}")
        user_pattern = dict(n=0, summary={})

    R = dict(generated_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
             setup=dict(start_maj=str(START_MAJ), start_alt=str(START_ALT), end=str(END),
                        train_end=str(TRAIN_END), val=f"{TRAIN_END + timedelta(days=1)}..{VAL_END}",
                        test=f"{VAL_END + timedelta(days=1)}..{END}", user=list(u1),
                        auto_coins=len(a1),
                        costs=dict(taker=TAKER, maker=MAKER, slip=SLIP, slip_hi=SLIP_HI, funding=FUND)),
             user_pattern=user_pattern, universes={})
    log("\n== Universe USER14 ==")
    R["universes"]["USER14"] = run_levers(u1, u15, log)
    log("\n== Universe AUTO ==")
    R["universes"]["AUTO"] = run_levers(a1, a15, log)

    # conclusion
    passed = [(u, lev) for u, res in R["universes"].items() for lev, c in res.items() if c.get("gate", {}).get("pass")]
    concl = []
    if passed:
        concl.append(f"Có {len(passed)} lever qua toàn bộ cổng: {passed}. Xem luật chính xác ở phần dưới.")
    else:
        concl.append("**Không lever nào qua toàn bộ cổng** (net PF≥1.3 với ≥200 lệnh ở TEST, mọi tháng VAL+TEST dương, ≥70% láng giềng lãi ở TRAIN, còn lãi khi trượt 0.05%, và với maker còn lãi khi fill thấp hơn 30%).")
    # best realistic across all
    best = []
    for u, res in R["universes"].items():
        for lev, c in res.items():
            g = c.get("gate", {})
            ev = c.get("ev")
            tv = g.get("best_realistic_test_at_val_lev")
            te_n = ev["stats"]["test"].get("n", 0) if ev else 0
            if tv and te_n >= 100 and tv["monthly_pct"] > 0:   # ignore degenerate near-empty configs
                best.append((tv["monthly_pct"], u, lev, tv))
    if best:
        best.sort(reverse=True)
        b = best[0]
        concl.append(f"Mức thực tế tốt nhất (đòn bẩy chọn trên VALIDATION với maxDD<35%, P(−50%)<5%, không thanh lý; đo trên TEST): "
                     f"{b[2]}/{b[1]} ở {b[3]['lev']}x → TEST {b[0]:.2f}%/tháng, maxDD {b[3]['maxdd_pct']:.2f}%, P(−50%) {b[3]['p_half_day_boot']:.3f}.")
    else:
        concl.append("Không lever/đòn bẩy nào vừa lãi ở VALIDATION vừa thoả maxDD<35%/P(−50%)<5% → mức thực tế tốt nhất là **0%/tháng (không chạy)**.")
    # per-lever 1x test snapshot
    for u, res in R["universes"].items():
        for lev, c in res.items():
            ev = c.get("ev")
            if not ev:
                continue
            te = ev["stats"]["test"]
            if te.get("n", 0):
                concl.append(f"{u}/{lev}: TEST n={te['n']}, win {te['win_rate']}%, PF {te['pf']}, "
                             f"ròng {te['mean_pct']}%/lệnh, danh mục 1x {te['portfolio_1x_pct']}% "
                             f"({'LÃI' if te['mean_pct']>0 else 'LỖ'} sau phí).")
    concl.append("Lưu ý trung thực: +100%/tháng chỉ là mục tiêu kỳ vọng của người dùng, không dùng để nới lỏng tiêu chí; nó chỉ đạt được nếu có lợi thế ròng ổn định + đòn bẩy, mà đòn bẩy nhân cả lãi lẫn lỗ và rủi ro cháy tài khoản.")
    R["conclusion_vi"] = concl
    R["limitations_vi"] = [
        "Mô phỏng bằng nến (1m/15m): không biết thứ tự giá trong nến → chạm cả TP và SL tính SL (bảo thủ).",
        "Maker: giả định khớp tại đúng giá limit khi nến xuyên qua ≥1 tick; thực tế có thể không khớp hết khối lượng (hàng đợi), nên fill rate thực có thể thấp hơn — vì vậy có cổng 'fill thấp hơn 30%'. Nến khớp đồng thời chạm TP là lạc quan nhẹ.",
        "Tick ước lượng từ bước giá nhỏ nhất quan sát được; funding dùng số thật khi có cache, còn lại giả định −0.01%/lần.",
        "TEST 45 ngày + VAL 61 ngày → bootstrap rủi ro dựa trên mẫu ngắn; thanh lý dùng maintenance 1% và DD tính theo lệnh đóng nên DD thực còn lớn hơn.",
        "AUTO: membership theo volume trailing (biết trước ngày D) nhưng nạp dữ liệu đầy đủ cho hợp các coin từng vào top; coin niêm yết muộn có ít TRAIN hơn. Trượt giá cố định có thể lạc quan cho coin nhỏ.",
        "Mẫu người dùng dựng lại từ fills + nhật ký bot; nhiều lệnh mất nhãn gốc (bot ghi đè note khi đóng ngoài) nên gộp quick+unlabeled; số lệnh nhỏ, chỉ đủ xác định hướng không đủ tối ưu tham số.",
    ]
    R["runtime_s"] = round(time.time() - t0, 1)
    R["log"] = logs

    def conv(o):
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, (np.floating,)):
            return float(o)
        if isinstance(o, np.ndarray):
            return o.tolist()
        if isinstance(o, (np.bool_,)):
            return bool(o)
        raise TypeError(type(o))
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(R, ensure_ascii=False, indent=1, default=conv))
    OUT_MD.write_text(render_md(R))
    log(f"\nwrote {OUT_JSON.relative_to(ROOT)} and {OUT_MD.relative_to(ROOT)} in {time.time()-t0:.0f}s")
    for s in concl:
        log("  * " + s)


if __name__ == "__main__":
    main()
