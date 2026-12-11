"""Closed-candle confirmation for liquidation-cluster reversals.

A liquidity zone is context, not an entry by itself. This module refuses to
pre-position while price is merely approaching a cluster. A setup exists only
after price sweeps through the far edge, closes back outside the zone, and
shows wick/volume rejection. It uses no future candles.
"""
from __future__ import annotations

from typing import Any, Mapping

import pandas as pd


def confirm_liquidity_sweep(
    df: pd.DataFrame,
    cluster: Mapping[str, Any],
    direction: str,
    *,
    lookback: int = 3,
    tolerance: float = 0.001,
    min_wick_ratio: float = 0.25,
    min_volume_ratio: float = 1.10,
) -> dict[str, Any]:
    """Confirm a full-zone sweep and reclaim using closed candles only.

    LONG: low pierces cluster_low, then candle closes above cluster_high.
    SHORT: high pierces cluster_high, then candle closes below cluster_low.
    If the sweep happened before the latest candle, latest close must continue
    in the reversal direction instead of immediately losing the reclaim.
    """
    direction = str(direction).upper()
    if direction not in {"LONG", "SHORT"}:
        raise ValueError("direction must be LONG or SHORT")
    required = {"open", "high", "low", "close", "volume"}
    if df is None or len(df) < 22 or not required.issubset(df.columns):
        return {"confirmed": False, "reason": "insufficient_closed_candles"}

    low_edge = float(cluster.get("cluster_low", cluster.get("low", 0)) or 0)
    high_edge = float(cluster.get("cluster_high", cluster.get("high", 0)) or 0)
    if low_edge <= 0 or high_edge < low_edge:
        return {"confirmed": False, "reason": "invalid_cluster"}

    frame = df.reset_index(drop=True)
    start = max(20, len(frame) - max(1, int(lookback)))
    latest_close = float(frame["close"].iloc[-1])
    candidates = []
    for index in range(start, len(frame)):
        row = frame.iloc[index]
        op, hi, lo, close, volume = (
            float(row["open"]), float(row["high"]), float(row["low"]),
            float(row["close"]), float(row["volume"]),
        )
        candle_range = max(hi - lo, 1e-12)
        prior = frame["volume"].iloc[max(0, index - 20):index]
        baseline = float(prior.median()) if len(prior) else 0.0
        volume_ratio = volume / max(baseline, 1e-12)

        if direction == "LONG":
            pierced = lo <= low_edge * (1 + tolerance)
            reclaimed = close >= high_edge * (1 + tolerance)
            wick_ratio = (min(op, close) - lo) / candle_range
            follow_through = latest_close >= close * (1 - tolerance)
        else:
            pierced = hi >= high_edge * (1 - tolerance)
            reclaimed = close <= low_edge * (1 - tolerance)
            wick_ratio = (hi - max(op, close)) / candle_range
            follow_through = latest_close <= close * (1 + tolerance)

        if pierced and reclaimed and follow_through:
            candidates.append({
                "index": index,
                "sweep_price": lo if direction == "LONG" else hi,
                "reclaim_close": close,
                "wick_ratio": wick_ratio,
                "volume_ratio": volume_ratio,
                "wick_ok": wick_ratio >= min_wick_ratio,
                "volume_ok": volume_ratio >= min_volume_ratio,
            })

    if not candidates:
        return {"confirmed": False, "reason": "zone_not_swept_and_reclaimed"}
    best = candidates[-1]
    if not best["wick_ok"]:
        return {"confirmed": False, "reason": "weak_rejection_wick", **best}
    if not best["volume_ok"]:
        return {"confirmed": False, "reason": "weak_sweep_volume", **best}
    return {
        "confirmed": True,
        "reason": "full_cluster_sweep_reclaim",
        "direction": direction,
        "cluster_low": low_edge,
        "cluster_high": high_edge,
        **best,
    }
