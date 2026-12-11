#!/usr/bin/env python3
"""Portfolio/risk sensitivity for the proposed one-switch Trend AutoPilot.

Signal parameters are fixed from Strategy Lab. The TRAIN window chooses only
how many concurrent slots to use; TEST is then evaluated once. Reports $200
outcomes at 1x/2x/3x to make the return/drawdown trade-off explicit.
"""
from __future__ import annotations
import json
from pathlib import Path

import numpy as np
import strategy_lab as lab

INITIAL = 200.0
PARAMS = dict(fast=20, slow=100, adx_min=20, btc_ma=200)
SLOTS = (1, 2, 3, 5, 10)
OUTPUT = Path(__file__).resolve().parent / "reports" / "autopilot_200.json"


def metrics(bar, times, leverage=1.0):
    r = bar * leverage
    eq = INITIAL * np.cumprod(1 + r)
    peak = np.maximum.accumulate(eq)
    dd = 1 - eq / peak
    years = (times[-1] - times[0]) / (365.25 * 86_400_000)
    sd = r.std()
    return {
        "leverage": leverage,
        "ending_equity_usd": round(float(eq[-1]), 2),
        "profit_usd": round(float(eq[-1] - INITIAL), 2),
        "return_pct": round(float((eq[-1] / INITIAL - 1) * 100), 2),
        "cagr_pct": round(float((eq[-1] / INITIAL) ** (1 / years) - 1) * 100, 2),
        "max_drawdown_pct": round(float(dd.max() * 100), 2),
        "max_drawdown_usd": round(float((peak - eq).max()), 2),
        "sharpe": round(float(r.mean() / sd * np.sqrt(6 * 365)), 2) if sd else 0,
    }


def build_portfolio(frames, slots):
    symbols = list(lab.SYMBOLS)
    n = min(len(frames[s]) for s in symbols)
    btc = frames["BTCUSDT"][-n:]
    btc_ok = btc[:, 4] > lab.ema(btc[:, 4], PARAMS["btc_ma"])
    closes, funding, signal, strength = [], [], [], []
    for symbol in symbols:
        b = frames[symbol][-n:]
        c = b[:, 4]
        fast, slow = lab.ema(c, PARAMS["fast"]), lab.ema(c, PARAMS["slow"])
        x = lab.adx(b[:, 2], b[:, 3], c)
        signal.append((fast > slow) & (x > PARAMS["adx_min"]) & btc_ok)
        strength.append(x + np.maximum(fast / slow - 1, 0) * 100)
        closes.append(c)
        funding.append(b[:, 6])
    signal, strength = np.vstack(signal), np.vstack(strength)
    weights = np.zeros_like(strength)
    for i in range(max(PARAMS["slow"], PARAMS["btc_ma"]), n):
        eligible = np.flatnonzero(signal[:, i])
        if len(eligible):
            chosen = eligible[np.argsort(strength[eligible, i])[-slots:]]
            weights[chosen, i] = 1 / slots
    closes, funding = np.vstack(closes), np.vstack(funding)
    price = np.zeros_like(closes)
    price[:, 1:] = closes[:, 1:] / closes[:, :-1] - 1
    held = np.zeros_like(weights)
    held[:, 1:] = weights[:, :-1]
    turnover = np.abs(np.diff(weights, axis=1, prepend=np.zeros((len(symbols), 1)))).sum(axis=0)
    gross = (held * price).sum(axis=0)
    funding_drag = (held * funding).sum(axis=0)
    fee = np.roll(turnover, 1) * lab.COST_PER_SIDE
    fee[0] = 0
    net = gross - funding_drag - fee
    return frames[symbols[0]][-n:, 0], net, weights, gross, funding_drag, fee


def main():
    data = {s: lab.attach_funding(lab.load_symbol(s, True), lab.load_funding(s, True)) for s in lab.SYMBOLS}
    frames = {s: lab.resample(b, 4) for s, b in data.items()}
    split_ms = lab.SPLIT.timestamp() * 1000
    candidates = []
    cache = {}
    for slots in SLOTS:
        times, bar, weights, gross, funding, fee = build_portfolio(frames, slots)
        k = int(np.searchsorted(times, split_ms))
        train = metrics(bar[:k], times[:k])
        test = metrics(bar[k - 1:], times[k - 1:])
        candidates.append({"slots": slots, "train": train, "test": test})
        cache[slots] = (times, bar, weights, gross, funding, fee, k)
    chosen = max(candidates, key=lambda x: x["train"]["sharpe"])["slots"]
    times, bar, weights, gross, funding, fee, k = cache[chosen]
    scenarios = [metrics(bar[k - 1:], times[k - 1:], lev) for lev in (1.0, 2.0, 3.0)]
    report = {
        "strategy": "EMA20/100 + ADX20 + BTC EMA200, strongest signals",
        "initial_equity_usd": INITIAL,
        "train_chosen_slots": chosen,
        "slot_candidates": candidates,
        "test_leverage_scenarios": scenarios,
        "test_average_exposure_pct": round(float(weights[:, k - 1:].sum(axis=0).mean() * 100), 2),
        "test_costs": {
            "fee_slippage_drag_pct_additive": round(float(fee[k - 1:].sum() * 100), 2),
            "funding_drag_pct_additive": round(float(funding[k - 1:].sum() * 100), 2),
        },
        "warning": "2x/3x are sensitivity scenarios, not profit guarantees; liquidation and execution outages are not modeled.",
    }
    OUTPUT.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
