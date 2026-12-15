#!/usr/bin/env python3
"""AutoPilot v6 research: can any change beat deployed v2 on BOTH return/DD and max DD out of sample?

Baseline = deployed v2 = autopilot_v5_dd_research.run(t4, i4, risk=0.01, heat=0.12)
(EMA50/200 + ADX>20, BTC close vs 4h EMA200 regime, stop 4xATR (max 18%), chandelier 3xATR,
6-bar cooldown after a loss, same-side block after a stop, 1 pyramid add at +1xATR,
1% risk/unit, notional cap 50%/unit, 12% max open risk).

The run() below is a copy of v5 run() with extra knobs; with defaults it reproduces the baseline
exactly (checked at start). Families (each grid picked on TRAIN by return/maxDD, >=30 TRAIN trades):
  1 vol      : new-unit risk x clip(target_vol / realized_vol, 0.5, 1.5); vol = BTC 4h returns or
               the strategy's own returns over the last L bars (annualised, causal).
  2 tp       : close tp_frac of the position once price touches entry +/- tp_k x R (R = initial stop
               distance); fill at the target price, cost charged; rest keeps trailing.
  3 tstop    : exit at close if after ts_n bars price never touched +ts_r x R.
  4 regime   : slower BTC regime clock: BTC daily close vs daily EMA(n) (last completed day),
               or EMA fast>slow cross of BTC on 4h or on daily closes.
  5 asym     : risk multiplier for longs / shorts.
  6 corr     : unit risk = base_risk / (1 + n_open_same_side) ** corr_exp.
  7 turtle   : Turtle System-1 filter (Faith, "Way of the Turtle", 2007): skip a new entry on a coin
               if that coin's previous trade was a winner that closed within skip_win bars.
Validation for each family's TRAIN-best + overall/combos: TEST once, calendar years, 4 equal
consecutive segments of the full history (fixed params, NOT re-optimised per fold), one-step
neighbours on every numeric axis (TRAIN), and 2x COST_PER_SIDE.
Costs, funding, stop-at-trigger fills identical to baseline.
"""
from __future__ import annotations

import itertools
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab
import autopilot_v5_dd_research as v5
from autopilot_v4_research import SYMS, build

COST = lab.COST_PER_SIDE
DAY = 86_400_000
BAR = 4 * 3_600_000
ANN = np.sqrt(6 * 365)
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v6_research.json"
open_risk = v5.open_risk


def run(times, ind, *, risk=0.01, heat=0.12, cost=COST, add_atr=1.0, max_units=2, cap=0.5, cool=6, trail=3.0,
        stop_atr=4.0, vol_src=None, vol_L=90, vol_tgt=0.5, vol_lo=0.5, vol_hi=1.5, tp_k=0.0, tp_frac=0.0,
        ts_n=0, ts_r=1.0, long_mult=1.0, short_mult=1.0, corr_exp=0.0, skip_win=0, btc_vol=None):
    n = len(times)
    pos, blocked, wait = {}, {s: 0 for s in SYMS}, {s: -1 for s in SYMS}
    last_win = {s: -10**9 for s in SYMS}
    eq = 1.0
    rets = np.zeros(n)
    trades = []  # (exit bar, win?)

    def book_heat(i, side=None):
        return sum(open_risk(p, ind[s]["b"][i, 4]) for s, p in pos.items() if side is None or p["side"] == side)

    def side_risk(rk, side, exclude=None):
        m = long_mult if side > 0 else short_mult
        if corr_exp:
            k = sum(1 for s, p in pos.items() if p["side"] == side and s != exclude)
            m /= (1 + k) ** corr_exp
        return rk * m

    for i in range(1, n):
        r = 0.0
        for s in list(pos):
            d, p = ind[s], pos[s]
            b, side, w = d["b"], p["side"], p["w"]
            hi, lo, c, prev = b[i, 2], b[i, 3], b[i, 4], b[i - 1, 4]
            exit_px, stopped = None, False
            if (lo <= p["stop"]) if side > 0 else (hi >= p["stop"]):
                exit_px, stopped = p["stop"], True
                r += w * (side * (exit_px / prev - 1) - cost - side * b[i, 6])
            else:
                done = False
                if tp_k and not p["tp"]:
                    tgt = p["entry"] * (1 + side * tp_k * p["R"])
                    if (hi >= tgt) if side > 0 else (lo <= tgt):
                        wc = w * tp_frac
                        r += wc * (side * (tgt / prev - 1) - cost) + (w - wc) * side * (c / prev - 1) - w * side * b[i, 6]
                        p["w"], p["tp"], done = w - wc, True, True
                if not done:
                    r += w * (side * (c / prev - 1) - side * b[i, 6])
                a = d["atr"][i]
                p["stop"] = max(p["stop"], hi - trail * a) if side > 0 else min(p["stop"], lo + trail * a)
                if ts_n and not p["hit"]:
                    ext = hi if side > 0 else lo
                    if side * (ext / p["entry"] - 1) >= ts_r * p["R"]:
                        p["hit"] = True
                flip = not (d["kl"][i] if side > 0 else d["ks"][i])
                tstop = bool(ts_n) and not p["hit"] and i - p["i0"] >= ts_n
                if flip or tstop:
                    exit_px = c
                    r -= p["w"] * cost
            if exit_px is not None:
                if stopped:
                    blocked[s] = side
                win = side * (exit_px / p["avg"] - 1) >= 0
                if not win:
                    wait[s] = i + cool
                else:
                    last_win[s] = i
                trades.append((i, win))
                del pos[s]
        eq *= 1 + r
        rets[i] = r
        if eq <= 0:
            rets[i] = -1.0
            return rets, trades
        rk = risk
        if vol_src:
            if vol_src == "btc":
                v = btc_vol[vol_L][i]
            else:
                v = float(np.std(rets[max(1, i - vol_L + 1): i + 1]) * ANN) if i > vol_L else np.nan
            if np.isfinite(v) and v > 0:
                rk *= float(np.clip(vol_tgt / v, vol_lo, vol_hi))
        for s, p in list(pos.items()):
            d = ind[s]
            c, a, side = d["b"][i, 4], d["atr"][i], p["side"]
            if not (add_atr and p["units"] < max_units and side * (c - p["last_add"]) >= add_atr * a):
                continue
            dist = min(stop_atr * a / c, 0.18)
            add_w = min(side_risk(rk, side, s) / dist, cap)
            new_stop = c * (1 - side * dist)
            new_stop = max(p["stop"], new_stop) if side > 0 else min(p["stop"], new_stop)
            trial = {**p, "w": p["w"] + add_w, "stop": new_stop}
            h_all = book_heat(i) - open_risk(p, c) + open_risk(trial, c)
            h_dir = book_heat(i, side) - open_risk(p, c) + open_risk(trial, c)
            if h_all > heat or h_dir > 99.0:
                continue
            p.update(w=p["w"] + add_w, units=p["units"] + 1, last_add=c, stop=new_stop,
                     avg=(p["avg"] * p["w"] + c * add_w) / (p["w"] + add_w))
            rets[i] -= add_w * cost
            eq *= 1 - add_w * cost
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
            if skip_win and i - last_win[s] <= skip_win:
                continue
            c = d["b"][i, 4]
            dist = min(stop_atr * d["atr"][i] / c, 0.18)
            w = min(side_risk(rk, want) / dist, cap)
            new = {"side": want, "w": w, "entry": c, "avg": c, "stop": c * (1 - want * dist), "units": 1,
                   "last_add": c, "R": dist, "tp": False, "hit": False, "i0": i}
            if book_heat(i) + open_risk(new, c) > heat:
                continue
            pos[s] = new
            rets[i] -= w * cost
            eq *= 1 - w * cost
    return rets, trades


# ---------- regime variants ----------
def prep(ind):
    for s, d in ind.items():
        c = d["b"][:, 4]
        d["_f"], d["_s"], d["_adx"] = lab.ema(c, 50), lab.ema(c, 200), lab.adx(d["b"][:, 2], d["b"][:, 3], c)


def with_regime(ind, bull, bear):
    out = {}
    for s, d in ind.items():
        kl, ks = (d["_f"] > d["_s"]) & bull, (d["_f"] < d["_s"]) & bear
        el, es = kl & (d["_adx"] > 20), ks & (d["_adx"] > 20)
        el[:200] = es[:200] = False
        out[s] = {**d, "kl": kl, "ks": ks, "el": el, "es": es}
    return out


def regime_arrays(times, btc, mode, a, b=None):
    if mode == "h4_price":
        e = lab.ema(btc, a)
        return btc > e, btc < e
    if mode == "h4_cross":
        f, s = lab.ema(btc, a), lab.ema(btc, b)
        return f > s, f < s
    # daily: closes of completed UTC days, mapped to the 4h bar that completes the day and later bars
    close_t = times + BAR
    end_mask = close_t % DAY == 0
    dc = btc[end_mask]
    if mode == "d_price":
        sig_bull, sig_bear = dc > lab.ema(dc, a), dc < lab.ema(dc, a)
    else:
        f, s = lab.ema(dc, a), lab.ema(dc, b)
        sig_bull, sig_bear = f > s, f < s
    k = np.cumsum(end_mask) - 1  # index of last completed day at each bar (-1 = none)
    bull, bear = np.zeros(len(btc), bool), np.zeros(len(btc), bool)
    ok = k >= 0
    bull[ok], bear[ok] = sig_bull[k[ok]], sig_bear[k[ok]]
    return bull, bear


# ---------- evaluation ----------
def folds(times, rets, nf=4):
    d = v5.to_daily(times, rets)
    days = sorted(d)
    edges = np.linspace(0, len(days), nf + 1).astype(int)
    out = []
    for j in range(nf):
        seg = days[edges[j]:edges[j + 1]]
        s = v5.stats([d[k] for k in seg])
        f = lambda k: datetime.fromtimestamp(k * 86400, timezone.utc).strftime("%Y-%m-%d")
        out.append({"from": f(seg[0]), "to": f(seg[-1]), **s})
    return out


def main():
    t0 = time.time()
    times, ind0 = build(4)
    prep(ind0)
    split_ms = int(lab.SPLIT.timestamp() * 1000)
    split_day = split_ms // DAY
    btc = ind0["BTCUSDT"]["b"][:, 4]
    lr = np.diff(np.log(btc), prepend=np.log(btc[0]))
    btc_vol = {}
    for L in (42, 90, 180, 360):
        cs, cs2 = np.cumsum(lr), np.cumsum(lr ** 2)
        v = np.full(len(lr), np.nan)
        for i in range(L, len(lr)):
            m = (cs[i] - cs[i - L]) / L
            v[i] = np.sqrt(max((cs2[i] - cs2[i - L]) / L - m * m, 0.0)) * ANN
        btc_vol[L] = v
    print(f"BTC 4h realized vol (L=90) TRAIN median {np.nanmedian(btc_vol[90][times < split_ms]):.2f}")

    base_ind = with_regime(ind0, *regime_arrays(times, btc, "h4_price", 200))
    cache_ind = {("h4_price", 200, None): base_ind}

    def get_ind(reg):
        if reg not in cache_ind:
            cache_ind[reg] = with_regime(ind0, *regime_arrays(times, btc, *reg))
        return cache_ind[reg]

    def evaluate(cfg, cost=COST, full=False):
        cfg = dict(cfg)
        reg = cfg.pop("regime", ("h4_price", 200, None))
        rets, trades = run(times, get_ind(reg), cost=cost, btc_vol=btc_vol, **cfg)
        s = v5.summarize(times, rets, split_day)
        s["train_trades"] = sum(1 for i, _ in trades if times[i] < split_ms)
        s["test_trades"] = len(trades) - s["train_trades"]
        if full:
            s["folds"] = folds(times, rets)
        return s

    # reproduce deployed
    ref = v5.summarize(times, v5.run(times, build(4)[1], risk=0.01, heat=0.12), split_day)
    base = evaluate({}, full=True)
    print("DEPLOYED via v5.run :", ref["train"], ref["test"], ref["years"])
    print("DEPLOYED via v6.run :", base["train"], base["test"], base["years"],
          f"trades train {base['train_trades']} test {base['test_trades']}")
    assert ref["train"] == base["train"] and ref["test"] == base["test"], "v6 run() does not reproduce baseline"
    base_2x = evaluate({}, cost=2 * COST)
    print("DEPLOYED at 2x cost :", base_2x["train"], base_2x["test"])

    # families: list of sub-grids, each = (axes ordered dict, categorical fixed kwargs)
    fams = {
        "1 vol": [({"vol_L": (42, 90, 180, 360), "vol_tgt": (0.35, 0.45, 0.55, 0.65, 0.8)}, {"vol_src": "btc"}),
                  ({"vol_L": (42, 90, 180, 360), "vol_tgt": (0.15, 0.2, 0.25, 0.3, 0.4)}, {"vol_src": "port"})],
        "2 tp": [({"tp_frac": (0.25, 1 / 3, 0.5), "tp_k": (1.5, 2.0, 2.5, 3.0, 4.0, 5.0)}, {})],
        "3 tstop": [({"ts_n": (6, 12, 18, 24, 36, 48, 72), "ts_r": (0.5, 1.0, 1.5)}, {})],
        "4 regime": [({"d_len": (50, 100, 150, 200, 250)}, {"_mode": "d_price"}),
                     ({"x_fast": (20, 50, 100), "x_slow": (100, 200, 300)}, {"_mode": "h4_cross"}),
                     ({"x_fast": (10, 20, 50), "x_slow": (50, 100, 200)}, {"_mode": "d_cross"})],
        "5 asym": [({"long_mult": (0.5, 0.75, 1.0, 1.25, 1.5), "short_mult": (0.5, 0.75, 1.0, 1.25, 1.5)}, {})],
        "6 corr": [({"risk": (0.01, 0.0125, 0.015, 0.02, 0.025), "corr_exp": (0.25, 0.5, 0.75, 1.0)}, {})],
        "7 turtle": [({"skip_win": (6, 18, 42, 90, 180, 10**9)}, {})],
    }

    def to_cfg(params, fixed):
        p = {**params, **fixed}
        mode = p.pop("_mode", None)
        if mode == "d_price":
            p["regime"] = ("d_price", p.pop("d_len"), None)
        elif mode in ("h4_cross", "d_cross"):
            p["regime"] = (mode, p.pop("x_fast"), p.pop("x_slow"))
        return p

    def valid(params):
        return not ("x_fast" in params and params["x_fast"] >= params["x_slow"])

    key = lambda r: r["train"]["calmar"] if r["train_trades"] >= 30 else -9
    family_rows, results = {}, {}
    for fam, subs in fams.items():
        rows = []
        for si, (axes, fixed) in enumerate(subs):
            names = list(axes)
            for vals in itertools.product(*axes.values()):
                params = dict(zip(names, vals))
                if not valid(params):
                    continue
                s = evaluate(to_cfg(params, fixed))
                rows.append({"sub": si, "params": params, "fixed": fixed, **s})
        rows.sort(key=key, reverse=True)
        family_rows[fam] = rows
        print(f"\n[{fam}] {len(rows)} configs; top 5 by TRAIN ret/DD:")
        for r in rows[:5]:
            print(f"   {r['fixed']} {r['params']} | TRAIN {r['train']['ret']:+.1f}%/DD{r['train']['dd']:.1f} "
                  f"c{r['train']['calmar']:.2f} n{r['train_trades']} | TEST {r['test']['ret']:+.1f}%/DD{r['test']['dd']:.1f}")

    def neighbours(fam, row):
        axes, fixed = fams[fam][row["sub"]]
        out = []
        for ax, vals in axes.items():
            j = vals.index(row["params"][ax])
            for jj in (j - 1, j + 1):
                if 0 <= jj < len(vals):
                    p = {**row["params"], ax: vals[jj]}
                    if not valid(p):
                        continue
                    hit = next(x for x in family_rows[fam] if x["sub"] == row["sub"] and x["params"] == p)
                    out.append({"params": p, "train": hit["train"]})
        return out

    bt = base["train"]

    def gate(name, cfg, nbrs):
        s = evaluate(cfg, full=True)
        s2 = evaluate(cfg, cost=2 * COST)
        fold_better = sum(1 for a, b in zip(s["folds"], base["folds"]) if a["calmar"] > b["calmar"])
        checks = {
            "train_calmar_gt_base": s["train"]["calmar"] > bt["calmar"],
            "train_dd_le_base": s["train"]["dd"] <= bt["dd"],
            "test_calmar_gt_base": s["test"]["calmar"] > base["test"]["calmar"],
            "test_dd_lt_37.8": s["test"]["dd"] < 37.8,
            "wf_ge_3_of_4": fold_better >= 3,
            "neighbours_beat_base_train": bool(nbrs) and all(n["train"]["calmar"] > bt["calmar"] for n in nbrs),
            "positive_at_2x_cost": s2["train"]["ret"] > 0 and s2["test"]["ret"] > 0,
        }
        res = {"cfg": {k: (list(v) if isinstance(v, tuple) else v) for k, v in cfg.items()}, **s, "cost2x": {"train": s2["train"], "test": s2["test"]},
               "folds_better": fold_better, "neighbours": nbrs, "checks": checks, "PASS": all(checks.values())}
        results[name] = res
        return res

    print("\n=== Family TRAIN-best: TEST (shown once), years, gate ===")
    best_cfgs = {}
    for fam, rows in family_rows.items():
        r = rows[0]
        cfg = to_cfg(r["params"], r["fixed"])
        best_cfgs[fam] = cfg
        g = gate(fam, cfg, neighbours(fam, r))
        print(f"[{fam}] {r['fixed']} {r['params']}\n   TRAIN {g['train']['ret']:+.1f}%/DD{g['train']['dd']:.1f} c{g['train']['calmar']:.2f} "
              f"| TEST {g['test']['ret']:+.1f}%/DD{g['test']['dd']:.1f} c{g['test']['calmar']:.2f} | {g['years']}\n"
              f"   2x cost TRAIN {g['cost2x']['train']['ret']:+.1f}%/DD{g['cost2x']['train']['dd']:.1f} TEST "
              f"{g['cost2x']['test']['ret']:+.1f}%/DD{g['cost2x']['test']['dd']:.1f} | folds better {g['folds_better']}/4\n"
              f"   neighbours TRAIN calmar: {[n['train']['calmar'] for n in g['neighbours']]} (base {bt['calmar']})\n"
              f"   checks: {g['checks']} -> {'PASS' if g['PASS'] else 'fail'}")

    # combos of family-best configs that already pass the TRAIN gate (no re-tuning)
    train_ok = [f for f in best_cfgs if results[f]["train"]["calmar"] > bt["calmar"] and results[f]["train"]["dd"] <= bt["dd"]]
    print("\nFamilies whose TRAIN-best passes TRAIN gate:", train_ok)
    combos = []
    for k in range(2, len(train_ok) + 1):
        for fs in itertools.combinations(train_ok, k):
            cfg = {}
            for f in fs:
                cfg.update(best_cfgs[f])
            s = evaluate(cfg)
            combos.append({"families": fs, "cfg": cfg, **s})
    combos.sort(key=key, reverse=True)
    print(f"{len(combos)} combos; top 5 by TRAIN ret/DD:")
    for c in combos[:5]:
        print(f"   {c['families']} | TRAIN {c['train']['ret']:+.1f}%/DD{c['train']['dd']:.1f} c{c['train']['calmar']:.2f}")

    # overall TRAIN-best among family bests and combos
    pool = [(f, best_cfgs[f], results[f]["train"]["calmar"] if results[f]["train_trades"] >= 30 else -9) for f in best_cfgs]
    pool += [("combo " + "+".join(c["families"]), c["cfg"], key(c)) for c in combos]
    name, cfg, _ = max(pool, key=lambda x: x[2])
    print(f"\n=== Overall TRAIN-best: {name} ===")
    if name.startswith("combo"):
        # neighbourhood for combo: union of each member family's neighbours, others fixed at their best
        fs = name[6:].split("+")
        nbrs = []
        for f in fs:
            r = family_rows[f][0]
            for nb in neighbours(f, r):
                c2 = dict(cfg)
                c2.update(to_cfg(nb["params"], r["fixed"]))
                nbrs.append({"params": nb["params"], "family": f, "train": evaluate(c2)["train"]})
        g = gate(name, cfg, nbrs)
    else:
        g = results[name]
    print(f"   TRAIN {g['train']['ret']:+.1f}%/DD{g['train']['dd']:.1f} | TEST {g['test']['ret']:+.1f}%/DD{g['test']['dd']:.1f} | {g['years']}")
    print(f"   checks: {g['checks']} -> {'PASS' if g['PASS'] else 'fail'}")

    print("\n=== Walk-forward segments (fixed params; ret%/DD%/calmar) ===")
    show = ["baseline"] + list(results)
    for nm in show:
        fl = base["folds"] if nm == "baseline" else results[nm]["folds"]
        print(f"   {nm:28s} " + " | ".join(f"{x['from'][:7]}..{x['to'][:7]} {x['ret']:+.0f}/{x['dd']:.0f}/{x['calmar']:.2f}" for x in fl))

    # Post-hoc sensitivity of the vol family (added AFTER seeing TEST; informational only, not used to select)
    print("\n=== Post-hoc sensitivity, vol family (port), outside the original grid; NOT used for selection ===")
    sens = []
    for cfg in ([{"risk": 0.0125}, {"risk": 0.015}]
                + [{"vol_src": "port", "vol_L": L, "vol_tgt": tg} for L in (360, 540, 720) for tg in (0.4, 0.5, 0.6)]
                + [{"vol_src": "port", "vol_L": 360, "vol_tgt": 0.4, "vol_lo": lo, "vol_hi": hi}
                   for lo, hi in ((0.5, 1.0), (0.5, 1.25), (0.75, 1.5), (0.25, 1.5), (0.5, 2.0))]):
        s = evaluate(cfg)
        sens.append({"cfg": cfg, "train": s["train"], "test": s["test"]})
        print(f"   {cfg} | TRAIN {s['train']['ret']:+.1f}%/DD{s['train']['dd']:.1f} c{s['train']['calmar']:.2f} "
              f"| TEST {s['test']['ret']:+.1f}%/DD{s['test']['dd']:.1f} c{s['test']['calmar']:.2f}")

    passed = [k for k, v in results.items() if v["PASS"]]
    print("\nPASSED ALL GATES:", passed or "none")
    print(f"runtime {time.time() - t0:.0f}s")
    ser = lambda rows: [{k: v for k, v in r.items()} for r in rows]
    OUTPUT.write_text(json.dumps({"baseline": base, "baseline_2x_cost": {"train": base_2x["train"], "test": base_2x["test"]},
                                  "families": {f: ser(r) for f, r in family_rows.items()},
                                  "combos": [{**c, "cfg": {k: (list(v) if isinstance(v, tuple) else v) for k, v in c["cfg"].items()}} for c in combos],
                                  "validated": results, "overall_train_best": name, "passed": passed,
                                  "posthoc_vol_sensitivity": sens},
                                 indent=1, default=str), encoding="utf-8")
    print("Saved", OUTPUT)


if __name__ == "__main__":
    main()
