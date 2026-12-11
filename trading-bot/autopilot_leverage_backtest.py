#!/usr/bin/env python3
"""Intrabar stop/liquidation-aware leverage test for Trend AutoPilot.

Each of 10 symbols receives 10% isolated margin. Signals are fixed before this
experiment (EMA20/100 + ADX20 + BTC EMA200, long-only). Stop distance is selected
on TRAIN only for each leverage, then evaluated once on TEST. Fees, slippage and
funding are included. Stop fills are modeled at the stop price (no gap beyond it),
so live results may be worse.
"""
from __future__ import annotations
import json
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab

INITIAL = 200.0
LEVERAGES = tuple(range(1, 11))
STOP_CHOICES = (0.03, 0.04, 0.05, 0.06, 0.08)
SLOT_MARGIN_WEIGHT = 0.10
PARAMS = dict(fast=20, slow=100, adx_min=20, btc_ma=200)
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_leverage.json"


def signals(frames):
    n = min(len(frame) for frame in frames.values())
    btc = frames["BTCUSDT"][-n:]
    btc_ok = btc[:, 4] > lab.ema(btc[:, 4], PARAMS["btc_ma"])
    result = {}
    for symbol, raw in frames.items():
        b = raw[-n:]
        close = b[:, 4]
        fast, slow = lab.ema(close, PARAMS["fast"]), lab.ema(close, PARAMS["slow"])
        strength = lab.adx(b[:, 2], b[:, 3], close)
        sig = (fast > slow) & (strength > PARAMS["adx_min"]) & btc_ok
        sig[:max(PARAMS["slow"], PARAMS["btc_ma"])] = False
        result[symbol] = sig
    return n, result


def simulate(frames, sigs, leverage, stop_pct):
    """Return portfolio bar returns and execution counts.

    A stopped symbol cannot re-enter until its strategy signal first turns off.
    This prevents repeatedly buying a falling market while a stale signal remains.
    """
    n = min(len(frame) for frame in frames.values())
    returns = np.zeros(n)
    stopped_count = entries = exits = 0
    for symbol, raw in frames.items():
        b = raw[-n:]
        sig = sigs[symbol]
        close, low, funding = b[:, 4], b[:, 3], b[:, 6]
        active = False
        blocked = False
        entry = stop = 0.0
        for i in range(1, n):
            if not sig[i]:
                blocked = False
            if active:
                # Position was held during this bar. Check the low before close.
                if low[i] <= stop:
                    move = stop / close[i - 1] - 1
                    returns[i] += SLOT_MARGIN_WEIGHT * leverage * (
                        move - lab.COST_PER_SIDE - funding[i]
                    )
                    active = False
                    blocked = True
                    stopped_count += 1
                    exits += 1
                else:
                    move = close[i] / close[i - 1] - 1
                    returns[i] += SLOT_MARGIN_WEIGHT * leverage * (move - funding[i])
                    if not sig[i]:
                        returns[i] -= SLOT_MARGIN_WEIGHT * leverage * lab.COST_PER_SIDE
                        active = False
                        exits += 1
            if not active and sig[i] and not blocked:
                active = True
                entry = close[i]
                stop = entry * (1 - stop_pct)
                returns[i] -= SLOT_MARGIN_WEIGHT * leverage * lab.COST_PER_SIDE
                entries += 1
    return returns, {"entries": entries, "exits": exits, "stops": stopped_count}


def metrics(values, times):
    equity = INITIAL * np.cumprod(1 + values)
    peak = np.maximum.accumulate(equity)
    dd = 1 - equity / peak
    years = (times[-1] - times[0]) / (365.25 * 86_400_000)
    sd = values.std()
    ruined = bool((equity <= 0).any())
    return {
        "ending_equity_usd": round(float(equity[-1]), 2),
        "profit_usd": round(float(equity[-1] - INITIAL), 2),
        "return_pct": round(float((equity[-1] / INITIAL - 1) * 100), 2),
        "cagr_pct": round(float(((equity[-1] / INITIAL) ** (1 / years) - 1) * 100), 2) if equity[-1] > 0 else -100,
        "max_drawdown_pct": round(float(dd.max() * 100), 2),
        "max_drawdown_usd": round(float((peak - equity).max()), 2),
        "sharpe": round(float(values.mean() / sd * np.sqrt(6 * 365)), 2) if sd else 0,
        "ruined": ruined,
    }


def monthly(times, values):
    groups = OrderedDict()
    for timestamp, value in zip(times, values):
        key = datetime.fromtimestamp(timestamp / 1000, timezone.utc).strftime("%Y-%m")
        groups.setdefault(key, []).append(value)
    equity = INITIAL
    rows = []
    for key, vals in groups.items():
        ret = float(np.prod(1 + np.asarray(vals)) - 1)
        before = equity
        equity *= 1 + ret
        rows.append({"month": key, "return_pct": round(ret * 100, 2),
                     "pnl_usd": round(equity - before, 2), "end_equity": round(equity, 2)})
    return rows


def main():
    data = {s: lab.attach_funding(lab.load_symbol(s, True), lab.load_funding(s, True)) for s in lab.SYMBOLS}
    frames = {s: lab.resample(b, 4) for s, b in data.items()}
    n, sigs = signals(frames)
    times = frames[lab.SYMBOLS[0]][-n:, 0]
    split = int(np.searchsorted(times, lab.SPLIT.timestamp() * 1000))
    results = []
    for leverage in LEVERAGES:
        candidates = []
        cache = {}
        for stop in STOP_CHOICES:
            values, counts = simulate(frames, sigs, leverage, stop)
            train = metrics(values[:split], times[:split])
            candidates.append({"stop_pct": stop * 100, "train": train})
            cache[stop] = (values, counts)
        # Avoid selecting a spectacular but untradeable TRAIN curve: maximize
        # Sharpe, then prefer the lower drawdown if scores tie.
        selected = max(candidates, key=lambda row: (row["train"]["sharpe"], -row["train"]["max_drawdown_pct"]))
        stop = selected["stop_pct"] / 100
        values, counts = cache[stop]
        test_values, test_times = values[split:], times[split:]
        results.append({
            "leverage": leverage,
            "selected_stop_pct": selected["stop_pct"],
            "train": selected["train"],
            "test": metrics(test_values, test_times),
            "executions_full_window": counts,
            "test_monthly": monthly(test_times, test_values),
            "train_stop_candidates": candidates,
        })
    report = {
        "initial_equity_usd": INITIAL,
        "test_window": f"{datetime.fromtimestamp(times[split]/1000, timezone.utc):%Y-%m-%d} -> {datetime.fromtimestamp(times[-1]/1000, timezone.utc):%Y-%m-%d}",
        "portfolio": "10 isolated slots x 10% margin; unused slots remain cash",
        "strategy": "EMA20/100 + ADX20 + BTC EMA200; stopped symbol waits for signal reset",
        "results": results,
        "limitations": [
            "Stop is assumed filled at its trigger; gaps/latency can make live losses larger.",
            "Maintenance margin tiers and exchange outages are not modeled.",
            "Past results do not guarantee future profit.",
        ],
    }
    OUTPUT.write_text(json.dumps(report, indent=2), encoding="utf-8")
    for row in results:
        test = row["test"]
        print(f"{row['leverage']:>2}x stop {row['selected_stop_pct']:.0f}% | TEST ${test['ending_equity_usd']:.2f} "
              f"({test['return_pct']:+.2f}%) DD {test['max_drawdown_pct']:.2f}% stops {row['executions_full_window']['stops']}")
    print(f"Saved {OUTPUT}")


if __name__ == "__main__":
    main()
