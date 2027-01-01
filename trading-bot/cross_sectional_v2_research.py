#!/usr/bin/env python3
"""Chronological research for the shared Cross-Sectional bottom rule.

The structural-low threshold is ranked with TRAIN data only. The selected
threshold is then evaluated once on sealed OOS. Targeted timestamps document
what the causal helper can see; they are not profitability evidence.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import strategy_lab as lab
import cross_sectional_backtest as xb
from cross_sectional import STRUCTURAL_LOW_ATR, STRUCTURAL_LOW_WINDOW

OUTPUT = Path(__file__).resolve().parent / "reports" / "cross_sectional_v2_research.json"
LIVE_CASE = "2026-12-22T08:00:00+00:00"
LIVE_CASE_SYMBOL = "1000PEPEUSDT"


def targeted_case(grid, bars, boundary_iso, symbol, threshold):
    """Evaluate one boundary from bars closed strictly before that boundary."""
    boundary = datetime.fromisoformat(boundary_iso)
    boundary_ms = int(boundary.timestamp() * 1000)
    bar_open_ms = boundary_ms - xb.HOUR_MS
    matches = np.where(grid == bar_open_ms)[0]
    if not len(matches):
        return {
            "boundary": boundary_iso,
            "symbol": symbol,
            "available": False,
            "reason": "boundary is outside the public historical dataset",
            "dataset_end": datetime.fromtimestamp(
                (grid[-1] + xb.HOUR_MS) / 1000, timezone.utc
            ).isoformat(),
        }
    index = int(matches[0])
    decision, ranked = xb.decision_at(
        grid, bars, index, extreme_threshold=threshold
    )
    candidate = next(item for item in ranked if item["symbol"] == symbol)
    return {
        "boundary": boundary_iso,
        "symbol": symbol,
        "available": True,
        "bars_used_through": datetime.fromtimestamp(
            (grid[index] + xb.HOUR_MS) / 1000, timezone.utc
        ).isoformat(),
        "candidate": {
            "score": candidate["score"],
            "previous_score": candidate["previous_score"],
            "prior": candidate["prior"],
            "current": candidate["current"],
            "at_structural_low": candidate["at_structural_low"],
            "prior_at_structural_low": candidate["prior_at_structural_low"],
            "structural_low_distance_atr": candidate["structural_low_distance_atr"],
            "prior_structural_low_distance_atr": candidate[
                "prior_structural_low_distance_atr"
            ],
        },
        "decision": decision,
    }


def main():
    grid, bars = xb.load()
    split = int(lab.SPLIT.timestamp() * 1000)
    start, end = int(grid[0]), int(grid[-1] + xb.HOUR_MS)
    selected_threshold, train_selection = xb.select_threshold(grid, bars, start, split)

    # This is the only full selected-rule evaluation. Candidate selection above
    # stops at the split and cannot inspect OOS returns.
    trades = xb.run(
        grid, bars, extreme_threshold=selected_threshold, start_ms=start, end_ms=end
    )
    train = xb.stats(trades, start, split)
    sealed_oos = xb.stats(trades, split, end)
    years = xb.yearly_stats(trades, start, end)
    live_case = targeted_case(
        grid, bars, LIVE_CASE, LIVE_CASE_SYMBOL, selected_threshold
    )

    print("TRAIN-only threshold candidates:")
    for row in train_selection:
        print(f"  ATR<{row['threshold']:.2f} {row['train']}")
    print(
        f"SELECTED window={STRUCTURAL_LOW_WINDOW} ATR<{selected_threshold:.2f}; "
        f"live ATR<{STRUCTURAL_LOW_ATR:.2f}"
    )
    print("TRAIN", train)
    print("SEALED OOS", sealed_oos)
    print("YEARS", years)
    print("TARGET", json.dumps(live_case, ensure_ascii=False))
    print("Targeted decisions are causal examples, not profitability evidence.")

    report = {
        "method": "TRAIN-only threshold selection followed by one sealed OOS evaluation",
        "structural_low_window": STRUCTURAL_LOW_WINDOW,
        "selected_threshold": selected_threshold,
        "live_threshold": STRUCTURAL_LOW_ATR,
        "train_selection": train_selection,
        "selected": {
            "train": train,
            "sealed_oos": sealed_oos,
            "years": years,
            "trade_count": len(trades),
        },
        "targeted_cases": [live_case],
        "interpretation": (
            "The sealed OOS metrics above determine performance. Targeted decisions "
            "only verify chronology and decision behavior."
        ),
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
