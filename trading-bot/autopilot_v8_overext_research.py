#!/usr/bin/env python3
"""AutoPilot v8 research: does skipping/delaying NEW entries when price is already overextended in the
trade direction (SHORT after a deep drop, LONG after a pump) beat deployed V2 out of sample?

Pre-registered rules: .agents/tasks/autopilot-no-short-bottom/backtest-plan.md (grids, selection, gate).
Harness = copy of autopilot_v6_research.run() core (EMA50/200 + ADX>20, BTC close vs 4h EMA200 regime,
stop 4xATR capped at max_dist, chandelier 3xATR, 6-bar cooldown after a loss, same-side block after a stop,
1 pyramid add at +1xATR, 1% risk/unit, notional cap 50%/unit, 12% max open risk), plus:
  max_dist : stop-distance cap; exchange leverage enters only here as min(18%, 0.9/lev)
  block    : {sym: (block_long, block_short)} from overext_filter.block_masks; gates only the first unit,
             a blocked bar sets no state, so the coin re-checks every bar ("delay until not overextended")
  gap_fill : stress only, stop fills at the bar open when the open is already beyond the stop
Self-check before any filter run: no-filter run == autopilot_v6_research.run() and == BASE_LEV
(autopilot_v2.BACKTEST_LEV at 855e57a, before the filter went live).
Families (each with "off" = baseline): ema_dist, rsi, move, extreme, pullback, 93 configs, run at 20x and 5x.
Selection on TRAIN only: calmar (ret/maxDD), >= 30 TRAIN positions; family best incl. "off";
THE candidate = best family best. Gate (20x candidate vs 20x baseline, TEST): calmar >= base,
maxDD <= base, bad entries < base, no ruin, maxDD < 46%.
Usage: python3 autopilot_v8_overext_research.py
       python3 autopilot_v8_overext_research.py --case BNBUSDT 2026-12-16T12:00   (bar open, UTC)
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

import autopilot_v5_dd_research as v5
import autopilot_v6_research as v6
import overext_filter
import strategy_lab as lab
from autopilot_v4_research import SYMS, build

COST = lab.COST_PER_SIDE
DAY = 86_400_000
BAR = 4 * 3_600_000
INITIAL = v5.INITIAL
LEVS = (5, 8, 10, 15, 20)
BASE_LEV = [{"lev": 5, "ret": 189.1, "dd": 37.8, "train_ret": 144.8, "train_dd": 23.8},
            {"lev": 8, "ret": 192.4, "dd": 37.8, "train_ret": 129.7, "train_dd": 27.7},
            {"lev": 10, "ret": 202.6, "dd": 38.1, "train_ret": 135.3, "train_dd": 31.1},
            {"lev": 15, "ret": 199.1, "dd": 44.2, "train_ret": 85.6, "train_dd": 40.5},
            {"lev": 20, "ret": 258.3, "dd": 50.0, "train_ret": -4.8, "train_dd": 49.8}]
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_v8_overext_research.json"
open_risk = v5.open_risk

FAMILIES = ("ema_dist", "rsi", "move", "extreme", "pullback")
GRID = ([{"kind": "ema_dist", "n": n, "k": k} for n in (20, 50) for k in (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0)]
        + [{"kind": "rsi", "lo": lo} for lo in (20, 25, 30, 35, 40)]
        + [{"kind": "move", "n": n, "k": k} for n in (6, 18, 42, 90, 180) for k in (0.03, 0.05, 0.08, 0.12, 0.20, 0.30)]
        + [{"kind": "extreme", "n": n, "k": k} for n in (6, 18, 42) for k in (0.5, 1.0, 1.5, 2.0)]
        + [{"kind": "pullback", "n": n, "L": L, "p": p} for n in (20, 50) for L in (1, 3, 6, 12) for p in (0, 0.5, 1.0, 2.0)])
assert len(GRID) == 93


def lev_dist(lev):
    return min(0.18, 0.9 / lev)


def run(times, ind, *, max_dist=0.18, block=None, gap_fill=False, cost=COST, risk=0.01, heat=0.12, add_atr=1.0,
        max_units=2, cap=0.5, cool=6, trail=3.0, stop_atr=4.0):
    n = len(times)
    pos, blocked, wait = {}, {s: 0 for s in SYMS}, {s: -1 for s in SYMS}
    eq = 1.0
    rets = np.zeros(n)
    trades = []

    def book_heat(i):
        return sum(open_risk(p, ind[s]["b"][i, 4]) for s, p in pos.items())

    for i in range(1, n):
        r, eq0 = 0.0, eq
        for s in list(pos):
            d, p = ind[s], pos[s]
            b, side, w = d["b"], p["side"], p["w"]
            hi, lo, c, prev = b[i, 2], b[i, 3], b[i, 4], b[i - 1, 4]
            exit_px, stopped = None, False
            if (lo <= p["stop"]) if side > 0 else (hi >= p["stop"]):
                exit_px, stopped = p["stop"], True
                if gap_fill and ((b[i, 1] < p["stop"]) if side > 0 else (b[i, 1] > p["stop"])):
                    exit_px = b[i, 1]
                rp = w * (side * (exit_px / prev - 1) - cost - side * b[i, 6])
            else:
                rp = w * (side * (c / prev - 1) - side * b[i, 6])
                a = d["atr"][i]
                p["stop"] = max(p["stop"], hi - trail * a) if side > 0 else min(p["stop"], lo + trail * a)
                if not (d["kl"][i] if side > 0 else d["ks"][i]):
                    exit_px = c
                    rp -= w * cost
            r += rp
            p["pnl"] += rp * eq0
            if exit_px is not None:
                if stopped:
                    blocked[s] = side
                if side * (exit_px / p["avg"] - 1) < 0:
                    wait[s] = i + cool
                trades.append({"s": s, "side": side, "i0": p["i0"], "i1": i, "entry": p["entry"], "exit": exit_px,
                               "R0": p["R0"], "pnl": p["pnl"], "stopped": stopped, "units": p["units"]})
                del pos[s]
        eq *= 1 + r
        rets[i] = r
        if eq <= 0:
            rets[i] = -1.0
            return rets, trades
        for s, p in list(pos.items()):
            d = ind[s]
            c, a, side = d["b"][i, 4], d["atr"][i], p["side"]
            if not (add_atr and p["units"] < max_units and side * (c - p["last_add"]) >= add_atr * a):
                continue
            dist = min(stop_atr * a / c, max_dist)
            add_w = min(risk / dist, cap)
            new_stop = c * (1 - side * dist)
            new_stop = max(p["stop"], new_stop) if side > 0 else min(p["stop"], new_stop)
            trial = {**p, "w": p["w"] + add_w, "stop": new_stop}
            if book_heat(i) - open_risk(p, c) + open_risk(trial, c) > heat:
                continue
            p.update(w=p["w"] + add_w, units=p["units"] + 1, last_add=c, stop=new_stop,
                     avg=(p["avg"] * p["w"] + c * add_w) / (p["w"] + add_w))
            rets[i] -= add_w * cost
            p["pnl"] -= add_w * cost * eq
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
            if block is not None and block[s][0 if want > 0 else 1][i]:
                continue
            c = d["b"][i, 4]
            dist = min(stop_atr * d["atr"][i] / c, max_dist)
            w = min(risk / dist, cap)
            new = {"side": want, "w": w, "entry": c, "avg": c, "stop": c * (1 - want * dist), "units": 1,
                   "last_add": c, "R0": dist, "i0": i, "pnl": -w * cost * eq}
            if book_heat(i) + open_risk(new, c) > heat:
                continue
            pos[s] = new
            rets[i] -= w * cost
            eq *= 1 - w * cost
    return rets, trades


def split_ms():
    return int(lab.SPLIT.timestamp() * 1000)


def self_check(times, ind):
    sd = split_ms() // DAY
    ref = v5.summarize(times, v6.run(times, ind)[0], sd)
    rets, trades = run(times, ind, max_dist=0.18)
    got = v5.summarize(times, rets, sd)
    assert got == ref, f"run(max_dist=0.18) != v6.run: {got} vs {ref}"
    assert len(trades) == 1762, f"expected 1762 positions, got {len(trades)}"
    want = {r["lev"]: r for r in BASE_LEV}
    for lev in LEVS:
        s = v5.summarize(times, run(times, ind, max_dist=lev_dist(lev))[0], sd)
        row = {"lev": lev, "ret": s["test"]["ret"], "dd": s["test"]["dd"],
               "train_ret": s["train"]["ret"], "train_dd": s["train"]["dd"]}
        assert row == want[lev], f"BACKTEST_LEV mismatch at {lev}x: {row} vs {want[lev]}"


def masks(ind, cfg):
    return {s: overext_filter.block_masks(d["b"][:, 2], d["b"][:, 3], d["b"][:, 4], **cfg) for s, d in ind.items()}


def incident_flags(ind):
    """(long_like, short_like) per symbol: 30-day move >= +/-20% and close within 0.5 ATR of the 6-bar extreme."""
    out = {}
    for s, d in ind.items():
        b, a = d["b"], np.maximum(d["atr"], 1e-12)
        c = b[:, 4]
        m = np.full(len(c), np.nan)
        m[180:] = c[180:] / c[:-180] - 1
        near_lo = (c - lab.rolling_min(b[:, 3], 6)) / a <= 0.5
        near_hi = (lab.rolling_max(b[:, 2], 6) - c) / a <= 0.5
        out[s] = ((m >= 0.20) & near_hi, (m <= -0.20) & near_lo)
    return out


def first_unit_r(t):
    return t["side"] * (t["exit"] / t["entry"] - 1) / t["R0"]


def window_trades(trades, times, test):
    sm = split_ms()
    return [t for t in trades if (times[t["i0"]] >= sm) == test]


def evaluate(rets, trades, times, ind, inc=None):
    inc = inc if inc is not None else incident_flags(ind)
    summ = v5.summarize(times, rets, split_ms() // DAY)
    out = {}
    for name, test in (("train", False), ("test", True)):
        st = summ[name]
        tw = window_trades(trades, times, test)
        win = sum(t["pnl"] for t in tw if t["pnl"] > 0)
        loss = -sum(t["pnl"] for t in tw if t["pnl"] < 0)
        bad = [t for t in tw if first_unit_r(t) <= -0.5]
        ii = [t for t in tw if inc[t["s"]][0 if t["side"] > 0 else 1][t["i0"]]]
        out[name] = {**st, "end_usd": round(INITIAL * (1 + st["ret"] / 100), 1), "positions": len(tw),
                     "win_rate": round(100 * sum(t["pnl"] > 0 for t in tw) / len(tw), 1) if tw else 0.0,
                     "pf": round(win / loss, 2) if loss else None,
                     "bad": len(bad), "bad_pct": round(100 * len(bad) / len(tw), 1) if tw else 0.0,
                     "stop_loss": sum(1 for t in tw if t["stopped"] and t["pnl"] < 0),
                     "incident": len(ii), "incident_bad": sum(1 for t in ii if first_unit_r(t) <= -0.5),
                     "incident_short": sum(1 for t in ii if t["side"] < 0),
                     "incident_r": round(float(np.mean([first_unit_r(t) for t in ii])), 2) if ii else None}
    out["ruined"] = bool((np.cumprod(1 + rets) <= 0).any())
    out["years"] = summ["years"]
    out["folds"] = v6.folds(times, rets)
    return out


def buy_hold(times, ind):
    sm = split_ms()
    out = {}
    for name, syms in (("equal_weight_10", SYMS), ("btc_only", ("BTCUSDT",))):
        for win, lo, hi in (("train", 0, int(np.searchsorted(times, sm))), ("test", int(np.searchsorted(times, sm)), len(times))):
            v = np.mean([ind[s]["b"][lo:hi, 4] / ind[s]["b"][lo, 4] for s in syms], axis=0) * (1 - COST)
            r = np.empty(hi - lo)
            r[0] = -COST
            r[1:] = v[1:] / v[:-1] - 1
            d = v5.to_daily(times[lo:hi], r)
            st = v5.stats([d[k] for k in sorted(d)])
            out.setdefault(name, {})[win] = {**st, "end_usd": round(INITIAL * (1 + st["ret"] / 100), 1)}
    return out


def score(e):
    return e["train"]["calmar"] if e["train"]["positions"] >= 30 else -9


def gate(cand, base):
    if cand is None:
        return {"candidate_exists": False}, False
    ct, bt = cand["test"], base["test"]
    g = {"1_test_calmar_ge_base": ct["calmar"] >= bt["calmar"],
         "2_test_dd_le_base": ct["dd"] <= bt["dd"],
         "3_test_bad_lt_base": ct["bad"] < bt["bad"],
         "4_no_ruin": not cand["ruined"],
         "5_test_dd_lt_46": ct["dd"] < 46.0}
    return g, all(g.values())


def lev_rows(times, ind, block):
    sd = split_ms() // DAY
    out = []
    for lev in LEVS:
        s = v5.summarize(times, run(times, ind, max_dist=lev_dist(lev), block=block)[0], sd)
        out.append({"lev": lev, "ret": s["test"]["ret"], "dd": s["test"]["dd"],
                    "train_ret": s["train"]["ret"], "train_dd": s["train"]["dd"]})
    return out


def cfg_name(cfg):
    if cfg is None:
        return "off (baseline)"
    return cfg["kind"] + "(" + ", ".join(f"{k}={v}" for k, v in cfg.items() if k != "kind") + ")"


HEAD = (f"{'':34s} {'win':5s} {'ret%':>7s} {'$end':>7s} {'DD%':>5s} {'r/DD':>5s} {'pos':>4s} {'win%':>5s} "
        f"{'PF':>5s} {'bad':>4s} {'bad%':>5s} {'stopL':>5s} {'inc':>4s} {'incBad':>6s} {'incR':>5s}")


def show(name, e, windows=("train", "test")):
    for w in windows:
        x = e[w]
        print(f"{name[:34]:34s} {w:5s} {x['ret']:+7.1f} {x['end_usd']:7.1f} {x['dd']:5.1f} {x['calmar']:5.2f} "
              f"{x.get('positions', 0):4d} {x.get('win_rate', 0):5.1f} {x.get('pf') or 0:5.2f} {x.get('bad', 0):4d} "
              f"{x.get('bad_pct', 0):5.1f} {x.get('stop_loss', 0):5d} {x.get('incident', 0):4d} "
              f"{x.get('incident_bad', 0):6d} {x['incident_r'] if x.get('incident_r') is not None else float('nan'):5.2f}")


def main():
    t0 = time.time()
    times, ind = build(4)
    self_check(times, ind)
    print("self-check OK (v6 baseline 1762 positions, BACKTEST_LEV 5/8/10/15/20x reproduced)")
    inc = incident_flags(ind)
    ev = lambda rr: evaluate(rr[0], rr[1], times, ind, inc)
    mk = [masks(ind, cfg) for cfg in GRID]
    bh = buy_hold(times, ind)
    print("\n=== Buy-and-hold (1x, one entry cost, no funding, restarted per window) ===")
    for k, v in bh.items():
        for w in ("train", "test"):
            print(f"   {k:16s} {w:5s} ret {v[w]['ret']:+.1f}%  ${v[w]['end_usd']:.1f}  DD {v[w]['dd']:.1f}%  r/DD {v[w]['calmar']:.2f}")
    out = {"buy_hold": bh, "grid_size": len(GRID), "lev": {}}
    cand_cfg = {}
    for lev in (20, 5):
        md = lev_dist(lev)
        base = ev(run(times, ind, max_dist=md))
        rows = [{"cfg": cfg, **ev(run(times, ind, max_dist=md, block=mk[j]))} for j, cfg in enumerate(GRID)]
        print(f"\n=== {lev}x (stop cap {md * 100:.1f}%) | all configs by TRAIN r/DD (>=30 TRAIN positions) ===")
        print(HEAD)
        show("off (baseline)", base, ("train",))
        for r in sorted(rows, key=score, reverse=True):
            show(cfg_name(r["cfg"]), r, ("train",))
        fam_best = {}
        for fam in FAMILIES:
            best = max((r for r in rows if r["cfg"]["kind"] == fam), key=score)
            fam_best[fam] = best if score(best) > score(base) else None
        live = [r for r in fam_best.values() if r is not None]
        cand = max(live, key=score) if live else None
        cand_cfg[lev] = cand["cfg"] if cand else None
        print(f"\n--- {lev}x: baseline, family bests (TRAIN-selected; TEST shown, never used to rank) ---")
        print(HEAD)
        show("baseline", base)
        for fam, r in fam_best.items():
            show(f"[{fam}] " + (cfg_name(r["cfg"]) if r else "off wins"), r or base)
        print(f"THE {lev}x candidate: {cfg_name(cand_cfg[lev])}")
        g, ok = gate(cand, base)
        print(f"gate ({lev}x candidate vs {lev}x baseline, TEST): " + ", ".join(f"{k}={v}" for k, v in g.items())
              + f" -> {'PASS' if ok else 'FAIL'}")
        info = {"base_cost2x": ev(run(times, ind, max_dist=md, cost=2 * COST)),
                "base_gap_fill": ev(run(times, ind, max_dist=md, gap_fill=True))}
        if cand:
            cm = masks(ind, cand["cfg"])
            info["cand_cost2x"] = ev(run(times, ind, max_dist=md, block=cm, cost=2 * COST))
            info["cand_gap_fill"] = ev(run(times, ind, max_dist=md, block=cm, gap_fill=True))
            info["cand_backtest_lev"] = lev_rows(times, ind, cm)
        if lev == 5 and cand_cfg[20]:
            info["cand20_at_5x"] = ev(run(times, ind, max_dist=md, block=masks(ind, cand_cfg[20])))
        print(f"\n--- {lev}x information only (not in the gate) ---")
        print(HEAD)
        for k in ("base_cost2x", "base_gap_fill", "cand_cost2x", "cand_gap_fill", "cand20_at_5x"):
            if k in info:
                show(k, info[k])
        for k in ("baseline", "candidate"):
            e = base if k == "baseline" else cand
            if e:
                print(f"   folds {k:9s} " + " | ".join(f"{x['from'][:7]}..{x['to'][:7]} {x['ret']:+.0f}/{x['dd']:.0f}/{x['calmar']:.2f}"
                                                     for x in e["folds"]))
        if "cand_backtest_lev" in info:
            print("   candidate BACKTEST_LEV rows:", info["cand_backtest_lev"])
        print(f"   ruined: baseline {base['ruined']}, candidate {cand['ruined'] if cand else None}")
        out["lev"][str(lev)] = {"max_dist": md, "baseline": base, "rows": rows,
                                "family_best": {f: (r["cfg"] if r else None) for f, r in fam_best.items()},
                                "candidate": cand, "gate": g, "PASS": ok, "info": info}
    decision = "KEEP" if out["lev"]["20"]["PASS"] else "no variant beats the baseline; live code unchanged"
    out["decision"] = decision
    print(f"\nDECISION (20x gate): {decision}")
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print("Saved", OUTPUT, f"| runtime {time.time() - t0:.0f}s")


def case(sym, iso):
    import requests
    t_open = int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp() * 1000)
    try:
        r = requests.get("https://fapi.binance.com/fapi/v1/klines", timeout=15,
                         params={"symbol": sym, "interval": "4h", "limit": 1000, "endTime": t_open + BAR - 1})
        r.raise_for_status()
        k = np.array([[float(x) for x in row[:5]] for row in r.json()])
        if not len(k) or int(k[-1, 0]) != t_open:
            raise ValueError("bar not found")
    except Exception as e:  # noqa: BLE001
        print(f"case check unavailable ({e})")
        return
    h, l, c = k[:, 2], k[:, 3], k[:, 4]
    a = np.maximum(lab.atr(h, l, c), 1e-12)
    print(f"=== case {sym} 4h bar open {iso} UTC, close {c[-1]} ({len(c)} bars) ===")
    for n in (20, 50):
        print(f"   ext vs EMA{n}: {(c[-1] - lab.ema(c, n)[-1]) / a[-1]:+.2f} ATR")
    print(f"   RSI14: {lab.rsi(c, 14)[-1]:.1f}")
    for n in (6, 42, 180):
        print(f"   {n}-bar move: " + (f"{(c[-1] / c[-1 - n] - 1) * 100:+.1f}%" if len(c) > n else "n/a"))
    print(f"   distance to 6-bar low: {(c[-1] - l[-6:].min()) / a[-1]:.2f} ATR")
    try:
        saved = json.loads(OUTPUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("   run without --case first to get the candidates")
        return
    for lev in ("20", "5"):
        cand = saved["lev"][lev]["candidate"]
        if not cand:
            print(f"   {lev}x candidate: none (off wins) -> SHORT not blocked")
            continue
        bs = overext_filter.block_masks(h, l, c, **cand["cfg"])[1]
        print(f"   {lev}x candidate {cfg_name(cand['cfg'])}: blocks SHORT = {bool(bs[-1])}")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--case":
        case(sys.argv[2], sys.argv[3])
    else:
        main()
