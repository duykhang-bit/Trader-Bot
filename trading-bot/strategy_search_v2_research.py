#!/usr/bin/env python3
"""Strategy search, round 2 (continues strategy_search_research.py; data, costs, funding and stats reused
from there unchanged).

NEW mandatory rule: every candidate trades ONE BAR AFTER its signal. Weights are decided on the close of
daily bar t (data up to t only), the order is placed at the close of bar t+1 and the position is held over
bar t+2 (`delay1`). Cost lab.COST_PER_SIDE on every change of notional, funding on held notional.

Families (one per direction of the brief):
  F8  BAB robust (direction 1): BTC beta over Wb days, optional Vasicek shrinkage toward 1, long k lowest /
      short k highest beta (25 alts, BTC excluded), legs 1/beta-scaled (beta-neutral) or inverse-vol
      (dollar-neutral), rebalance every R days, turnover band b (a held coin stays while its rank is within
      k+b of its leg's end).
  F9  low idiosyncratic volatility (Ang-Hodrick-Xing-Zhang 2006): std of BTC-residual daily returns over N days.
  F10 short-term reversal (Jegadeesh 1990, Lehmann 1990) on L-day vol-scaled returns, L in 1..5.
  F11 funding-rate carry: mean funding over N days; long lowest / short highest (coins without a funding
      file are excluded from this ranking).
  F12 abnormal turnover (Datar-Naik-Radcliffe 1998): mean dollar volume N days / 90 days; long lowest.
  F13 equal-weight composite of cross-sectional z-scores of F8..F12 signals (windows = each family's TRAIN-best).
  F14 portfolio: (1-w) x AutoPilot v2 daily returns + w x best market-neutral sleeve (by TRAIN ret/DD).
F9..F13 are dollar-neutral, inverse-vol inside each leg, 0.5 gross per leg, universe 26 coins.

Protocol: select on TRAIN (< 2025-07-01) only: objective TRAIN ret/maxDD with >= 100 TRAIN trades. TEST is
computed for the grid but only the TRAIN-best's TEST is reported (grid rows in JSON keep TRAIN only plus a
years-all-positive flag used by the neighbour rule).
Strict gate (all): delay 1 bar; TEST ret > 0 and TEST ret/DD >= 1.5; years 2023..2026 all > 0; TEST > 0 at
3x cost; >= 75% one-step neighbours TRAIN-profitable AND >= 60% of neighbours with all four years > 0;
TEST > 0 after removing its single best month.
Portfolio gate (F14): combined TEST ret/DD > 5.0 and TEST DD < 37.8% and all years > 0 and the neighbour
rule on w.

Run: nice python3 strategy_search_v2_research.py F8 [F9 ...]
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_search_research as S

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "reports" / "strategy_search_research.json"
LOG = ROOT / "reports" / "strategy_search_log.md"
COST, DAY, SPLIT_MS, YEARS = S.COST, S.DAY, S.SPLIT_MS, S.YEARS
fmt = S.fmt


# ───────────────────────── execution ─────────────────────────
def delay1(W):
    return np.vstack([np.zeros((1, W.shape[1])), W[:-1]])


def run(D, W, cost=COST):
    return S.run_weights(D, delay1(W), cost)


# ───────────────────────── signals ─────────────────────────
def beta_stats(D, cache, Wb):
    """BTC beta over Wb days, its squared standard error, and residual std (all from data up to t)."""
    key = ("bstats", Wb)
    if key not in cache:
        lr = cache["lr"]
        T, N = lr.shape
        B, SE2, RV = (np.full((T, N), np.nan) for _ in range(3))
        for t in range(Wb, T):
            y, x = lr[t - Wb + 1:t + 1], lr[t - Wb + 1:t + 1, 0]
            ok = np.isfinite(y).all(0)
            xm = x - x.mean()
            sxx = xm @ xm
            b = (xm[:, None] * (y - y.mean(0))).sum(0) / sxx
            res = (y - y.mean(0)) - b * xm[:, None]
            s2 = (res ** 2).sum(0) / (Wb - 2)
            B[t] = np.where(ok, b, np.nan)
            SE2[t] = np.where(ok, s2 / sxx, np.nan)
            RV[t] = np.where(ok, np.sqrt(s2), np.nan)
        cache[key] = (B, SE2, RV)
    return cache[key]


def beta_signal(D, cache, Wb, shrink):
    B, SE2, _ = beta_stats(D, cache, Wb)
    B = B.copy()
    if shrink == "vasicek":  # Vasicek (1973): w = prior var / (prior var + se^2), prior mean 1
        alt = B[:, 1:]
        pv = np.nanvar(alt, axis=1, keepdims=True)
        w = pv / (pv + SE2)
        B = w * B + (1 - w) * 1.0
    B[:, 0] = np.nan  # BTC is the factor
    return B


def ivol_signal(D, cache, N):
    return beta_stats(D, cache, N)[2]


def rev_signal(D, cache, L):
    c = D["c"]
    s = np.full_like(c, np.nan)
    s[L:] = (c[L:] / c[:-L] - 1) / (cache["vol30"][L:] * np.sqrt(L))
    return s


def carry_signal(D, cache, N):
    f = D["f"].copy()
    f[~np.isfinite(D["c"])] = np.nan
    f[:, ~cache["fund_ok"]] = np.nan
    s = np.full_like(f, np.nan)
    for t in range(N - 1, len(f)):
        w = f[t - N + 1:t + 1]
        ok = np.isfinite(w).all(0)
        s[t, ok] = w[:, ok].mean(0)
    return s


def turnover_signal(D, cache, N):
    dv = D["v"] * D["c"]
    s = np.full_like(dv, np.nan)
    for t in range(89, len(dv)):
        long_ = dv[t - 89:t + 1]
        ok = np.isfinite(long_).all(0)
        s[t, ok] = np.log(dv[t - N + 1:t + 1, ok].mean(0) / long_[:, ok].mean(0))
    return s


def zscore(s):
    m = np.nanmean(s, axis=1, keepdims=True)
    sd = np.nanstd(s, axis=1, keepdims=True)
    with np.errstate(invalid="ignore", divide="ignore"):
        return (s - m) / np.where(sd > 0, sd, np.nan)


# ───────────────────────── book ─────────────────────────
def book(D, score, sig, k, R, band=0, wt="ivol", beta=None):
    """Long the k lowest-score coins, short the k highest. Rebalance every R days. Band b: a coin already held
    stays in its leg while its rank is within k+b of that end; free slots are filled by best ranks.
    wt="ivol": inverse-vol inside each leg, 0.5 gross per leg. wt="beta": legs scaled 1/mean(beta), equal
    weight inside, gross 1.0 (beta-neutral, Frazzini-Pedersen)."""
    c = D["c"]
    T, N = c.shape
    W = np.zeros_like(c)
    cur = np.zeros(N)
    for t in range(T):
        if t % R == 0:
            ok = np.isfinite(score[t]) & np.isfinite(sig[t]) & (sig[t] > 0)
            if wt == "beta":
                ok &= np.isfinite(beta[t])
            new = np.zeros(N)
            n = int(ok.sum())
            if n >= 2 * k + 2:
                idx = np.where(ok)[0]
                order = idx[np.argsort(score[t, idx])]
                b = band if n >= 2 * (k + band) + 2 else 0
                legs = []
                for cand, held in ((order, cur > 0), (order[::-1], cur < 0)):
                    keep = [j for j in cand[:k + b] if held[j]][:k]
                    fill = [j for j in cand if j not in keep][:k - len(keep)]
                    legs.append(np.array(keep + fill, int))
                lo, hi = legs
                if wt == "ivol":
                    for leg, sgn in ((lo, 1.0), (hi, -1.0)):
                        iv = 1 / sig[t, leg]
                        new[leg] = sgn * 0.5 * iv / iv.sum()
                else:
                    bl, bh = beta[t, lo].mean(), beta[t, hi].mean()
                    if bl > 0.05 and bh > 0.05:
                        new[lo], new[hi] = (1 / bl) / k, -(1 / bh) / k
                        new /= np.abs(new).sum()
            cur = new
        W[t] = np.where(np.isfinite(c[t]), cur, 0.0)
    return W


# ───────────────────────── families ─────────────────────────
def fam_f8():
    axes = {"Wb": (30, 60, 90, 120, 180), "k": (3, 5, 7), "R": (1, 7), "band": (0, 2),
            "shrink": ("none", "vasicek"), "wt": ("beta", "ivol")}

    def weights(D, cache, p):
        B = beta_signal(D, cache, p["Wb"], p["shrink"])
        return book(D, B, cache["vol30"], p["k"], p["R"], p["band"], p["wt"], B)
    return "bab_robust_delay1", axes, weights


def simple_family(name, sigfn, win_axis, wins):
    axes = {win_axis: wins, "k": (3, 5, 7), "R": (1, 7), "band": (0, 2)}

    def weights(D, cache, p):
        key = (name, p[win_axis])
        if key not in cache:
            cache[key] = sigfn(D, cache, p[win_axis])
        return book(D, cache[key], cache["vol30"], p["k"], p["R"], p["band"])
    return name, axes, weights


def fam_f9():
    return simple_family("low_ivol_delay1", ivol_signal, "N", (14, 30, 60, 90))


def fam_f10():
    fam = simple_family("st_reversal_delay1", rev_signal, "L", (1, 2, 3, 5))
    fam[1]["R"] = (1, 3)
    return fam


def fam_f11():
    return simple_family("funding_carry_delay1", carry_signal, "N", (1, 3, 7, 14, 30))


def fam_f12():
    return simple_family("abnormal_turnover_delay1", turnover_signal, "N", (3, 7, 14, 30))


def fam_f13(store):
    """Composite of the five signals at each family's TRAIN-best window (F8 uses its TRAIN-best Wb/shrink)."""
    v2 = store["v2"]
    p8 = v2["F8"]["best"]
    win = {"F9": v2["F9"]["best"]["N"], "F10": v2["F10"]["best"]["L"], "F11": v2["F11"]["best"]["N"],
           "F12": v2["F12"]["best"]["N"]}
    train_pos = [f for f in ("F8", "F9", "F10", "F11", "F12") if v2[f]["train"]["ret"] > 0]
    axes = {"k": (3, 5, 7), "R": (1, 7), "band": (0, 2), "set": ("all5", "train_positive")}

    def weights(D, cache, p):
        if "zs" not in cache:
            cache["zs"] = {"F8": zscore(beta_signal(D, cache, p8["Wb"], p8["shrink"])),
                           "F9": zscore(ivol_signal(D, cache, win["F9"])),
                           "F10": zscore(rev_signal(D, cache, win["F10"])),
                           "F11": zscore(carry_signal(D, cache, win["F11"])),
                           "F12": zscore(turnover_signal(D, cache, win["F12"]))}
        use = list(cache["zs"]) if p["set"] == "all5" else train_pos
        Z = np.stack([cache["zs"][f] for f in use])
        cnt = np.isfinite(Z).sum(0)
        with np.errstate(invalid="ignore"):
            comp = np.where(cnt >= min(3, len(use)), np.nanmean(Z, 0), np.nan)
        return book(D, comp, cache["vol30"], p["k"], p["R"], p["band"])
    meta = {"windows": win, "F8_beta": {"Wb": p8["Wb"], "shrink": p8["shrink"]}, "train_positive_set": train_pos}
    return "composite_zscore_delay1", axes, weights, meta


# ───────────────────────── evaluation ─────────────────────────
def months_of(d):
    m = {}
    for k in sorted(d):
        key = datetime.fromtimestamp(k * 86400, timezone.utc).strftime("%Y-%m")
        m[key] = (1 + m.get(key, 0.0)) * (1 + d[k]) - 1
    return m


def test_month_stats(d):
    sd = SPLIT_MS // DAY
    te = {k: v for k, v in d.items() if k >= sd}
    mo = months_of(te)
    best_m = max(mo, key=mo.get)
    tot = S.stats([te[k] for k in sorted(te)])["ret"]
    ex = S.stats([te[k] for k in sorted(te)
                  if datetime.fromtimestamp(k * 86400, timezone.utc).strftime("%Y-%m") != best_m])
    return {"months_positive": f"{sum(v > 0 for v in mo.values())}/{len(mo)}", "best_month": best_m,
            "best_month_ret": round(mo[best_m] * 100, 1),
            "best_month_share_of_test": round(mo[best_m] * 100 / tot, 2) if tot > 0 else None,
            "test_ex_best_month": ex, "months": {m: round(v * 100, 2) for m, v in mo.items()}}


def years_pos(s):
    return all(s["years"][y]["ret"] > 0 for y in YEARS)


def neighbours_of(axes, best, lookup):
    out = []
    for ax, vals in axes.items():
        j = vals.index(best[ax])
        for jj in (j - 1, j + 1):
            if 0 <= jj < len(vals):
                p = {**best, ax: vals[jj]}
                out.append({"params": p, **lookup[json.dumps(p, sort_keys=True)]})
    return out


def search(fid, name, axes, weights, D, cache, base_d, meta=None):
    key = lambda r: r["train"]["calmar"] if r["train_trades"] >= 100 else -9 + r["train"]["calmar"] / 1e3
    rows, lookup = [], {}
    t0 = time.time()
    for vals in itertools.product(*axes.values()):
        p = dict(zip(axes, vals))
        s, _ = S.summarize(D["t"], *run(D, weights(D, cache, p)))
        row = {"params": p, "train": s["train"], "train_trades": s["train_trades"], "years_all_pos": years_pos(s)}
        rows.append(row)
        lookup[json.dumps(p, sort_keys=True)] = {"train": s["train"], "train_trades": s["train_trades"],
                                                 "years_all_pos": row["years_all_pos"]}
    rows.sort(key=key, reverse=True)
    print(f"\n[{fid} {name}] {len(rows)} configs in {time.time() - t0:.0f}s; top 5 by TRAIN ret/DD (>=100 trades):")
    for r in rows[:5]:
        print(f"   {r['params']} | TRAIN {fmt(r['train'])} c{r['train']['calmar']:.2f} n{r['train_trades']}")
    best = rows[0]["params"]
    W = weights(D, cache, best)
    s, d = S.summarize(D["t"], *run(D, W))
    s3, _ = S.summarize(D["t"], *run(D, W, 3 * COST))
    nb = neighbours_of(axes, best, lookup)
    nb_tr = sum(x["train"]["ret"] > 0 for x in nb)
    nb_yr = sum(x["years_all_pos"] for x in nb)
    ms = test_month_stats(d)
    checks = {"delay_1_bar": True,
              "test_ret_gt_0": s["test"]["ret"] > 0,
              "test_ret_dd_ge_1.5": s["test"]["calmar"] >= 1.5,
              "all_years_positive": years_pos(s),
              "test_positive_3x_cost": s3["test"]["ret"] > 0,
              "nbrs_75pct_train_profitable": bool(nb) and nb_tr / len(nb) >= 0.75,
              "nbrs_60pct_all_years_positive": bool(nb) and nb_yr / len(nb) >= 0.60,
              "test_positive_ex_best_month": ms["test_ex_best_month"]["ret"] > 0}
    grid_tr_pos = sum(r["train"]["ret"] > 0 for r in rows)
    grid_yr_pos = sum(r["years_all_pos"] for r in rows)
    res = {"family": name, "n_configs": len(rows), "best": best, "meta": meta or {},
           "train": s["train"], "test": s["test"], "years": s["years"], "train_trades": s["train_trades"],
           "test_trades": s["test_trades"], "cost3x": {"train": s3["train"], "test": s3["test"]},
           "neighbours": nb, "neighbours_train_profitable": f"{nb_tr}/{len(nb)}",
           "neighbours_all_years_positive": f"{nb_yr}/{len(nb)}", "test_months": ms,
           "grid_train_profitable": f"{grid_tr_pos}/{len(rows)}", "grid_all_years_positive": f"{grid_yr_pos}/{len(rows)}",
           "corr_autopilot_v2_test": S.corr(d, base_d, True), "checks": checks, "PASS": all(checks.values()),
           "grid_train_only": rows, "run_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
    print(f"=== {fid} TRAIN-best {best}")
    print(f"   TRAIN {fmt(s['train'])} c{s['train']['calmar']} n{s['train_trades']} | TEST {fmt(s['test'])} "
          f"c{s['test']['calmar']} n{s['test_trades']}")
    print("   years " + " ".join(f"{y}:{fmt(s['years'][y])}" for y in YEARS))
    print(f"   3x cost TEST {fmt(s3['test'])} | nbrs TRAIN+ {nb_tr}/{len(nb)}, nbrs all-years+ {nb_yr}/{len(nb)} | "
          f"grid TRAIN+ {grid_tr_pos}/{len(rows)}, grid all-years+ {grid_yr_pos}/{len(rows)}")
    print(f"   TEST months+ {ms['months_positive']}, best {ms['best_month']} {ms['best_month_ret']:+.1f}% "
          f"(share {ms['best_month_share_of_test']}), TEST ex-best-month {fmt(ms['test_ex_best_month'])}")
    print(f"   corr AutoPilot v2 (TEST) {res['corr_autopilot_v2_test']}")
    print(f"   checks {checks} -> {'PASS' if res['PASS'] else 'FAIL'}")
    return res, d


def portfolio(store, sleeves, base_d):
    """F14: (1-w) AutoPilot v2 + w sleeve, daily rebalanced blend. Sleeve = family-best with highest TRAIN
    ret/DD among F8..F13; w picked on TRAIN ret/DD."""
    cands = {f: store["v2"][f] for f in sleeves}
    sid = max(cands, key=lambda f: cands[f]["train"]["calmar"])
    sd_ = sleeves[sid]
    ks = sorted(set(base_d) & set(sd_))
    sp = SPLIT_MS // DAY
    ws = (0.2, 0.3, 0.4, 0.5)
    rows = {}
    for w in ws:
        comb = {k: (1 - w) * base_d[k] + w * sd_[k] for k in ks}
        tr = S.stats([comb[k] for k in ks if k < sp])
        te = S.stats([comb[k] for k in ks if k >= sp])
        yrs = {}
        for y in YEARS:
            lo = int(datetime(y, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
            hi = int(datetime(y + 1, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
            yrs[y] = S.stats([comb[k] for k in ks if lo <= k < hi])
        rows[w] = {"w": w, "train": tr, "test": te, "years": yrs, "comb": comb}
    best_w = max(ws, key=lambda w: rows[w]["train"]["calmar"])
    b = rows[best_w]
    j = ws.index(best_w)
    nb = [rows[ws[i]] for i in (j - 1, j + 1) if 0 <= i < len(ws)]
    nb_tr = sum(x["train"]["ret"] > 0 for x in nb)
    nb_yr = sum(years_pos(x) for x in nb)
    base_te = S.stats([base_d[k] for k in ks if k >= sp])
    ms = test_month_stats(b["comb"])
    checks = {"test_ret_dd_gt_autopilot_5.0": b["test"]["calmar"] > 5.0,
              "test_dd_lt_37.8": b["test"]["dd"] < 37.8, "all_years_positive": years_pos(b),
              "nbrs_75pct_train_profitable": nb_tr / len(nb) >= 0.75,
              "nbrs_60pct_all_years_positive": nb_yr / len(nb) >= 0.60}
    print(f"\n[F14 portfolio] sleeve {sid} ({cands[sid]['family']} {cands[sid]['best']}), AutoPilot v2 TEST {fmt(base_te)}")
    for w in ws:
        r = rows[w]
        print(f"   w={w}: TRAIN {fmt(r['train'])} c{r['train']['calmar']} | (TEST shown for chosen w only)")
    print(f"=== F14 TRAIN-best w={best_w}: TRAIN {fmt(b['train'])} TEST {fmt(b['test'])} c{b['test']['calmar']}")
    print("   years " + " ".join(f"{y}:{fmt(b['years'][y])}" for y in YEARS))
    print(f"   nbrs TRAIN+ {nb_tr}/{len(nb)} all-years+ {nb_yr}/{len(nb)} | TEST months+ {ms['months_positive']} "
          f"best {ms['best_month']} {ms['best_month_ret']:+.1f}% share {ms['best_month_share_of_test']} "
          f"ex-best {fmt(ms['test_ex_best_month'])}")
    print(f"   checks {checks} -> {'PASS' if all(checks.values()) else 'FAIL'}")
    strip = lambda r: {k: v for k, v in r.items() if k != "comb"}
    return {"family": "portfolio_autopilot_v2_plus_sleeve", "n_configs": len(ws), "sleeve": sid,
            "sleeve_params": cands[sid]["best"], "best": {"w": best_w}, "train": b["train"], "test": b["test"],
            "years": b["years"], "autopilot_v2_test": base_te, "neighbours": [strip(x) for x in nb],
            "neighbours_train_profitable": f"{nb_tr}/{len(nb)}", "neighbours_all_years_positive": f"{nb_yr}/{len(nb)}",
            "test_months": ms, "train_by_w": {str(w): rows[w]["train"] for w in ws}, "checks": checks,
            "PASS": all(checks.values()), "run_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}


def log_row(fid, r):
    ms = r["test_months"]
    yrs = "/".join(f"{r['years'][y]['ret']:+.1f}" for y in YEARS)
    if fid == "F14":
        return (f"| {fid} | {r['family']} (sleeve {r['sleeve']}) | {r['n_configs']} | w={r['best']['w']} | "
                f"{fmt(r['train'])} | {fmt(r['test'])} (c{r['test']['calmar']}) | {yrs} | - | "
                f"{r['neighbours_train_profitable']} / {r['neighbours_all_years_positive']} | {ms['months_positive']} | "
                f"{ms['best_month']} {ms['best_month_ret']:+.1f}% (share {ms['best_month_share_of_test']}) / "
                f"{fmt(ms['test_ex_best_month'])} | {'**PASS**' if r['PASS'] else 'FAIL: ' + ', '.join(k for k, v in r['checks'].items() if not v)} |")
    return (f"| {fid} | {r['family']} | {r['n_configs']} | {r['best']} | {fmt(r['train'])} (n{r['train_trades']}) | "
            f"{fmt(r['test'])} (c{r['test']['calmar']}) | {yrs} | {fmt(r['cost3x']['test'])} | "
            f"{r['neighbours_train_profitable']} / {r['neighbours_all_years_positive']} | {ms['months_positive']} | "
            f"{ms['best_month']} {ms['best_month_ret']:+.1f}% (share {ms['best_month_share_of_test']}) / "
            f"{fmt(ms['test_ex_best_month'])} | {'**PASS**' if r['PASS'] else 'FAIL: ' + ', '.join(k for k, v in r['checks'].items() if not v)} |")


def diagnostics(D, cache, base_d, store):
    """POST-HOC checks of the two gate passes (F11 standalone, F14 portfolio). Informational only:
    nothing here is used to choose parameters."""
    out = {}
    _, axes, wfn = fam_f11()
    p = store["v2"]["F11"]["best"]
    W = wfn(D, cache, p)
    sp = SPLIT_MS // DAY

    def show(label, bar, ent):
        s, d = S.summarize(D["t"], bar, ent)
        out[label] = {"train": s["train"], "test": s["test"], "years": s["years"]}
        print(f"   {label:40s} TRAIN {fmt(s['train'])} TEST {fmt(s['test'])} c{s['test']['calmar']} | "
              + " ".join(f"{y}:{s['years'][y]['ret']:+.1f}" for y in YEARS))
        return d

    print("\n=== F11 post-hoc diagnostics (NOT used for selection) ===", p)
    show("as selected (delay 1 day)", *run(D, W))
    show("delay 2 days", *run(D, delay1(W)))
    show("2x cost", *run(D, W, 2 * COST))
    show("3x cost", *run(D, W, 3 * COST))
    show("price P&L only (funding not paid/received)", *run({**D, "f": np.zeros_like(D["f"])}, W))
    show("long leg only", *run(D, np.maximum(W, 0)))
    show("short leg only", *run(D, np.minimum(W, 0)))
    # funding carry earned by the book (sum over time of -held*f) vs total
    held = delay1(delay1(W))
    fund = -(held * D["f"]).sum(1)
    tr, te = D["t"] < SPLIT_MS, D["t"] >= SPLIT_MS
    print(f"   funding received, simple sum: TRAIN {fund[tr].sum() * 100:+.1f}% TEST {fund[te].sum() * 100:+.1f}%")
    out["funding_simple_sum_pct"] = {"train": round(float(fund[tr].sum() * 100), 2),
                                     "test": round(float(fund[te].sum() * 100), 2)}
    grid = []
    for vals in itertools.product(*axes.values()):
        q = dict(zip(axes, vals))
        s, _ = S.summarize(D["t"], *run(D, wfn(D, cache, q)))
        grid.append({"params": q, "train": s["train"], "test": s["test"], "years_all_pos": years_pos(s)})
    print(f"   whole grid ({len(grid)}): TRAIN+ {sum(g['train']['ret'] > 0 for g in grid)}, TEST+ "
          f"{sum(g['test']['ret'] > 0 for g in grid)}, TEST ret/DD>=1.5 {sum(g['test']['calmar'] >= 1.5 for g in grid)}, "
          f"all years+ {sum(g['years_all_pos'] for g in grid)}")
    tp = [g for g in grid if g["train"]["ret"] > 0]
    print(f"   among TRAIN-profitable configs: TEST+ {sum(g['test']['ret'] > 0 for g in tp)}/{len(tp)}, "
          f"median TEST ret {np.median([g['test']['ret'] for g in tp]):+.1f}%")
    out["F11_grid_test_posthoc"] = grid

    print("\n=== F14 post-hoc diagnostics ===")
    d8 = S.summarize(D["t"], *run(D, fam_f8()[2](D, cache, store["v2"]["F8"]["best"])))[1]
    d8x3 = S.summarize(D["t"], *run(D, fam_f8()[2](D, cache, store["v2"]["F8"]["best"]), 3 * COST))[1]
    d11 = S.summarize(D["t"], *run(D, W))[1]
    ks = sorted(set(base_d) & set(d8))
    w = store["v2"]["F14"]["best"]["w"]

    def blend(label, sd_, w, rebalance=True):
        if rebalance:
            v = [(1 - w) * base_d[k] + w * sd_[k] for k in ks]
        else:  # two separate accounts, never rebalanced
            ea = np.cumprod([1 + base_d[k] for k in ks])
            es = np.cumprod([1 + sd_[k] for k in ks])
            eq = (1 - w) * ea + w * es
            v = list(np.diff(np.concatenate([[1.0], eq])) / np.concatenate([[1.0], eq[:-1]]))
        kk = np.array(ks)
        vv = np.array(v)
        # NB: for the non-rebalanced case TEST starts from the account mix reached at the split date
        te = S.stats(vv[kk >= sp])
        yrs = {}
        for y in YEARS:
            lo = int(datetime(y, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
            hi = int(datetime(y + 1, 1, 1, tzinfo=timezone.utc).timestamp() // 86400)
            yrs[y] = S.stats(vv[(kk >= lo) & (kk < hi)])
        out[label] = {"train": S.stats(vv[kk < sp]), "test": te, "years": yrs}
        print(f"   {label:48s} TRAIN {fmt(out[label]['train'])} TEST {fmt(te)} c{te['calmar']} | "
              + " ".join(f"{y}:{yrs[y]['ret']:+.1f}" for y in YEARS))

    for ww in (0.2, 0.3, 0.4, 0.5):
        blend(f"AP v2 + F8 w={ww} (TEST all w, post-hoc)", d8, ww)
    blend(f"AP v2 + F8 w={w}, sleeve at 3x cost", d8x3, w)
    blend(f"AP v2 + F8 w={w}, never rebalanced", d8, w, rebalance=False)
    for ww in (0.2, 0.3, 0.4, 0.5):
        blend(f"AP v2 + F11 w={ww} (alternative sleeve)", d11, ww)
    print(f"   corr TEST daily: AP-F8 {S.corr(base_d, d8, True)}, AP-F11 {S.corr(base_d, d11, True)}, "
          f"F8-F11 {S.corr(d8, d11, True)}")
    store["v2_posthoc_diagnostics"] = out


def main():
    fams = sys.argv[1:] or ["F8", "F9", "F10", "F11", "F12", "F13", "F14"]
    grid, X, fund_ok = S.load_universe()
    t, D = S.resample(grid, X, 24)
    D["t"] = t
    v, lr = S.vol(D)
    cache = {"vol30": v, "lr": lr, "fund_ok": fund_ok}
    base_d = S.baseline_daily()
    store = json.loads(OUT.read_text())
    if fams == ["diag"]:
        diagnostics(D, cache, base_d, store)
        OUT.write_text(json.dumps(store, indent=1, default=str), encoding="utf-8")
        return
    store.setdefault("v2", {})
    makers = {"F8": fam_f8, "F9": fam_f9, "F10": fam_f10, "F11": fam_f11, "F12": fam_f12}
    sleeves = {}
    lines = []
    for f in fams:
        if f in makers:
            name, axes, weights = makers[f]()
            res, d = search(f, name, axes, weights, D, cache, base_d)
        elif f == "F13":
            name, axes, weights, meta = fam_f13(store)
            res, d = search(f, name, axes, weights, D, cache, base_d, meta)
        elif f == "F14":
            for g in ("F8", "F9", "F10", "F11", "F12", "F13"):
                if g in store["v2"] and g not in sleeves:
                    p = store["v2"][g]["best"]
                    if g == "F13":
                        _, _, wfn, _ = fam_f13(store)
                    else:
                        _, _, wfn = makers[g]()
                    sleeves[g] = S.summarize(D["t"], *run(D, wfn(D, cache, p)))[1]
            res, d = portfolio(store, sleeves, base_d), None
        else:
            raise SystemExit(f"unknown family {f}")
        if d is not None:
            sleeves[f] = d
        store["v2"][f] = res
        OUT.write_text(json.dumps(store, indent=1, default=str), encoding="utf-8")
        lines.append(log_row(f, res))
    print("\n".join(lines))
    print("Saved", OUT)


if __name__ == "__main__":
    main()
