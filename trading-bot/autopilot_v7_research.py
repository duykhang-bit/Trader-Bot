#!/usr/bin/env python3
"""AutoPilot v7 research: can a SECOND, low-correlation sleeve lower max DD of deployed v2
without lowering its return/DD?

Baseline = deployed v2 = autopilot_v6_research.run(t4, ind) with defaults (see v6 docstring).
Portfolio: r_day = (1-w) * r_v2 + w * r_sleeve, rebalanced daily (daily compounding, as v5.summarize).

Sleeve families (parameters + w picked on TRAIN only, objective = combined TRAIN return/maxDD,
sleeve must have >= 30 TRAIN trades):
  1 mr      : Bollinger(20, k) fade on 4h bars per coin, active ONLY when the trend regime is
              unclear: BTC within +/-X of its 4h EMA200 (sub 0) or coin ADX(14) < 20 (sub 1).
              Long below lower band / short above upper band, exit at the 20-bar mean, when the
              gate turns off, after max_bars, or at an ATR stop (fill at stop, like baseline).
  2 xsec    : market-neutral cross-sectional momentum (long top-k / short bottom-k by N-day
              return) or reversal (mirror), dollar-neutral 0.5/0.5 gross, rebalanced every R days.
  3 carry   : short the k perps with the highest trailing N-day funding (only if above thr per day),
              hedged dollar-for-dollar long BTC perp (sub 0) or long the k lowest-funding perps
              (sub 1). Funding paid/received each bar, costs on turnover.
  4 ens     : multi-lookback trend ensemble: same v2 engine/rules with a different EMA pair
              (sub 0), or the average of the 20/100 and 100/300 books (sub 1), as the sleeve.
  5 pairs   : alt/BTC log-spread z-score reversion on 4h (pairs trading, Gatev, Goetzmann &
              Rouwenhorst 2006, RFS), each of 9 alts vs BTC, dollar-neutral legs.
  6 blend   : equal-weight blend of the family TRAIN-best sleeves that improved TRAIN ret/DD
              (no re-tuning of their params; only w chosen on TRAIN).
  ref cash  : sleeve = 0% cash (de-leveraging control, not a candidate).
Families 1,2,3,5 are scaled by a constant L = baseline TRAIN daily vol / sleeve TRAIN daily vol,
clipped to [0.5, 5], computed on TRAIN for each config (cost/funding scale with L).
Validation of each family's TRAIN-best: TEST once, years, 4 equal walk-forward segments (fixed
params), one-step neighbours of every numeric parameter incl. w (TRAIN), and 2x COST_PER_SIDE on
both sleeves.
"""
from __future__ import annotations

import itertools
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

import strategy_lab as lab
import autopilot_v5_dd_research as v5
import autopilot_v6_research as v6
from autopilot_v4_research import SYMS, build

COST = lab.COST_PER_SIDE
DAY = 86_400_000
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v7_research.json"
W_GRID = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6)
L_LO, L_HI = 0.5, 5.0
ALTS = tuple(s for s in SYMS if s != "BTCUSDT")


# ---------------- stats on daily arrays ----------------
def st(v):
    eq = np.cumprod(1 + np.asarray(v))
    if (eq <= 0).any():
        return {"ret": -100.0, "dd": 100.0, "calmar": -1.0}
    dd = float((1 - eq / np.maximum.accumulate(eq)).max() * 100)
    ret = float((eq[-1] - 1) * 100)
    return {"ret": ret, "dd": dd, "calmar": ret / dd if dd else 0.0}


def rnd(s):
    return {"ret": round(s["ret"], 1), "dd": round(s["dd"], 1), "calmar": round(s["calmar"], 2)}


class Days:
    def __init__(self, days, split_day):
        self.days = np.asarray(days)
        self.tr = self.days < split_day
        self.te = ~self.tr
        self.year_masks = {}
        for y in (2023, 2024, 2025, 2026):
            lo = int(datetime(y, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
            hi = int(datetime(y + 1, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
            m = (self.days >= lo) & (self.days < hi)
            if m.sum() > 30:
                self.year_masks[y] = m
        e = np.linspace(0, len(days), 5).astype(int)
        self.folds = [(e[j], e[j + 1]) for j in range(4)]

    def align(self, dct):
        return np.array([dct.get(int(k), 0.0) for k in self.days])

    def summary(self, v):
        out = {"train": st(v[self.tr]), "test": st(v[self.te])}
        out["years"] = {y: "{:+.0f}%/DD{:.0f}".format(*(lambda s: (s["ret"], s["dd"]))(st(v[m])))
                        for y, m in self.year_masks.items()}
        return out

    def fold_stats(self, v):
        f = lambda k: datetime.fromtimestamp(int(k) * 86400, timezone.utc).strftime("%Y-%m")
        return [{"from": f(self.days[a]), "to": f(self.days[b - 1]), **st(v[a:b])} for a, b in self.folds]


def daily_from_bars(times, rets):
    return v5.to_daily(times, rets)


# ---------------- sleeve 1: regime-gated Bollinger reversion (4h) ----------------
def mr_coin(c, h, l, f, m, up, dn, a, gate, stop_atr, max_bars, cost):
    n = len(c)
    r = [0.0] * n
    ex = []
    side, stop, i0 = 0, 0.0, 0
    for i in range(1, n):
        if side:
            prev = c[i - 1]
            if (l[i] <= stop) if side > 0 else (h[i] >= stop):
                r[i] += side * (stop / prev - 1) - cost - side * f[i]
                ex.append(i)
                side = 0
                continue
            r[i] += side * (c[i] / prev - 1) - side * f[i]
            if ((c[i] >= m[i]) if side > 0 else (c[i] <= m[i])) or i - i0 >= max_bars or not gate[i]:
                r[i] -= cost
                ex.append(i)
                side = 0
            continue
        if gate[i] and up[i] == up[i]:
            want = 1 if c[i] < dn[i] else (-1 if c[i] > up[i] else 0)
            if want:
                side, i0 = want, i
                stop = c[i] * (1 - want * stop_atr * a[i] / c[i])
                r[i] -= cost
    return np.asarray(r), ex


def mr_prep(ind, n=20):
    out = {}
    for s, d in ind.items():
        c = d["b"][:, 4]
        win = sliding_window_view(c, n)
        mu, sd = np.full(len(c), np.nan), np.full(len(c), np.nan)
        mu[n - 1:], sd[n - 1:] = win.mean(1), win.std(1)
        out[s] = {"c": c.tolist(), "h": d["b"][:, 2].tolist(), "l": d["b"][:, 3].tolist(), "f": d["b"][:, 6].tolist(),
                  "m": mu.tolist(), "mu": mu, "sd": sd, "a": d["atr"].tolist(), "adx": d["_adx"]}
    return out


# ---------------- sleeves 2/3: daily cross-sectional ----------------
def xs_run(C, F, score, k, R, cost, side_fn):
    """C, F: (T, N) daily close / daily funding. score(t) -> per-coin score known at close t.
    side_fn(score_row, k) -> weight vector. Returns ret array (T,) with ret[t+1] from weights at t."""
    T, N = C.shape
    rr = C[1:] / C[:-1] - 1
    w = np.zeros(N)
    ret = np.zeros(T)
    trades, t0 = [], None
    for t in range(T - 1):
        sc = score(t)
        if sc is not None and (t0 is None or (t - t0) % R == 0):
            t0 = t if t0 is None else t0
            nw = side_fn(sc, k)
            turn = np.abs(nw - w).sum()
            new_legs = int(np.sum((np.sign(nw) != np.sign(w)) & (nw != 0)))
            trades += [t] * new_legs
            ret[t + 1] -= turn * cost
            w = nw
        ret[t + 1] += float(w @ rr[t]) - float(w @ F[t + 1])
    return ret, trades


def ls_weights(sc, k):
    idx = np.argsort(sc)
    w = np.zeros(len(sc))
    w[idx[-k:]] = 0.5 / k
    w[idx[:k]] = -0.5 / k
    return w


# ---------------- sleeve 5: alt/BTC spread reversion (4h) ----------------
def pair_run(la, lb, ra, rb, fa, fb, n, z_in, z_out, max_bars, cost):
    x = la - lb
    win = sliding_window_view(x, n)
    mu, sd = np.full(len(x), np.nan), np.full(len(x), np.nan)
    mu[n - 1:], sd[n - 1:] = win.mean(1), win.std(1)
    z = ((x - mu) / sd).tolist()
    ra, rb, fa, fb = ra.tolist(), rb.tolist(), fa.tolist(), fb.tolist()
    T = len(x)
    r = [0.0] * T
    ex = []
    s, i0 = 0, 0
    for i in range(1, T):
        if s:
            r[i] += 0.5 * s * (ra[i] - rb[i]) - 0.5 * s * (fa[i] - fb[i])
            # long spread (s>0) was opened at z < -z_in: exit once z >= -z_out; mirror for shorts
            if (s > 0 and z[i] >= -z_out) or (s < 0 and z[i] <= z_out) or i - i0 >= max_bars:
                r[i] -= cost  # two legs x 0.5 notional x cost
                ex.append(i)
                s = 0
            continue
        zi = z[i]
        if zi == zi:
            want = -1 if zi > z_in else (1 if zi < -z_in else 0)
            if want:
                s, i0 = want, i
                r[i] -= cost
    return np.asarray(r), ex


def main():
    t0 = time.time()
    times, ind = build(4)
    v6.prep(ind)
    split_ms = int(lab.SPLIT.timestamp() * 1000)
    split_day = split_ms // DAY

    # ---------- baseline ----------
    b_rets, b_trades = v6.run(times, ind)
    ref = v5.summarize(times, b_rets, split_day)
    print("BASELINE (v6.run defaults):", ref["train"], ref["test"], ref["years"],
          f"trades train {sum(1 for i, _ in b_trades if times[i] < split_ms)} test "
          f"{sum(1 for i, _ in b_trades if times[i] >= split_ms)}")
    exp = ({"ret": 144.8, "dd": 23.8}, {"ret": 189.1, "dd": 37.8})
    ok = all(ref[k]["ret"] == e["ret"] and ref[k]["dd"] == e["dd"] for k, e in zip(("train", "test"), exp))
    if not ok:
        raise SystemExit("Baseline NOT reproduced; stopping.")
    print("Baseline reproduced exactly.")
    b_rets2, _ = v6.run(times, ind, cost=2 * COST)
    bd = daily_from_bars(times, b_rets)
    D = Days(sorted(bd), split_day)
    base = D.align(bd)
    base2 = D.align(daily_from_bars(times, b_rets2))
    BS = D.summary(base)
    BF = D.fold_stats(base)
    bt_c, te_c = BS["train"]["calmar"], BS["test"]["calmar"]
    base_vol = float(np.std(base[D.tr]))
    print(f"baseline TRAIN calmar {bt_c:.3f} TEST calmar {te_c:.3f}; 2x cost TRAIN {rnd(st(base2[D.tr]))} "
          f"TEST {rnd(st(base2[D.te]))}; TRAIN daily vol {base_vol*100:.2f}%")

    # ---------- shared data ----------
    btc = ind["BTCUSDT"]["b"][:, 4]
    btc_e200 = lab.ema(btc, 200)
    btc_dist = np.abs(btc / btc_e200 - 1)
    btc_dist[:200] = np.inf
    MR = mr_prep(ind)
    daily = {s: lab.resample(ind[s]["b"], 6) for s in SYMS}  # 6 x 4h = 1 UTC day
    dtimes = daily["BTCUSDT"][:, 0]
    assert all((dtimes % DAY == 0)) and len(set(len(x) for x in daily.values())) == 1
    C = np.column_stack([daily[s][:, 4] for s in SYMS])
    F = np.column_stack([daily[s][:, 6] for s in SYMS])
    dkeys = (dtimes // DAY).astype(int)
    lc = {s: np.log(ind[s]["b"][:, 4]) for s in SYMS}
    r4 = {s: np.concatenate([[0.0], ind[s]["b"][1:, 4] / ind[s]["b"][:-1, 4] - 1]) for s in SYMS}
    btc_bull, btc_bear = btc > btc_e200, btc < btc_e200

    # ---------- sleeve generators: params, cost -> (daily dict, list of trade day keys) ----------
    def sl_mr(p, cost):
        X = p.get("band")
        rets = np.zeros(len(times))
        ex_all = []
        for s in SYMS:
            d = MR[s]
            gate = (btc_dist < X) if X is not None else (d["adx"] < 20)
            k = p["k"]
            up, dn = (d["mu"] + k * d["sd"]).tolist(), (d["mu"] - k * d["sd"]).tolist()
            r, ex = mr_coin(d["c"], d["h"], d["l"], d["f"], d["m"], up, dn, d["a"], gate.tolist(),
                            p["stop_atr"], p["max_bars"], cost)
            rets += r / len(SYMS)
            ex_all += ex
        return daily_from_bars(times, rets), [int(times[i] // DAY) for i in ex_all]

    def sl_xsec(p, cost):
        N, sign = p["N"], (1 if p["_sig"] == "mom" else -1)
        lr = np.full_like(C, np.nan)
        lr[N:] = C[N:] / C[:-N] - 1
        score = lambda t: sign * lr[t] if t >= N else None
        ret, tr = xs_run(C, F, score, p["k"], p["R"], cost, ls_weights)
        return dict(zip(dkeys.tolist(), ret.tolist())), [int(dkeys[t]) for t in tr]

    bi = SYMS.index("BTCUSDT")
    cF = np.cumsum(F, 0)

    def sl_carry(p, cost):
        N, k, thr, hedge = p["N"], p["k"], p["thr"], p["_hedge"]

        def score(t):
            if t < N:
                return None
            return (cF[t] - cF[t - N]) / N

        def wfn(sc, k):
            w = np.zeros(len(sc))
            cand = [j for j in np.argsort(-sc) if (hedge != "btc" or j != bi)]
            short = [j for j in cand[:k] if sc[j] > thr]
            if not short:
                return w
            w[short] = -0.5 / len(short)
            if hedge == "btc":
                w[bi] = 0.5
            else:
                low = [j for j in np.argsort(sc) if j not in short][:len(short)]
                w[low] = 0.5 / len(low)
            return w

        ret, tr = xs_run(C, F, score, k, p["R"], cost, wfn)
        return dict(zip(dkeys.tolist(), ret.tolist())), [int(dkeys[t]) for t in tr]

    book_cache = {}

    def book(fast, slow, cost):
        key = (fast, slow, cost)
        if key not in book_cache:
            mod = {s: {**d, "_f": lab.ema(d["b"][:, 4], fast), "_s": lab.ema(d["b"][:, 4], slow)} for s, d in ind.items()}
            r, tr = v6.run(times, v6.with_regime(mod, btc_bull, btc_bear), cost=cost)
            book_cache[key] = (daily_from_bars(times, r), [int(times[i] // DAY) for i, _ in tr])
        return book_cache[key]

    def sl_ens(p, cost):
        if p.get("_avg"):
            (a, ta), (b, tb) = book(20, 100, cost), book(100, 300, cost)
            return {k: 0.5 * a.get(k, 0) + 0.5 * b.get(k, 0) for k in set(a) | set(b)}, ta + tb
        return book(p["fast"], p["slow"], cost)

    def sl_pairs(p, cost):
        rets = np.zeros(len(times))
        ex_all = []
        bb = ind["BTCUSDT"]["b"]
        for s in ALTS:
            r, ex = pair_run(lc[s], lc["BTCUSDT"], r4[s], r4["BTCUSDT"], ind[s]["b"][:, 6], bb[:, 6],
                             p["N"], p["z_in"], p["z_out"], p["max_bars"], cost)
            rets += r / len(ALTS)
            ex_all += ex
        return daily_from_bars(times, rets), [int(times[i] // DAY) for i in ex_all]

    fams = {
        "1 mr": (sl_mr, True, [
            ({"band": (0.02, 0.04, 0.06), "k": (2.0, 2.5, 3.0), "stop_atr": (2.0, 3.0, 4.0), "max_bars": (3, 6, 12)}, {}),
            ({"k": (2.0, 2.5, 3.0), "stop_atr": (2.0, 3.0, 4.0), "max_bars": (3, 6, 12)}, {"_gate": "adx<20"})]),
        "2 xsec": (sl_xsec, True, [
            ({"N": (3, 7, 14, 30, 60), "k": (2, 3), "R": (1, 3, 7)}, {"_sig": "mom"}),
            ({"N": (3, 7, 14, 30, 60), "k": (2, 3), "R": (1, 3, 7)}, {"_sig": "rev"})]),
        "3 carry": (sl_carry, True, [
            ({"N": (3, 7, 14, 30), "k": (1, 2, 3), "thr": (0.0, 0.0001, 0.0003), "R": (1, 7)}, {"_hedge": "btc"}),
            ({"N": (3, 7, 14, 30), "k": (1, 2, 3), "thr": (0.0, 0.0001, 0.0003), "R": (1, 7)}, {"_hedge": "basket"})]),
        "4 ens": (sl_ens, False, [
            ({"fast": (20, 35, 100), "slow": (100, 150, 300)}, {}),
            ({}, {"_avg": True})]),
        "5 pairs": (sl_pairs, True, [
            ({"N": (60, 120, 240), "z_in": (2.0, 2.5, 3.0), "z_out": (0.0, 0.5, 1.0), "max_bars": (12, 30, 60)}, {})]),
    }
    valid = lambda p: not ("fast" in p and p["fast"] >= p["slow"])

    sleeve_cache = {}

    def sleeve(fam, params, fixed, cost=COST):
        key = (fam, tuple(sorted(params.items())), tuple(sorted(fixed.items())), cost)
        if key not in sleeve_cache:
            fn, scale, _ = fams[fam]
            dct, tr = fn({**params, **fixed}, cost)
            v = D.align(dct)
            if scale:
                # L is always fixed from the 1x-cost TRAIN series of the same config
                if cost == COST:
                    sv = float(np.std(v[D.tr]))
                    L = float(np.clip(base_vol / sv, L_LO, L_HI)) if sv > 0 else 1.0
                else:
                    L = sleeve(fam, params, fixed)[2]
            else:
                L = 1.0
            ntr = sum(1 for k in tr if k < split_day)
            sleeve_cache[key] = (v * L, ntr, L, len(tr) - ntr)
        return sleeve_cache[key]

    def combo(v, w, b=base):
        return (1 - w) * b + w * v

    # ---------- grid search on TRAIN ----------
    rows_by_fam, best = {}, {}
    for fam, (_, _, subs) in fams.items():
        rows = []
        for si, (axes, fixed) in enumerate(subs):
            names = list(axes)
            for vals in itertools.product(*axes.values()):
                params = dict(zip(names, vals))
                if not valid(params):
                    continue
                v, ntr, L, nte = sleeve(fam, params, fixed)
                sa = st(v[D.tr])
                for w in W_GRID:
                    c = st(combo(v, w)[D.tr])
                    rows.append({"sub": si, "params": params, "fixed": fixed, "w": w, "L": L, "train_trades": ntr,
                                 "test_trades": nte, "sleeve_train": sa, "train": c})
        rows.sort(key=lambda r: r["train"]["calmar"] if r["train_trades"] >= 30 else -9, reverse=True)
        rows_by_fam[fam] = rows
        best[fam] = rows[0]
        print(f"\n[{fam}] {len(rows)} (config, w) rows in {time.time()-t0:.0f}s; top 3 by combined TRAIN ret/DD:")
        for r in rows[:3]:
            print(f"   {r['fixed']} {r['params']} w={r['w']} L={r['L']:.2f} n{r['train_trades']} | sleeve TRAIN "
                  f"{r['sleeve_train']['ret']:+.1f}%/DD{r['sleeve_train']['dd']:.1f} | combined TRAIN "
                  f"{r['train']['ret']:+.1f}%/DD{r['train']['dd']:.1f} c{r['train']['calmar']:.2f}")

    def neighbours(fam, r):
        axes = dict(fams[fam][2][r["sub"]][0])
        axes["w"] = W_GRID
        cur = {**r["params"], "w": r["w"]}
        out = []
        for ax, vals in axes.items():
            j = vals.index(cur[ax])
            for jj in (j - 1, j + 1):
                if 0 <= jj < len(vals):
                    p = {**cur, ax: vals[jj]}
                    pw = p.pop("w")
                    if not valid(p):
                        continue
                    hit = next(x for x in rows_by_fam[fam] if x["sub"] == r["sub"] and x["params"] == p and x["w"] == pw)
                    out.append({"params": p, "w": pw, "train_calmar": round(hit["train"]["calmar"], 3)})
        return out

    results = {}

    def validate(name, v, v2, w, nbrs, ntr, nte, extra):
        cmb = combo(v, w)
        cmb2 = combo(v2, w, base2)
        S = D.summary(cmb)
        FS = D.fold_stats(cmb)
        better = sum(1 for a, b in zip(FS, BF) if a["calmar"] > b["calmar"])
        frac = (sum(1 for n in nbrs if n["train_calmar"] > bt_c) / len(nbrs)) if nbrs else 0.0
        t2 = st(cmb2[D.te])
        corr = float(np.corrcoef(v[D.tr], base[D.tr])[0, 1])
        checks = {
            "train_calmar_gt_base": S["train"]["calmar"] > bt_c,
            "train_dd_le_23.8": round(S["train"]["dd"], 1) <= 23.8,
            "test_calmar_gt_base": S["test"]["calmar"] > te_c,
            "test_dd_lt_37.8": round(S["test"]["dd"], 1) < 37.8,
            "wf_ge_3_of_4": better >= 3,
            "neighbours_ge_75pct": frac >= 0.75,
            "test_positive_at_2x_cost": t2["ret"] > 0,
        }
        res = {**extra, "w": w, "train_trades": ntr, "test_trades": nte, "corr_train": round(corr, 3),
               "sleeve_train": rnd(st(v[D.tr])), "sleeve_test": rnd(st(v[D.te])),
               "combined_train": rnd(S["train"]), "combined_test": rnd(S["test"]), "years": S["years"],
               "folds": [{**f, **rnd(f)} for f in FS], "folds_better": better,
               "neighbours": nbrs, "neighbours_beat_pct": round(100 * frac, 1),
               "cost2x_train": rnd(st(cmb2[D.tr])), "cost2x_test": rnd(t2), "checks": checks,
               "PASS": all(checks.values())}
        results[name] = res
        print(f"[{name}] {extra.get('fixed', '')} {extra.get('params', '')} w={w} L={extra.get('L', 1):.2f} "
              f"trades TRAIN {ntr} TEST {nte} corr {corr:+.2f}\n"
              f"   sleeve TRAIN {res['sleeve_train']} TEST {res['sleeve_test']}\n"
              f"   combined TRAIN {res['combined_train']} TEST {res['combined_test']} years {S['years']}\n"
              f"   WF better {better}/4 | neighbours beat base {res['neighbours_beat_pct']}% of {len(nbrs)} | "
              f"2x cost TRAIN {res['cost2x_train']} TEST {res['cost2x_test']}\n"
              f"   checks {checks} -> {'PASS' if res['PASS'] else 'fail'}")
        return res

    print("\n=== Family TRAIN-best combined portfolios (TEST shown once) ===")
    for fam, r in best.items():
        v, ntr, L, nte = sleeve(fam, r["params"], r["fixed"])
        v2 = sleeve(fam, r["params"], r["fixed"], 2 * COST)[0]
        validate(fam, v, v2, r["w"], neighbours(fam, r), ntr, nte,
                 {"params": r["params"], "fixed": r["fixed"], "L": L})

    # ---------- 6 blend: equal-weight of family-best sleeves that improved TRAIN ----------
    good = [f for f in best if best[f]["train"]["calmar"] > bt_c and best[f]["train_trades"] >= 30]
    print("\nFamilies whose TRAIN-best improves TRAIN ret/DD:", good)
    if len(good) >= 2:
        sl = [sleeve(f, best[f]["params"], best[f]["fixed"]) for f in good]
        sl2 = [sleeve(f, best[f]["params"], best[f]["fixed"], 2 * COST)[0] for f in good]
        v = np.mean([x[0] for x in sl], 0)
        v2 = np.mean(sl2, 0)
        tr_c = {w: st(combo(v, w)[D.tr])["calmar"] for w in W_GRID}
        w = max(tr_c, key=tr_c.get)
        j = W_GRID.index(w)
        nbrs = [{"w": W_GRID[jj], "train_calmar": round(tr_c[W_GRID[jj]], 3)} for jj in (j - 1, j + 1) if 0 <= jj < len(W_GRID)]
        validate("6 blend", v, v2, w, nbrs, sum(x[1] for x in sl), sum(x[3] for x in sl), {"members": good, "L": 1.0})
    else:
        print("   blend skipped (needs >= 2 improving families)")

    # ---------- reference: cash sleeve ----------
    print("\n=== Reference: cash sleeve (pure de-leveraging), not a candidate ===")
    cash = {}
    for w in W_GRID:
        S = D.summary(combo(np.zeros_like(base), w))
        cash[w] = {"train": rnd(S["train"]), "test": rnd(S["test"])}
        print(f"   w={w}: TRAIN {cash[w]['train']} TEST {cash[w]['test']}")

    print("\n=== Walk-forward segments (ret%/DD%/calmar) ===")
    print(f"   {'baseline':10s} " + " | ".join(f"{f['from']}..{f['to']} {f['ret']:+.0f}/{f['dd']:.0f}/{f['calmar']:.2f}" for f in BF))
    for nm, r in results.items():
        print(f"   {nm:10s} " + " | ".join(f"{f['from']}..{f['to']} {f['ret']:+.0f}/{f['dd']:.0f}/{f['calmar']:.2f}" for f in r["folds"]))

    passed = [k for k, v in results.items() if v["PASS"]]
    print("\nPASSED ALL GATES:", passed or "none")
    print(f"runtime {time.time() - t0:.0f}s")
    top = {f: [{k: (rnd(v) if k in ("train", "sleeve_train") else v) for k, v in r.items()} for r in rows[:25]]
           for f, rows in rows_by_fam.items()}
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(json.dumps({
        "baseline": {**{k: rnd(BS[k]) for k in ("train", "test")}, "years": BS["years"],
                     "folds": [{**f, **rnd(f)} for f in BF],
                     "cost2x": {"train": rnd(st(base2[D.tr])), "test": rnd(st(base2[D.te]))}},
        "grid_sizes": {f: len(r) for f, r in rows_by_fam.items()},
        "top25_per_family_by_train": top, "validated": results, "cash_reference": cash, "passed": passed},
        indent=1, default=str), encoding="utf-8")
    print("Saved", OUTPUT)


if __name__ == "__main__":
    main()
