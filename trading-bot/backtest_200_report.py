#!/usr/bin/env python3
"""Detailed $200 report for the fixed EMA+ADX+BTC-filter Strategy Lab winner.

Uses the same cached Binance futures 4h data, walk-forward TEST window, funding,
fees and slippage as strategy_lab.py. No new parameter search occurs here.
"""
from __future__ import annotations

import json
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

import strategy_lab as lab

INITIAL_EQUITY = 200.0
PARAMS = dict(fast=20, slow=100, adx_min=20, btc_ma=200)
OUTPUT = Path(__file__).resolve().parent / "reports" / "backtest_200.json"


def period_key(ms: float, fmt: str) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime(fmt)


def grouped_returns(times: np.ndarray, returns: np.ndarray, fmt: str) -> list[dict]:
    grouped: OrderedDict[str, list[float]] = OrderedDict()
    for timestamp, value in zip(times, returns):
        grouped.setdefault(period_key(timestamp, fmt), []).append(float(value))
    result = []
    running = INITIAL_EQUITY
    for key, values in grouped.items():
        ret = float(np.prod(1 + np.asarray(values)) - 1)
        start = running
        running *= 1 + ret
        result.append({
            "period": key,
            "return_pct": round(ret * 100, 3),
            "pnl_usd": round(running - start, 2),
            "end_equity": round(running, 2),
        })
    return result


def main():
    data = {
        symbol: lab.attach_funding(
            lab.load_symbol(symbol, True), lab.load_funding(symbol, True)
        )
        for symbol in lab.SYMBOLS
    }
    frames = {symbol: lab.resample(rows, 4) for symbol, rows in data.items()}
    btc = frames["BTCUSDT"]
    cut = lab.SPLIT.timestamp() * 1000

    all_net, all_gross, all_fee, all_funding = [], [], [], []
    trade_rows = []
    times = None
    active_counts = None
    for symbol, bars in frames.items():
        k = int(np.searchsorted(bars[:, 0], cut))
        pos = lab.strat_ema_adx_btc(bars, btc=btc, **PARAMS)
        selected = bars[k - 1:]
        selected_pos = pos[k - 1:]
        net, trades = lab.simulate(selected, selected_pos)

        close = selected[:, 4]
        price_ret = np.zeros(len(close))
        price_ret[1:] = close[1:] / close[:-1] - 1
        held = np.zeros(len(close))
        held[1:] = selected_pos[:-1]
        turnover = np.abs(np.diff(selected_pos, prepend=0))
        gross = held * price_ret
        fee = np.roll(turnover, 1) * lab.COST_PER_SIDE
        funding = held * selected[:, 6]
        gross[0] = fee[0] = funding[0] = 0

        all_net.append(net)
        all_gross.append(gross)
        all_fee.append(fee)
        all_funding.append(funding)
        trade_rows.extend({"symbol": symbol, "closed_ms": t, "return": r} for t, r in trades)
        if times is None:
            times = selected[:, 0]
            active_counts = (selected_pos > 0).astype(int)
        else:
            active_counts += (selected_pos > 0).astype(int)

    n = min(map(len, all_net))
    times = times[-n:]
    net = np.vstack([x[-n:] for x in all_net]).mean(axis=0)
    gross = np.vstack([x[-n:] for x in all_gross]).mean(axis=0)
    fees = np.vstack([x[-n:] for x in all_fee]).mean(axis=0)
    funding = np.vstack([x[-n:] for x in all_funding]).mean(axis=0)
    active_counts = active_counts[-n:]

    equity = INITIAL_EQUITY * np.cumprod(1 + net)
    peaks = np.maximum.accumulate(equity)
    dd = 1 - equity / peaks
    max_dd_i = int(np.argmax(dd))
    peak_i = int(np.argmax(equity[:max_dd_i + 1])) if max_dd_i else 0

    daily = grouped_returns(times, net, "%Y-%m-%d")
    monthly = grouped_returns(times, net, "%Y-%m")
    yearly = grouped_returns(times, net, "%Y")
    day_returns = np.array([item["return_pct"] for item in daily])
    month_returns = np.array([item["return_pct"] for item in monthly])
    trades = np.array([row["return"] for row in trade_rows])

    total_return = equity[-1] / INITIAL_EQUITY - 1
    years = (times[-1] - times[0]) / (365.25 * 86_400_000)
    exposure = float(active_counts.mean() / len(lab.SYMBOLS))
    report = {
        "strategy": "EMA20/EMA100 + ADX20 + BTC EMA200 filter, 4h, long-only",
        "params": PARAMS,
        "symbols": list(lab.SYMBOLS),
        "test_window": f"{period_key(times[0], '%Y-%m-%d')} -> {period_key(times[-1], '%Y-%m-%d')}",
        "assumptions": {
            "initial_equity_usd": INITIAL_EQUITY,
            "leverage": "1x portfolio",
            "allocation": "$20 per symbol across 10 symbols; unused allocation stays cash",
            "round_trip_fee_slippage_pct": round(lab.COST_PER_SIDE * 2 * 100, 3),
            "funding_modeled": True,
            "compounding": True,
        },
        "summary": {
            "ending_equity_usd": round(float(equity[-1]), 2),
            "net_profit_usd": round(float(equity[-1] - INITIAL_EQUITY), 2),
            "total_return_pct": round(float(total_return * 100), 2),
            "cagr_pct": round(float((equity[-1] / INITIAL_EQUITY) ** (1 / years) - 1) * 100, 2),
            "max_drawdown_pct": round(float(dd[max_dd_i] * 100), 2),
            "max_drawdown_usd": round(float(peaks[max_dd_i] - equity[max_dd_i]), 2),
            "drawdown_peak_date": period_key(times[peak_i], "%Y-%m-%d"),
            "drawdown_trough_date": period_key(times[max_dd_i], "%Y-%m-%d"),
            "gross_price_return_pct_additive": round(float(gross.sum() * 100), 2),
            "fee_slippage_drag_pct_additive": round(float(fees.sum() * 100), 2),
            "funding_drag_pct_additive": round(float(funding.sum() * 100), 2),
            "average_capital_exposure_pct": round(exposure * 100, 2),
            "trades": int(len(trades)),
            "trade_win_rate_pct": round(float((trades > 0).mean() * 100), 2),
            "avg_winner_pct": round(float(trades[trades > 0].mean() * 100), 3),
            "avg_loser_pct": round(float(trades[trades < 0].mean() * 100), 3),
            "profit_factor": round(float(trades[trades > 0].sum() / -trades[trades < 0].sum()), 2),
            "calendar_days": len(daily),
            "profitable_days": int((day_returns > 0).sum()),
            "losing_days": int((day_returns < 0).sum()),
            "flat_days": int((day_returns == 0).sum()),
            "best_day_pct": round(float(day_returns.max()), 3),
            "worst_day_pct": round(float(day_returns.min()), 3),
            "profitable_months": int((month_returns > 0).sum()),
            "losing_months": int((month_returns < 0).sum()),
            "best_month_pct": round(float(month_returns.max()), 3),
            "worst_month_pct": round(float(month_returns.min()), 3),
        },
        "monthly": monthly,
        "yearly": yearly,
        "daily": daily,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"summary": report["summary"], "monthly": monthly, "yearly": yearly}, ensure_ascii=False, indent=2))
    print(f"Saved {OUTPUT}")


if __name__ == "__main__":
    main()
