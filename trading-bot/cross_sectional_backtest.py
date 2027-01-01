#!/usr/bin/env python3
"""Causal backtest for the live Cross-Sectional decision helper.

Every decision is built from the same 100 fully closed 1h bars used live. The
structural-low ATR threshold is selected on TRAIN only, then the chosen rule is
run once on sealed OOS. Fills use the boundary close, a 4% emergency stop, and
0.13% round-trip costs. Stop fills at its trigger, so live fills can be worse.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab
from cross_sectional import (
    DISPERSION_MIN,
    STRUCTURAL_LOW_ATR,
    STRUCTURAL_LOW_WINDOW,
    TOTAL_TRADE_COST_RATE,
    UNIVERSE,
    decide_trade,
    rank_symbols,
)

OUTPUT = Path(__file__).resolve().parent / "reports" / "cross_sectional_backtest.json"
STOP = 0.04
HOUR_MS = 3_600_000
THRESHOLD_CANDIDATES = (0.25, 0.5, 0.75, 1.0)


def load():
    data = {}
    for symbol in tuple(UNIVERSE) + ("BTCUSDT",):
        data[symbol] = lab.load_symbol(symbol, False)
    t0 = max(rows[0, 0] for rows in data.values())
    t1 = min(rows[-1, 0] for rows in data.values())
    grid = np.arange(t0, t1 + 1, HOUR_MS)
    aligned = {}
    for symbol, rows in data.items():
        index = np.searchsorted(rows[:, 0], grid)
        index = np.clip(index, 0, len(rows) - 1)
        present = rows[index, 0] == grid
        bars = rows[index].copy()
        for missing in np.where(~present)[0]:
            bars[missing] = bars[missing - 1] if missing else bars[missing]
        aligned[symbol] = bars
    return grid, aligned


def decision_at(grid, bars, index, *, extreme_threshold=STRUCTURAL_LOW_ATR):
    """Call the live helper with exactly the closed history available at index."""
    start = index - 99
    if start < 0:
        raise ValueError("decision requires 100 closed bars")
    symbol_rows = {symbol: bars[symbol][start:index + 1] for symbol in UNIVERSE}
    ranked = rank_symbols(
        symbol_rows,
        extreme_window=STRUCTURAL_LOW_WINDOW,
        extreme_threshold=extreme_threshold,
    )
    btc_closes = bars["BTCUSDT"][start:index + 1, 4]
    return decide_trade(ranked, btc_closes), ranked


def run(grid, bars, *, extreme_threshold=STRUCTURAL_LOW_ATR, start_ms=None, end_ms=None,
        hold=8, stop=STOP):
    """Run non-overlapping trades with no bars beyond the requested time range."""
    symbols = list(UNIVERSE)
    symbol_index = {symbol: i for i, symbol in enumerate(symbols)}
    high = np.column_stack([bars[symbol][:, 2] for symbol in symbols])
    low = np.column_stack([bars[symbol][:, 3] for symbol in symbols])
    close = np.column_stack([bars[symbol][:, 4] for symbol in symbols])
    trades = []
    index, count = 100, len(grid)
    while index < count - hold:
        if int(grid[index] // HOUR_MS) % 8 != 7:
            index += 1
            continue
        decision_time = int(grid[index] + HOUR_MS)
        if start_ms is not None and decision_time < start_ms:
            index += 1
            continue
        if end_ms is not None and decision_time + hold * HOUR_MS > end_ms:
            break
        decision, _ = decision_at(
            grid, bars, index, extreme_threshold=extreme_threshold
        )
        if decision is None:
            index += 1
            continue
        column = symbol_index[decision["symbol"]]
        side = 1 if decision["side"] == "LONG" else -1
        entry = close[index, column]
        stop_price = entry * (1 - side * stop)
        exit_price, exit_reason = close[index + hold, column], "time"
        for future in range(index + 1, index + hold + 1):
            if ((side > 0 and low[future, column] <= stop_price)
                    or (side < 0 and high[future, column] >= stop_price)):
                exit_price, exit_reason = stop_price, "SL"
                break
        net_return = side * (exit_price / entry - 1) - TOTAL_TRADE_COST_RATE
        trades.append({
            "t": decision_time,
            "sym": decision["symbol"],
            "side": decision["side"],
            "reason": decision["reason"],
            "ret": float(net_return),
            "how": exit_reason,
        })
        index += hold
    return trades


def stats(trades, start_ms, end_ms):
    selected = [trade for trade in trades if start_ms <= trade["t"] < end_ms]
    side_counts = {
        "long": sum(trade["side"] == "LONG" for trade in selected),
        "short": sum(trade["side"] == "SHORT" for trade in selected),
        "bottom_reversal": sum(trade["reason"] == "bottom_reversal" for trade in selected),
    }
    if not selected:
        return {"n": 0, "ret": 0.0, "dd": 0.0, "win": 0.0, "avg_bp": 0.0,
                "sl_pct": 0.0, "sides": side_counts}
    returns = np.asarray([trade["ret"] for trade in selected])
    equity = np.cumprod(1 + returns)
    drawdown = float((1 - equity / np.maximum.accumulate(equity)).max() * 100)
    return {
        "n": len(selected),
        "ret": round(float((equity[-1] - 1) * 100), 1),
        "dd": round(drawdown, 1),
        "win": round(float((returns > 0).mean() * 100), 1),
        "avg_bp": round(float(returns.mean() * 1e4), 1),
        "sl_pct": round(float(np.mean([trade["how"] == "SL" for trade in selected]) * 100), 1),
        "sides": side_counts,
    }


def yearly_stats(trades, start_ms, end_ms):
    first_year = datetime.fromtimestamp(start_ms / 1000, timezone.utc).year
    last_year = datetime.fromtimestamp((end_ms - 1) / 1000, timezone.utc).year
    result = {}
    for year in range(first_year, last_year + 1):
        year_start = datetime(year, 1, 1, tzinfo=timezone.utc).timestamp() * 1000
        year_end = datetime(year + 1, 1, 1, tzinfo=timezone.utc).timestamp() * 1000
        result[str(year)] = stats(trades, max(start_ms, year_start), min(end_ms, year_end))
    return result


def select_threshold(grid, bars, start_ms, split_ms):
    """Rank structural-low thresholds from TRAIN results only."""
    rows = []
    for threshold in THRESHOLD_CANDIDATES:
        train_trades = run(
            grid, bars, extreme_threshold=threshold, start_ms=start_ms, end_ms=split_ms
        )
        train = stats(train_trades, start_ms, split_ms)
        rows.append({"threshold": threshold, "train": train})
    rows.sort(
        key=lambda row: (
            row["train"]["ret"] / max(row["train"]["dd"], 1.0),
            row["train"]["avg_bp"],
            row["train"]["n"],
        ),
        reverse=True,
    )
    return rows[0]["threshold"], rows


def main():
    grid, bars = load()
    split = lab.SPLIT.timestamp() * 1000
    start, end = int(grid[0]), int(grid[-1] + HOUR_MS)
    selected_threshold, train_selection = select_threshold(grid, bars, start, split)
    sealed = run(grid, bars, extreme_threshold=selected_threshold, start_ms=start, end_ms=end)
    train = stats(sealed, start, split)
    oos = stats(sealed, split, end)
    years = yearly_stats(sealed, start, end)
    print("data", datetime.fromtimestamp(start / 1000, timezone.utc).date(), "->",
          datetime.fromtimestamp(end / 1000, timezone.utc).date(), "| unlevered, one trade at a time")
    print("TRAIN threshold selection (OOS not evaluated per candidate):")
    for row in train_selection:
        print(f"  ATR<{row['threshold']:.2f} TRAIN {row['train']}")
    print(f"SELECTED ATR<{selected_threshold:.2f}; live constant ATR<{STRUCTURAL_LOW_ATR:.2f}")
    print("TRAIN", train)
    print("SEALED OOS", oos)
    print("YEARS", years)
    report = {
        "method": "threshold selected on TRAIN; one sealed OOS evaluation",
        "structural_low_window": STRUCTURAL_LOW_WINDOW,
        "selected_threshold": selected_threshold,
        "live_threshold": STRUCTURAL_LOW_ATR,
        "train_selection": train_selection,
        "selected": {"train": train, "sealed_oos": oos, "years": years},
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
