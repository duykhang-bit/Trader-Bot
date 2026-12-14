"""Command-line contract used by the durable trader-autoresearch workflow."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd

from .artifacts import (
    ArtifactIntegrityError,
    ArtifactStore,
    ImmutableArtifactError,
    atomic_write_json,
    hash_payload,
    load_json,
    sha256_file,
    write_json_create_once,
)
from .data import (
    ArchiveNotFound,
    ArchiveResource,
    BinanceArchiveClient,
    DataIntegrityError,
    audit_funding_settlements,
    build_manifest,
    concatenate_archives,
    default_source_descriptors,
    interval_timedelta,
    lock_common_coverage,
    month_range,
    resample_closed_bars,
    write_normalized_csv,
)
from .engine import PortfolioSimulator, SimulationResult, adverse_scenarios, leverage_sensitivity
from .gate import (
    GateDecision,
    RobustnessAudit,
    build_accepted_handoff,
    final_gate,
    pareto_rows,
    validation_promotion,
)
from .metrics import generate_metrics, write_metrics_artifacts
from .model import ExecutionScenario, ExperimentSpec, GateVerdict, SourceKind, SplitManifest, SplitName
from .reporting import render_bundle, verify_bundle
from .strategies import (
    CURRENT_BEST_UNIVERSE,
    buy_and_hold_spec,
    compile_strategy,
    current_best_spec,
)


DEFAULT_START = "2023-01-01"
REQUIRED_MARK_PRICE_PATCH_DATES = ("2023-02-24", "2026-06-29")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_drawdown(value: str | None) -> float | None:
    if value is None or value.strip().lower() in {"", "unset", "none", "null"}:
        return None
    return float(value)


def _round3_hypotheses() -> list[dict[str, Any]]:
    """Second-generation queue registered after run-002 rejected every round-1 idea.

    run-002 showed the long-only baseline sits flat or loses in falling markets and
    exits late. These specs add short exposure, faster ATR exits, and the user's
    sweep-then-reclaim entry. They are frozen before any round-3 result exists.
    """

    base = ExecutionScenario()
    stressed = replace(base, name="delayed-stop", stop_delay_bars=1, stop_delay_bps=20.0)
    trend = {"entry": 20, "exit_lookback": 10, "trail_atr": 3.0, "atr_period": 14,
             "btc_regime": 200, "vol_window": 42, "vol_target": 0.6, "allow_short": True,
             "stop_pct": 0.10}
    sweep = {"lookback": 20, "reward_risk": 2.0, "max_hold": 30, "trend_ema": 200,
             "adx_max": 0.0, "allow_short": True}
    sweep_sources = {"ohlcv": SourceKind.RECORDED, "liquidity_sweep": SourceKind.PROXY}
    specs = [
        ExperimentSpec(
            "EXP-101",
            "A long/short Donchian breakout gated by BTC's EMA200 regime, with a 3-ATR chandelier exit, may profit in falling markets where the long-only baseline cannot.",
            "trend_breakout_ls", trend, CURRENT_BEST_UNIVERSE, "4h",
            {"ohlcv": SourceKind.RECORDED}, (base, stressed),
            ("Donchian channel / Turtle breakout rules; LeBeau chandelier exit",),
        ),
        ExperimentSpec(
            "EXP-102",
            "An ungated 55/20 long/short Turtle breakout may capture both directions without relying on a BTC regime filter.",
            "trend_breakout_ls",
            {**trend, "entry": 55, "exit_lookback": 20, "trail_atr": 4.0, "btc_regime": 0},
            CURRENT_BEST_UNIVERSE, "4h", {"ohlcv": SourceKind.RECORDED}, (base, stressed),
            ("Faith (2007), Way of the Turtle: 55-day entry, 20-day exit",),
        ),
        ExperimentSpec(
            "EXP-103",
            "Buying a sweep below a prior 20-bar low that closes back above it, only above EMA200, and shorting the mirror below EMA200, with the stop beyond the wick and a 2R target, may buy dips and sell rips with bounded risk.",
            "sweep_reclaim", sweep, CURRENT_BEST_UNIVERSE, "4h", sweep_sources, (base, stressed),
            ("User-specified liquidity sweep/reclaim; trading-bot/liquidity_reversal.py",),
        ),
        ExperimentSpec(
            "EXP-104",
            "The same sweep/reclaim entry inside low-ADX ranges, both directions, may buy range bottoms and sell range tops.",
            "sweep_reclaim",
            {**sweep, "lookback": 30, "reward_risk": 1.5, "trend_ema": 0, "adx_max": 20.0},
            CURRENT_BEST_UNIVERSE, "4h", sweep_sources, (base, stressed),
            ("Range-fade variant of the user-specified sweep/reclaim idea",),
        ),
        ExperimentSpec(
            "EXP-105",
            "A 50/50 blend of the regime-gated breakout and trend-aligned sweep/reclaim may smooth returns because the sleeves trade different market states.",
            "trend_sweep_blend",
            {**{k: v for k, v in trend.items() if k != "stop_pct"}, **sweep, "trend_weight": 0.5,
             "stop_pct": 0.10},
            CURRENT_BEST_UNIVERSE, "4h", sweep_sources, (base, stressed),
            ("Diversification across uncorrelated systematic sleeves",),
        ),
    ]
    rows = []
    for order, spec in enumerate(specs, start=1):
        row = spec.to_dict()
        row["queue_order"] = order
        row["spec_hash"] = spec.spec_hash
        rows.append(row)
    rows.append(
        {
            "queue_order": 6,
            "experiment_id": "INELIGIBLE-HISTORICAL-DEPTH",
            "status": "unavailable",
            "hypothesis": "Order-book walls and force-liquidation zones cannot be backfilled from OHLCV.",
            "feature_sources": {
                "historical_orderbook": SourceKind.UNAVAILABLE.value,
                "force_liquidation_events": SourceKind.UNAVAILABLE.value,
            },
        }
    )
    return rows


def _round4_hypotheses() -> list[dict[str, Any]]:
    """Combine the bull-market baseline with the bear-resilient EXP-102 Turtle sleeve.

    Registered after run-003: the baseline earned most in the rising train period,
    while the 55/20 long/short Turtle earned most in the falling validation period.
    Validation is no longer an untouched selection set; the reports disclose this.
    """

    base = ExecutionScenario()
    stressed = replace(base, name="delayed-stop", stop_delay_bars=1, stop_delay_bps=20.0)
    combo = {**current_best_spec().parameters, "entry": 55, "exit_lookback": 20,
             "trail_atr": 4.0, "atr_period": 14, "btc_regime": 0, "vol_window": 42,
             "vol_target": 0.6, "allow_short": True, "switch_ema": 200,
             "baseline_weight": 0.5, "stop_pct": 0.10}
    sources = {"ohlcv": SourceKind.RECORDED}
    cite = ("run-003 EXP-102 and trading-bot/strategy_lab.py:strat_ema_adx_btc",)
    specs = [
        ExperimentSpec(
            "EXP-201",
            "Regime switch: use the current-best long trend while BTC is above EMA200 and the 55/20 long/short Turtle below it.",
            "baseline_turtle_combo", {**combo, "mode": "switch"},
            CURRENT_BEST_UNIVERSE, "4h", sources, (base, stressed), cite,
        ),
        ExperimentSpec(
            "EXP-202",
            "A fixed 50/50 blend of the current-best and the 55/20 Turtle may keep bull profits while the Turtle cushions bear markets.",
            "baseline_turtle_combo", {**combo, "mode": "blend"},
            CURRENT_BEST_UNIVERSE, "4h", sources, (base, stressed), cite,
        ),
        ExperimentSpec(
            "EXP-203",
            "Keep the current-best longs at two-thirds weight and add only the Turtle's short side at one-third weight, so falling markets can earn instead of sitting flat.",
            "baseline_turtle_combo", {**combo, "mode": "short_overlay", "baseline_weight": 0.67},
            CURRENT_BEST_UNIVERSE, "4h", sources, (base, stressed), cite,
        ),
        ExperimentSpec(
            "EXP-204",
            "A 70/30 baseline-weighted blend may retain more of the bull-market baseline return while adding Turtle diversification.",
            "baseline_turtle_combo", {**combo, "mode": "blend", "baseline_weight": 0.7},
            CURRENT_BEST_UNIVERSE, "4h", sources, (base, stressed), cite,
        ),
    ]
    rows = []
    for order, spec in enumerate(specs, start=1):
        row = spec.to_dict()
        row["queue_order"] = order
        row["spec_hash"] = spec.spec_hash
        rows.append(row)
    return rows


def _round5_hypotheses() -> list[dict[str, Any]]:
    """Concentrate the current-best long signal into the strongest 3-4 coins (TOM-TAT.md step 2).

    Registered after run-005. The final TEST window (02/2026-11/2026) was already seen in
    earlier runs, so a pass here is weaker evidence; reports must disclose this.
    """

    base = ExecutionScenario()
    stressed = replace(base, name="delayed-stop", stop_delay_bars=1, stop_delay_bps=20.0)
    params = {**current_best_spec().parameters, "stop_pct": 0.10}
    sources = {"ohlcv": SourceKind.RECORDED}
    cite = ("trading-bot/strategy_lab.py:strat_ema_adx_btc", ".agents/tasks/trader-autoresearch/TOM-TAT.md")
    grid = [
        ("EXP-301", 3, 42, 6, "Top-3 coins by 7-day return among active current-best longs, reselected daily."),
        ("EXP-302", 4, 42, 6, "Top-4 coins by 7-day return among active current-best longs, reselected daily."),
        ("EXP-303", 3, 126, 42, "Top-3 coins by 21-day return, reselected weekly, to cut churn."),
        ("EXP-304", 4, 126, 42, "Top-4 coins by 21-day return, reselected weekly, to cut churn."),
    ]
    rows = []
    for order, (eid, k, look, reb, hyp) in enumerate(grid, start=1):
        spec = ExperimentSpec(
            eid, hyp, "baseline_concentrated",
            {**params, "top_k": k, "rank_lookback": look, "rebalance_bars": reb},
            CURRENT_BEST_UNIVERSE, "4h", sources, (base, stressed), cite,
        )
        row = spec.to_dict()
        row["queue_order"] = order
        row["spec_hash"] = spec.spec_hash
        rows.append(row)
    return rows


def _hypotheses_for(name: str | None) -> list[dict[str, Any]]:
    if name in (None, "round1"):
        return _default_hypotheses()
    if name == "round3":
        return _round3_hypotheses()
    if name == "round4":
        return _round4_hypotheses()
    if name == "round5":
        return _round5_hypotheses()
    raise ValueError(f"unknown hypothesis set: {name}")


def _default_hypotheses() -> list[dict[str, Any]]:
    base = ExecutionScenario()
    stressed = replace(base, name="delayed-stop", stop_delay_bars=1, stop_delay_bps=20.0)
    specs = [
        ExperimentSpec(
            "EXP-001",
            "A multi-horizon CTA trend signal with volatility targeting may improve the current-best validation profit without increasing drawdown.",
            "cta_vol_target",
            {"lookbacks": [20, 60, 120], "vol_window": 30, "vol_target": 0.4, "long_only": True, "stop_pct": 0.08},
            CURRENT_BEST_UNIVERSE,
            "4h",
            {"ohlcv": SourceKind.RECORDED},
            (base, stressed),
            ("Moskowitz, Ooi, Pedersen (2012), Time Series Momentum",),
        ),
        ExperimentSpec(
            "EXP-002",
            "Cross-sectional momentum with fixed weekly ranks may diversify the current-best trend baseline.",
            "cross_sectional_momentum",
            {"lookback": 42, "top": 2, "long_short": False, "rebalance_bars": 42, "stop_pct": 0.08},
            CURRENT_BEST_UNIVERSE,
            "4h",
            {"ohlcv": SourceKind.RECORDED},
            (base, stressed),
            ("Jegadeesh and Titman (1993), Returns to Buying Winners and Selling Losers",),
        ),
        ExperimentSpec(
            "EXP-003",
            "Trend-regime mean reversion may reduce losing trend months without relying on future bars.",
            "trend_mean_reversion",
            {"window": 20, "entry_z": 2.0, "regime": 200, "stop_pct": 0.05, "target_pct": 0.075},
            CURRENT_BEST_UNIVERSE,
            "4h",
            {"ohlcv": SourceKind.RECORDED},
            (base, stressed),
            ("Repository RSI/Bollinger mean-reversion capabilities; preregistered causal variant",),
        ),
        ExperimentSpec(
            "EXP-004",
            "Recorded taker-buy pressure may filter weak current-best entries and improve net validation profit after costs.",
            "combined_systematic",
            {**current_best_spec().parameters, "filters": ["recorded_taker_flow"], "flow_window": 20, "flow_ratio": 0.55, "stop_pct": 0.08},
            CURRENT_BEST_UNIVERSE,
            "4h",
            {"ohlcv": SourceKind.RECORDED, "recorded_taker_flow": SourceKind.RECORDED},
            (base, stressed),
            ("Binance archived kline taker-buy fields; trading-bot/quant_orderflow.py",),
        ),
        ExperimentSpec(
            "EXP-005",
            "OHLCV volume-profile and candle liquidity/MSS proxies may remove late trend entries without claiming historical depth data.",
            "combined_systematic",
            {**current_best_spec().parameters, "filters": ["volume_profile", "liquidity_mss"], "vp_window": 50, "mss_lookback": 20, "stop_pct": 0.08},
            CURRENT_BEST_UNIVERSE,
            "4h",
            {
                "ohlcv": SourceKind.RECORDED,
                "volume_profile": SourceKind.PROXY,
                "liquidity_sweep": SourceKind.PROXY,
                "market_structure_shift": SourceKind.PROXY,
            },
            (base, stressed),
            ("trading-bot/quant_volume_profile.py", "trading-bot/mss_engine.py", "trading-bot/liquidity_engine.py"),
        ),
    ]
    rows = []
    for order, spec in enumerate(specs, start=1):
        row = spec.to_dict()
        row["queue_order"] = order
        row["spec_hash"] = spec.spec_hash
        if spec.experiment_id == "EXP-003":
            row["professional_method_note"] = "Mean reversion is gated by a long-term trend regime."
        rows.append(row)
    rows.append(
        {
            "queue_order": 6,
            "experiment_id": "INELIGIBLE-FUNDING-CARRY",
            "status": "ineligible-unless-recorded-spot-hedge-exists",
            "hypothesis": "Delta-neutral funding carry is suitable only with synchronized recorded spot prices, spot fees, and borrow/capital costs.",
            "strategy_id": "funding_carry",
            "citations": ["Professional cash-and-carry method; no unrecorded spot hedge may be invented"],
        }
    )
    rows.append(
        {
            "queue_order": 7,
            "experiment_id": "INELIGIBLE-HISTORICAL-DEPTH",
            "status": "unavailable",
            "hypothesis": "Order-book walls and force-liquidation zones cannot be backfilled from OHLCV.",
            "feature_sources": {
                "historical_orderbook": SourceKind.UNAVAILABLE.value,
                "force_liquidation_events": SourceKind.UNAVAILABLE.value,
                "archived_oi_zone": SourceKind.ESTIMATED.value,
            },
        }
    )
    return rows


def _load_months(
    client: BinanceArchiveClient,
    symbol: str,
    dataset: str,
    interval: str | None,
    months: Iterable[tuple[int, int]],
    offline: bool,
    optional: bool = False,
) -> pd.DataFrame | None:
    frames = []
    for year, month in months:
        resource = ArchiveResource(dataset, symbol, interval, year, month)
        try:
            if dataset == "fundingRate":
                frames.append(client.load_funding(resource, offline=offline))
            elif dataset == "metrics":
                frames.append(client.load_metrics(resource, offline=offline))
            else:
                frames.append(client.load_klines(resource, offline=offline))
        except ArchiveNotFound:
            if optional:
                continue
            raise
    if not frames:
        return None
    timestamp = "funding_time" if dataset == "fundingRate" else "timestamp" if dataset == "metrics" else "open_time"
    return concatenate_archives(frames, timestamp)


def _load_metrics_days(
    client: BinanceArchiveClient,
    symbol: str,
    start: str,
    end: str,
    offline: bool,
) -> pd.DataFrame | None:
    frames = []
    for day in pd.date_range(start, end, freq="1D"):
        resource = ArchiveResource("metrics", symbol, None, day.year, day.month, day.day)
        try:
            frames.append(client.load_metrics(resource, offline=offline))
        except ArchiveNotFound:
            # Metrics are optional, but any returned day still has to pass its checksum.
            continue
    return concatenate_archives(frames, "timestamp") if frames else None


def _patch_required_mark_price_days(
    client: BinanceArchiveClient,
    marks: Mapping[str, pd.DataFrame],
    offline: bool,
    requested_start: str,
    requested_cutoff: str,
) -> tuple[dict[str, pd.DataFrame], list[dict[str, Any]]]:
    """Merge only the two authorized daily mark-price repairs, or fail closed."""

    start = pd.Timestamp(requested_start, tz="UTC")
    cutoff = pd.Timestamp(requested_cutoff, tz="UTC")
    active_dates = tuple(
        raw_day
        for raw_day in REQUIRED_MARK_PRICE_PATCH_DATES
        if start.normalize() <= pd.Timestamp(raw_day, tz="UTC") <= cutoff.normalize()
    )
    patched: dict[str, pd.DataFrame] = {}
    provenance: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for symbol, monthly in sorted(marks.items()):
        original = monthly.copy()
        original_index = pd.DatetimeIndex(pd.to_datetime(original["open_time"], utc=True))
        additions: list[pd.DataFrame] = []
        for raw_day in active_dates:
            day = pd.Timestamp(raw_day, tz="UTC")
            expected = pd.date_range(day, periods=24, freq="1h", tz="UTC")
            missing_before = expected.difference(original_index)
            resource = ArchiveResource(
                "markPriceKlines", symbol, "1h", day.year, day.month, day.day
            )
            attempted_url = f"{client.base_url}/{resource.relative_url}"
            try:
                daily = client.load_klines(resource, offline=offline)
                daily_index = pd.DatetimeIndex(
                    pd.to_datetime(daily["open_time"], utc=True)
                )
                missing_source = expected.difference(daily_index)
                extra_source = daily_index.difference(expected)
                if len(missing_source) or len(extra_source) or len(daily_index) != 24:
                    raise DataIntegrityError(
                        f"daily archive coverage mismatch: missing={len(missing_source)}, "
                        f"extra={len(extra_source)}, rows={len(daily_index)}"
                    )
                insert_index = missing_before.intersection(daily_index)
                additions.append(daily.loc[insert_index].copy())
                metadata = client.verified_archive_metadata(resource, offline=True)
                provenance.append(
                    {
                        **metadata,
                        "dataset": "markPriceKlines",
                        "series": "mark_price_klines",
                        "symbol": symbol,
                        "interval": "1h",
                        "utc_coverage_start": expected[0].isoformat(),
                        "utc_coverage_end": expected[-1].isoformat(),
                        "source_rows": int(len(daily)),
                        "source_checksum_verified": True,
                        "merge_provenance": {
                            "destination": f"{symbol}/mark_price_klines/1h",
                            "policy": "insert_missing_only_no_overwrite",
                            "monthly_rows_before": int(len(original)),
                            "missing_rows_before": int(len(missing_before)),
                            "inserted_rows": int(len(insert_index)),
                            "inserted_timestamps": [
                                value.isoformat() for value in insert_index
                            ],
                        },
                    }
                )
            except Exception as exc:
                for timestamp in missing_before:
                    failures.append(
                        {
                            "symbol": symbol,
                            "timestamp": timestamp.isoformat(),
                            "attempted_source": attempted_url,
                            "reason": f"{type(exc).__name__}: {exc}",
                        }
                    )
        frames = [original, *(frame for frame in additions if len(frame))]
        try:
            patched_frame = concatenate_archives(frames, "open_time")
        except DataIntegrityError as exc:
            for raw_day in active_dates:
                for timestamp in pd.date_range(
                    pd.Timestamp(raw_day, tz="UTC"), periods=24, freq="1h", tz="UTC"
                ):
                    failures.append(
                        {
                            "symbol": symbol,
                            "timestamp": timestamp.isoformat(),
                            "attempted_source": "daily/markPriceKlines",
                            "reason": f"merge failed: {exc}",
                        }
                    )
            patched_frame = original
        patched[symbol] = patched_frame
        patched_index = pd.DatetimeIndex(
            pd.to_datetime(patched_frame["open_time"], utc=True)
        )
        for raw_day in active_dates:
            day = pd.Timestamp(raw_day, tz="UTC")
            resource = ArchiveResource(
                "markPriceKlines", symbol, "1h", day.year, day.month, day.day
            )
            for timestamp in pd.date_range(day, periods=24, freq="1h", tz="UTC").difference(
                patched_index
            ):
                failures.append(
                    {
                        "symbol": symbol,
                        "timestamp": timestamp.isoformat(),
                        "attempted_source": f"{client.base_url}/{resource.relative_url}",
                        "reason": "required bar remains missing after checksum-verified merge",
                    }
                )
    if failures:
        unique = {
            (row["symbol"], row["timestamp"], row["attempted_source"], row["reason"]): row
            for row in failures
        }
        ordered = [unique[key] for key in sorted(unique)]
        raise DataIntegrityError(
            "required mark-price patch failed closed: "
            + json.dumps(ordered, ensure_ascii=False, sort_keys=True)
        )
    expected_archives = len(marks) * len(active_dates)
    if len(provenance) != expected_archives:
        raise DataIntegrityError(
            f"required mark-price provenance count is {len(provenance)}, expected {expected_archives}"
        )
    return patched, provenance


def _split_rows(frame: pd.DataFrame, column: str, split: SplitManifest, name: SplitName) -> pd.DataFrame:
    lower, upper = split.interval(name)
    values = pd.to_datetime(frame[column], utc=True)
    return frame.loc[(values >= pd.Timestamp(lower)) & (values < pd.Timestamp(upper))].copy()


def _gate_manifest(max_drawdown: float | None) -> dict[str, Any]:
    return {
        "registered_at": _now(),
        "baseline": "current_best_ema_adx_btc",
        "approval": "higher final-test profit and no worse drawdown when max_drawdown_pct is unset",
        "rejected_drawdown_pct": 46.0,
        "max_drawdown_pct": max_drawdown,
        "multiple_start_policy": "three frozen final-split dates, each a fresh flat $200 simulation",
        "blocking_stress_limits": {
            "max_drawdown_pct_exclusive": 46.0,
            "minimum_equity_fraction_exclusive": 0.2,
            "liquidations": 0,
        },
        "blocking_checks": [
            "lookahead", "future_leakage", "final_test_reuse", "ruin", "liquidation",
            "cost_stress", "delayed_stop_stress", "outage_stress", "parameter_stability",
            "multiple_start_dates", "paired_block_bootstrap", "leave_one_symbol_out",
        ],
    }


def _archive_inventory(cache_dir: Path) -> list[dict[str, Any]]:
    official = cache_dir / "official"
    if not official.exists():
        return []
    rows = []
    for path in sorted(item for item in official.rglob("*") if item.is_file()):
        if path.suffix.lower() != ".zip" and not path.name.endswith(".CHECKSUM"):
            continue
        rows.append(
            {
                "relative_path": path.relative_to(cache_dir).as_posix(),
                "path": str(path.resolve()),
                "sha256": sha256_file(path),
                "bytes": path.stat().st_size,
            }
        )
    return rows


def _bar_quality_rows(
    trades: Mapping[str, pd.DataFrame], marks: Mapping[str, pd.DataFrame], interval: str
) -> list[dict[str, Any]]:
    rows = []
    for dataset, frames in (("trade_klines", trades), ("mark_price_klines", marks)):
        for symbol, frame in sorted(frames.items()):
            timestamps = pd.DatetimeIndex(pd.to_datetime(frame.get("open_time"), utc=True))
            expected = (
                pd.date_range(timestamps[0], timestamps[-1], freq=interval_timedelta(interval), tz="UTC")
                if len(timestamps) else pd.DatetimeIndex([], tz="UTC")
            )
            missing = expected.difference(timestamps)
            rows.append(
                {
                    "dataset": dataset,
                    "symbol": symbol,
                    "rows": int(len(frame)),
                    "coverage_start": timestamps[0].isoformat() if len(timestamps) else None,
                    "coverage_end": timestamps[-1].isoformat() if len(timestamps) else None,
                    "duplicate_timestamps": int(timestamps.duplicated().sum()),
                    "missing_count": int(len(missing)),
                    "missing_timestamps": [value.isoformat() for value in missing],
                }
            )
    return rows


def _coverage_boundaries(
    trades: Mapping[str, pd.DataFrame],
    marks: Mapping[str, pd.DataFrame],
    requested_start: str,
    requested_cutoff: str,
    interval: str = "1h",
) -> dict[str, Any]:
    observations = []
    for dataset, frames in (("trade_klines", trades), ("mark_price_klines", marks)):
        for symbol, frame in sorted(frames.items()):
            timestamps = pd.DatetimeIndex(pd.to_datetime(frame.get("open_time"), utc=True))
            observations.append(
                {
                    "dataset": dataset,
                    "symbol": symbol,
                    "observed_start": timestamps[0].isoformat() if len(timestamps) else None,
                    "observed_end": timestamps[-1].isoformat() if len(timestamps) else None,
                }
            )
    start = pd.Timestamp(requested_start)
    start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    cutoff = pd.Timestamp(requested_cutoff)
    cutoff = cutoff.tz_localize("UTC") if cutoff.tzinfo is None else cutoff.tz_convert("UTC")
    if len(str(requested_cutoff)) == 10:
        cutoff = cutoff + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
    return {
        "requested_start": start.floor(interval_timedelta(interval)).isoformat(),
        "requested_cutoff": str(requested_cutoff),
        "requested_last_open": cutoff.floor(interval_timedelta(interval)).isoformat(),
        "observed": observations,
    }


def _record_invalid_data_run(
    args: argparse.Namespace,
    artifact_root: Path,
    cache_dir: Path,
    budget: int,
    max_drawdown: float | None,
    error: Exception,
    trades: Mapping[str, pd.DataFrame],
    marks: Mapping[str, pd.DataFrame],
) -> int:
    archive_files = _archive_inventory(cache_dir)
    coverage_boundaries = _coverage_boundaries(
        trades, marks, args.start_date, args.data_cutoff, "1h"
    )
    integrity = {
        "status": "INVALID_DATA",
        "recorded_at": _now(),
        "error_type": type(error).__name__,
        "reason": str(error),
        "archive_file_count": len(archive_files),
        "archive_bytes": sum(int(row["bytes"]) for row in archive_files),
        "archive_files": archive_files,
        "bar_quality": _bar_quality_rows(trades, marks, "1h"),
        "coverage_boundaries": coverage_boundaries,
        "final_test_accessed": False,
    }
    manifest = {
        "version": 1,
        "status": "INVALID_DATA",
        "created_at": _now(),
        "run_id": args.run_id,
        "requested_start_date": args.start_date,
        "data_cutoff": args.data_cutoff,
        "symbols": list(CURRENT_BEST_UNIVERSE),
        "interval": "1h",
        "sources": [source.to_dict() for source in default_source_descriptors()],
        "files": {},
        "common_rows": 0,
        "split": None,
        "requested_experiment_budget": int(args.experiment_budget),
        "experiment_budget": budget,
        "max_drawdown_pct": max_drawdown,
        "starting_equity_usd": 200.0,
        "leverage_sensitivity": list(range(1, 11)),
        "archive_contract": "Official Binance USD-M monthly ZIP plus .CHECKSUM SHA-256",
        "data_integrity_path": "data-integrity.json",
        "data_integrity_sha256": hash_payload(integrity),
        "coverage_boundaries": coverage_boundaries,
        "invalid_reason": str(error),
    }
    store = ArtifactStore(artifact_root, args.run_id)
    store.initialize_run(manifest, _hypotheses_for(getattr(args, "hypothesis_set", None)), _gate_manifest(max_drawdown))
    store.immutable_json("data-integrity.json", integrity)
    store.update_state(
        {
            "run_id": args.run_id,
            "phase": "INVALID_DATA",
            "verdict": "INVALID_DATA",
            "experiment_budget": budget,
            "experiments_completed": 0,
            "pending_experiments": [],
            "review_pending": None,
            "validation_champion": None,
            "loop_complete": True,
            "stop_reason": str(error),
            "updated_at": _now(),
        }
    )
    print(
        json.dumps(
            {
                "run_id": args.run_id,
                "status": "INVALID_DATA",
                "reason": str(error),
                "manifest_hash": hash_payload(manifest),
            }
        )
    )
    return 0


def command_prepare(args: argparse.Namespace) -> int:
    artifact_root = Path(args.artifact_root).resolve()
    cache_dir = Path(args.cache_dir).resolve()
    budget = min(5, max(1, int(args.experiment_budget)))
    max_drawdown = _parse_drawdown(args.max_drawdown_pct)
    cutoff = pd.Timestamp(args.data_cutoff)
    if cutoff.tzinfo is None:
        cutoff = cutoff.tz_localize("UTC")
    cutoff = cutoff + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1) if len(args.data_cutoff) == 10 else cutoff
    months = month_range(args.start_date, args.data_cutoff)
    client = BinanceArchiveClient(cache_dir / "official")
    trades: dict[str, pd.DataFrame] = {}
    marks: dict[str, pd.DataFrame] = {}
    funding: dict[str, pd.DataFrame] = {}
    metrics: dict[str, pd.DataFrame | None] = {}
    mark_patch_provenance: list[dict[str, Any]] = []
    funding_coverage: list[dict[str, Any]] = []
    try:
        for symbol in CURRENT_BEST_UNIVERSE:
            trades[symbol] = _load_months(client, symbol, "klines", "1h", months, args.offline)
            marks[symbol] = _load_months(client, symbol, "markPriceKlines", "1h", months, args.offline)
            funding[symbol] = _load_months(client, symbol, "fundingRate", None, months, args.offline)
            metrics[symbol] = _load_metrics_days(
                client, symbol, args.start_date, args.data_cutoff, args.offline
            ) if args.include_metrics else None
        marks, mark_patch_provenance = _patch_required_mark_price_days(
            client, marks, args.offline, args.start_date, args.data_cutoff
        )
        funding_coverage = audit_funding_settlements(
            funding, args.start_date, args.data_cutoff
        )
        coverage_boundaries = _coverage_boundaries(
            trades, marks, args.start_date, args.data_cutoff, "1h"
        )
        trades, marks, common = lock_common_coverage(
            trades,
            marks,
            "1h",
            cutoff=cutoff,
            requested_start=args.start_date,
        )
    except (ArchiveNotFound, DataIntegrityError) as exc:
        return _record_invalid_data_run(
            args, artifact_root, cache_dir, budget, max_drawdown, exc, trades, marks
        )
    coverage_boundaries["locked_common_start"] = common[0].isoformat()
    coverage_boundaries["locked_common_end"] = common[-1].isoformat()
    normalized_root = cache_dir / "normalized" / args.run_id
    file_manifest: dict[str, dict[str, Any]] = {}
    # Build the split before writing files so research commands never open a file
    # that contains sealed final rows.
    provisional = build_manifest(
        CURRENT_BEST_UNIVERSE, "1h", args.data_cutoff, common, {}, created_at=_now()
    )
    split = provisional.split
    final_lower, final_upper = split.interval(SplitName.FINAL_TEST)
    final_common = common[
        (common >= pd.Timestamp(final_lower)) & (common < pd.Timestamp(final_upper))
    ]
    cohort_indexes = sorted({0, len(final_common) // 4, len(final_common) // 2})
    multiple_start_dates = [final_common[index].isoformat() for index in cohort_indexes]
    for symbol in CURRENT_BEST_UNIVERSE:
        file_manifest[symbol] = {}
        for kind, frame, column in (
            ("trade", trades[symbol], "open_time"),
            ("mark", marks[symbol], "open_time"),
            ("funding", funding[symbol], "funding_time"),
        ):
            file_manifest[symbol][kind] = {}
            for split_name in SplitName:
                portion = _split_rows(frame, column, split, split_name)
                path = normalized_root / symbol / f"{kind}-{split_name.value}.csv.gz"
                file_manifest[symbol][kind][split_name.value] = write_normalized_csv(portion, path)
        if metrics[symbol] is not None:
            file_manifest[symbol]["metrics"] = {}
            for split_name in SplitName:
                portion = _split_rows(metrics[symbol], "timestamp", split, split_name)
                path = normalized_root / symbol / f"metrics-{split_name.value}.csv.gz"
                file_manifest[symbol]["metrics"][split_name.value] = write_normalized_csv(portion, path)
    data_provenance = {
        "schema_version": 1,
        "recorded_at": _now(),
        "mark_price_patch_dates": list(REQUIRED_MARK_PRICE_PATCH_DATES),
        "mark_price_patches": mark_patch_provenance,
        "mark_price_inserted_rows": int(
            sum(
                row["merge_provenance"]["inserted_rows"]
                for row in mark_patch_provenance
            )
        ),
        "post_merge_bar_quality": _bar_quality_rows(trades, marks, "1h"),
        "funding_coverage": funding_coverage,
        "funding_gap_policy": "fail_closed_never_zero",
    }
    manifest = build_manifest(
        CURRENT_BEST_UNIVERSE, "1h", args.data_cutoff, common, file_manifest,
        created_at=provisional.created_at,
    ).to_dict()
    manifest.update(
        {
            "run_id": args.run_id,
            "requested_experiment_budget": int(args.experiment_budget),
            "experiment_budget": budget,
            "max_drawdown_pct": max_drawdown,
            "starting_equity_usd": 200.0,
            "leverage_sensitivity": list(range(1, 11)),
            "archive_contract": (
                "Official Binance USD-M monthly archives plus the two authorized daily "
                "markPriceKlines repairs, each verified against .CHECKSUM SHA-256"
            ),
            "coverage_boundaries": coverage_boundaries,
            "data_provenance_path": "data-provenance.json",
            "data_provenance_sha256": hash_payload(data_provenance),
            "mark_price_patch_archive_count": len(mark_patch_provenance),
            "mark_price_patch_inserted_rows": data_provenance["mark_price_inserted_rows"],
            "funding_coverage_status": "COMPLETE",
            "multiple_start_dates": multiple_start_dates,
            "multiple_start_policy": "fresh $200 flat accounts; indicators may use pre-start warm-up only",
        }
    )
    hypotheses = _hypotheses_for(getattr(args, "hypothesis_set", None))
    gate_manifest = _gate_manifest(max_drawdown)
    store = ArtifactStore(artifact_root, args.run_id)
    store.initialize_run(manifest, hypotheses, gate_manifest)
    store.immutable_json("data-provenance.json", data_provenance)
    executable = [row["experiment_id"] for row in hypotheses if row.get("status") is None]
    store.update_state(
        {
            "run_id": args.run_id,
            "phase": "RESEARCH",
            "experiment_budget": budget,
            "experiments_completed": 0,
            "pending_experiments": executable,
            "review_pending": None,
            "validation_champion": None,
            "loop_complete": False,
            "stop_reason": None,
            "updated_at": _now(),
        }
    )
    print(json.dumps({"run_id": args.run_id, "budget": budget, "manifest_hash": hash_payload(manifest)}))
    return 0


def _read_cached(path_metadata: Mapping[str, Any], time_column: str) -> pd.DataFrame:
    path = Path(path_metadata["path"])
    if sha256_file(path) != path_metadata["sha256"]:
        raise ArtifactIntegrityError(f"cached source checksum mismatch: {path}")
    frame = pd.read_csv(path, compression="gzip")
    if time_column in frame:
        frame[time_column] = pd.to_datetime(frame[time_column], utc=True, format="mixed")
        frame = frame.set_index(time_column, drop=False)
    return frame


def _load_splits(
    manifest: Mapping[str, Any],
    splits: Iterable[SplitName],
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    split_names = tuple(split.value for split in splits)
    trades: dict[str, pd.DataFrame] = {}
    marks: dict[str, pd.DataFrame] = {}
    funding: dict[str, pd.DataFrame] = {}
    for symbol in manifest["symbols"]:
        row = manifest["files"][symbol]
        trades[symbol] = concatenate_archives(
            (_read_cached(row["trade"][name], "open_time") for name in split_names), "open_time"
        )
        marks[symbol] = concatenate_archives(
            (_read_cached(row["mark"][name], "open_time") for name in split_names), "open_time"
        )
        funding_frames = [_read_cached(row["funding"][name], "funding_time") for name in split_names]
        nonempty = [frame for frame in funding_frames if len(frame)]
        if nonempty:
            funding[symbol] = concatenate_archives(nonempty, "funding_time")
        else:
            funding[symbol] = pd.DataFrame(columns=("funding_time", "funding_rate"))
    return trades, marks, funding


def _load_final_evaluation_splits(
    manifest: Mapping[str, Any], receipt: Path
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """Record final access before the sole final-containing cache load."""

    write_json_create_once(
        receipt,
        {
            "role": "independent_final_reviewer",
            "read_at": _now(),
        },
    )
    return _load_splits(manifest, tuple(SplitName))


def _resample_maps(
    trades: Mapping[str, pd.DataFrame], marks: Mapping[str, pd.DataFrame], timeframe: str
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    if timeframe == "1h":
        return dict(trades), dict(marks)
    return (
        {symbol: resample_closed_bars(frame, timeframe) for symbol, frame in trades.items()},
        {symbol: resample_closed_bars(frame, timeframe) for symbol, frame in marks.items()},
    )


def _slice_map(
    frames: Mapping[str, pd.DataFrame], lower: str, upper: str, column: str = "open_time"
) -> dict[str, pd.DataFrame]:
    output = {}
    for symbol, frame in frames.items():
        values = pd.to_datetime(frame[column], utc=True)
        output[symbol] = frame.loc[(values >= pd.Timestamp(lower)) & (values < pd.Timestamp(upper))].copy()
    return output


def _evaluation_inputs(
    spec: ExperimentSpec,
    manifest: Mapping[str, Any],
    evaluation_split: SplitName,
    loaded: tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame]],
    evaluation_start: str | pd.Timestamp | None = None,
) -> tuple[
    dict[str, pd.DataFrame],
    dict[str, pd.DataFrame],
    dict[str, pd.DataFrame],
    dict[str, pd.DataFrame],
]:
    trades, marks, funding = loaded
    resampled_trade, resampled_mark = _resample_maps(trades, marks, spec.timeframe)
    targets = compile_strategy(spec).targets(resampled_trade)
    # Compilers may need a benchmark context symbol (for example BTC), but the
    # simulator must allocate capital only to the preregistered universe.
    resampled_trade = {symbol: resampled_trade[symbol] for symbol in spec.universe}
    resampled_mark = {symbol: resampled_mark[symbol] for symbol in spec.universe}
    targets = {symbol: targets[symbol] for symbol in spec.universe}
    split = SplitManifest.from_dict(manifest["split"])
    lower, upper = split.interval(evaluation_split)
    if evaluation_start is not None:
        requested_lower = pd.Timestamp(evaluation_start)
        requested_lower = (
            requested_lower.tz_localize("UTC")
            if requested_lower.tzinfo is None
            else requested_lower.tz_convert("UTC")
        )
        if requested_lower < pd.Timestamp(lower) or requested_lower >= pd.Timestamp(upper):
            raise ValueError("cohort start is outside the requested evaluation split")
        lower = requested_lower.isoformat()
    eval_trade = _slice_map(resampled_trade, lower, upper)
    eval_mark = _slice_map(resampled_mark, lower, upper)
    eval_targets = {
        symbol: frame.loc[
            (frame.index >= pd.Timestamp(lower)) & (frame.index < pd.Timestamp(upper))
        ].copy()
        for symbol, frame in targets.items()
    }
    eval_funding: dict[str, pd.DataFrame] = {}
    for symbol in spec.universe:
        frame = funding[symbol]
        if frame.empty:
            eval_funding[symbol] = frame
            continue
        values = pd.to_datetime(frame["funding_time"], utc=True)
        eval_funding[symbol] = frame.loc[
            (values >= pd.Timestamp(lower)) & (values < pd.Timestamp(upper))
        ].copy()
    return eval_trade, eval_targets, eval_mark, eval_funding


def _simulate_spec(
    spec: ExperimentSpec,
    manifest: Mapping[str, Any],
    allowed_splits: tuple[SplitName, ...],
    evaluation_split: SplitName,
    scenario: ExecutionScenario | None = None,
    loaded: tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame]] | None = None,
    evaluation_start: str | pd.Timestamp | None = None,
) -> SimulationResult:
    if evaluation_split not in allowed_splits:
        raise PermissionError("evaluation split was not loaded by this command")
    loaded = loaded or _load_splits(manifest, allowed_splits)
    eval_trade, eval_targets, eval_mark, eval_funding = _evaluation_inputs(
        spec, manifest, evaluation_split, loaded, evaluation_start=evaluation_start
    )
    return PortfolioSimulator(scenario or spec.scenarios[0], strategy_id=spec.strategy_id).run(
        eval_trade, eval_targets, eval_mark, eval_funding
    )


def _write_evaluation(
    directory: Path,
    result: SimulationResult,
    baselines: Mapping[str, Any] | None = None,
    start_date_results: Mapping[str | pd.Timestamp, SimulationResult] | None = None,
) -> dict[str, Any]:
    metrics = generate_metrics(
        result,
        baselines=baselines,
        start_date_results=start_date_results,
    )
    write_metrics_artifacts(directory, metrics, result)
    return metrics


def command_benchmark(args: argparse.Namespace) -> int:
    store = ArtifactStore(args.artifact_root, args.run_id)
    manifest = load_json(store.run_dir / "manifest.json")
    state = store.load_state()
    benchmark_root = store.run_dir / "benchmark"
    if benchmark_root.exists() and any(benchmark_root.iterdir()):
        raise ImmutableArtifactError("benchmark artifacts already exist")
    if state.get("phase") == "INVALID_DATA":
        benchmark_root.mkdir(parents=True, exist_ok=True)
        write_json_create_once(
            benchmark_root / "unavailable.json",
            {
                "status": "NOT_RUN_INVALID_DATA",
                "reason": state.get("stop_reason"),
                "data_integrity_sha256": manifest.get("data_integrity_sha256"),
                "final_test_accessed": False,
            },
        )
        print(json.dumps({"benchmark": "NOT_RUN_INVALID_DATA", "reason": state.get("stop_reason")}))
        return 0
    benchmark_root.mkdir(parents=True, exist_ok=True)
    loaded = _load_splits(manifest, (SplitName.TRAIN, SplitName.VALIDATION))
    output = {}
    for label, spec in (("current-best", current_best_spec()), ("buy-and-hold", buy_and_hold_spec())):
        output[label] = {}
        for split_name in (SplitName.TRAIN, SplitName.VALIDATION):
            result = _simulate_spec(
                spec, manifest, (SplitName.TRAIN, SplitName.VALIDATION), split_name, loaded=loaded
            )
            output[label][split_name.value] = _write_evaluation(
                benchmark_root / label / split_name.value, result
            )
    write_json_create_once(benchmark_root / "summary.json", output)
    print(json.dumps({key: value["validation"]["summary"] for key, value in output.items()}))
    return 0


def _hypothesis_spec(store: ArtifactStore, experiment_id: str) -> ExperimentSpec:
    rows = load_json(store.run_dir / "hypotheses.json")
    row = next((item for item in rows if item.get("experiment_id") == experiment_id), None)
    if row is None or row.get("status") is not None:
        raise ValueError(f"experiment is not executable: {experiment_id}")
    clean = {key: value for key, value in row.items() if key not in {"queue_order", "spec_hash", "professional_method_note"}}
    spec = ExperimentSpec.from_dict(clean)
    if row["spec_hash"] != spec.spec_hash:
        raise ArtifactIntegrityError("frozen hypothesis hash mismatch")
    return spec


def command_experiment(args: argparse.Namespace) -> int:
    store = ArtifactStore(args.artifact_root, args.run_id)
    state = store.load_state()
    if state["loop_complete"] or state["phase"] != "RESEARCH":
        raise ValueError("research loop is not accepting experiments")
    if state["review_pending"]:
        raise ValueError("the previous experiment needs independent review")
    if state["experiments_completed"] >= state["experiment_budget"]:
        raise ValueError("registered experiment budget is exhausted")
    experiment_id = args.experiment_id or state["pending_experiments"][0]
    if experiment_id not in state["pending_experiments"]:
        raise ValueError("experiment is not pending in the frozen queue")
    spec = _hypothesis_spec(store, experiment_id)
    store.register_experiment(spec)
    manifest = load_json(store.run_dir / "manifest.json")
    loaded = _load_splits(manifest, (SplitName.TRAIN, SplitName.VALIDATION))
    train_result = _simulate_spec(
        spec, manifest, (SplitName.TRAIN, SplitName.VALIDATION), SplitName.TRAIN, loaded=loaded
    )
    validation_result = _simulate_spec(
        spec, manifest, (SplitName.TRAIN, SplitName.VALIDATION), SplitName.VALIDATION, loaded=loaded
    )
    baseline_path = store.run_dir / "benchmark" / "current-best" / "validation" / "metrics.json"
    baseline = load_json(baseline_path)
    train_metrics = generate_metrics(train_result)
    validation_metrics = generate_metrics(validation_result, baselines={"current_best": baseline["summary"]})
    validation_stress = []
    for scenario in adverse_scenarios(spec.scenarios[0])[1:]:
        stress_result = _simulate_spec(
            spec,
            manifest,
            (SplitName.TRAIN, SplitName.VALIDATION),
            SplitName.VALIDATION,
            scenario=scenario,
            loaded=loaded,
        )
        validation_stress.append(_summary_for_sensitivity(stress_result))
    validation_inputs = _evaluation_inputs(spec, manifest, SplitName.VALIDATION, loaded)
    validation_outage_result, validation_outage = _outage_stress(
        spec, *validation_inputs, reference=validation_result
    )
    validation_stress.append(validation_outage)
    ledgers = {
        "validation-ledger": validation_result.ledger_records(),
        "validation-trades": validation_result.trade_records(),
        "validation-equity": validation_result.equity_records(),
    }
    if validation_outage_result is not None:
        ledgers["validation-outage-ledger"] = validation_outage_result.ledger_records()
    store.write_experiment_results(
        experiment_id,
        {
            "experiment_id": experiment_id,
            "spec_hash": spec.spec_hash,
            "train": train_metrics,
            "validation": validation_metrics,
            "validation_stress": validation_stress,
            "final_test_accessed": False,
        },
        ledgers,
    )
    state["review_pending"] = experiment_id
    state["updated_at"] = _now()
    store.update_state(state)
    print(json.dumps({"experiment_id": experiment_id, "validation": validation_metrics["summary"]}))
    return 0


def _validation_review_audit(result: Mapping[str, Any]) -> RobustnessAudit:
    stress_rows = result.get("validation_stress", [])
    cost_rows = [row for row in stress_rows if row.get("scenario") == "double-cost"]
    delayed_rows = [row for row in stress_rows if row.get("scenario") == "delayed-stop"]
    outage_rows = [row for row in stress_rows if row.get("scenario") == "synchronized-outage"]
    return RobustnessAudit(
        final_test_runs=0,
        cost_stress_passed=bool(cost_rows) and all(
            _blocking_stress_passed(row, require_profit=True) for row in cost_rows
        ),
        delayed_stop_stress_passed=bool(delayed_rows) and all(
            _blocking_stress_passed(row) for row in delayed_rows
        ),
        outage_stress_passed=bool(outage_rows) and all(
            bool(row.get("exercised"))
            and int(row.get("failed_stop_outage_events", 0)) > 0
            and _blocking_stress_passed(row)
            for row in outage_rows
        ),
    )


def _derive_review_chain(store: ArtifactStore) -> dict[str, Any]:
    """Recompute the ordered independent decisions without trusting root state."""

    hypotheses = load_json(store.run_dir / "hypotheses.json")
    executable = sorted(
        (row for row in hypotheses if row.get("status") is None),
        key=lambda row: int(row["queue_order"]),
    )
    executable_ids = [str(row["experiment_id"]) for row in executable]
    if len(executable_ids) != len(set(executable_ids)):
        raise ArtifactIntegrityError("frozen experiment queue contains duplicate IDs")
    manifest = load_json(store.run_dir / "manifest.json")
    budget = int(manifest["experiment_budget"])
    directories = sorted(
        path.name for path in store.experiments_dir.iterdir() if path.is_dir()
    )
    if len(directories) > budget:
        raise ArtifactIntegrityError("registered experiments exceed the frozen budget")
    expected_prefix = executable_ids[: len(directories)]
    if set(directories) != set(expected_prefix):
        raise ArtifactIntegrityError("experiments were not registered in frozen queue order")

    champion_id: str | None = None
    champion_metrics = load_json(
        store.run_dir / "benchmark" / "current-best" / "validation" / "metrics.json"
    )
    reviewed: list[str] = []
    review_records: list[dict[str, Any]] = []
    review_pending: str | None = None
    for experiment_id in expected_prefix:
        frozen = _hypothesis_spec(store, experiment_id)
        registered = store.registered_spec(experiment_id)
        if registered.spec_hash != frozen.spec_hash:
            raise ArtifactIntegrityError(
                f"registered spec differs from frozen queue: {experiment_id}"
            )
        result_path = store.experiments_dir / experiment_id / "result" / "metrics.json"
        if not result_path.is_file():
            raise ArtifactIntegrityError(f"registered experiment has no result: {experiment_id}")
        result = load_json(result_path)
        if result.get("spec_hash") != registered.spec_hash:
            raise ArtifactIntegrityError(f"result spec hash mismatch: {experiment_id}")
        if result.get("final_test_accessed") is not False:
            raise ArtifactIntegrityError(f"experiment accessed final data: {experiment_id}")
        review_path = store.experiments_dir / experiment_id / "review.json"
        if not review_path.is_file():
            if experiment_id != expected_prefix[-1]:
                raise ArtifactIntegrityError("an earlier experiment is missing its review")
            review_pending = experiment_id
            break
        decision = validation_promotion(
            result["validation"], champion_metrics, _validation_review_audit(result)
        )
        review = load_json(review_path)
        for key, expected in decision.to_dict().items():
            if not _payloads_close(review.get(key), expected):
                raise ArtifactIntegrityError(
                    f"independent review decision does not recompute: {experiment_id}:{key}"
                )
        if review.get("spec_hash") != registered.spec_hash:
            raise ArtifactIntegrityError(f"review spec hash mismatch: {experiment_id}")
        if review.get("metrics_sha256") != sha256_file(result_path):
            raise ArtifactIntegrityError(f"review metrics hash mismatch: {experiment_id}")
        reviewed.append(experiment_id)
        review_records.append(
            {
                "experiment_id": experiment_id,
                "review_sha256": sha256_file(review_path),
                "metrics_sha256": sha256_file(result_path),
                "spec_hash": registered.spec_hash,
                "promoted": decision.promoted,
            }
        )
        if decision.promoted:
            champion_id = experiment_id
            champion_metrics = result["validation"]
    pending_experiments = [
        experiment_id for experiment_id in executable_ids if experiment_id not in reviewed
    ]
    return {
        "budget": budget,
        "executable_ids": executable_ids,
        "experiments_completed": len(reviewed),
        "pending_experiments": pending_experiments,
        "review_pending": review_pending,
        "champion_id": champion_id,
        "review_records": review_records,
        "queue_sha256": sha256_file(store.run_dir / "hypotheses.json"),
        "baseline_metrics_sha256": sha256_file(
            store.run_dir / "benchmark" / "current-best" / "validation" / "metrics.json"
        ),
    }


def _reconcile_review_state(
    state: Mapping[str, Any], chain: Mapping[str, Any], require_terminal: bool
) -> None:
    checks = {
        "experiments_completed": chain["experiments_completed"],
        "pending_experiments": chain["pending_experiments"],
        "review_pending": chain["review_pending"],
        "validation_champion": chain["champion_id"],
        "experiment_budget": chain["budget"],
    }
    for key, expected in checks.items():
        if state.get(key) != expected:
            raise ArtifactIntegrityError(
                f"mutable research state disagrees with ordered reviews: {key}"
            )
    if require_terminal:
        queue_exhausted = not chain["pending_experiments"]
        budget_exhausted = chain["experiments_completed"] >= chain["budget"]
        if chain["review_pending"] is not None or not (queue_exhausted or budget_exhausted):
            raise ArtifactIntegrityError("ordered reviews have not reached the frozen stop policy")
        if state.get("phase") not in {"READY_FOR_FINAL", "FINALIZED"} or not state.get(
            "loop_complete"
        ):
            raise ArtifactIntegrityError("research state is not terminal for final review")


def _champion_lock_payload(store: ArtifactStore, chain: Mapping[str, Any]) -> dict[str, Any]:
    champion_id = chain["champion_id"]
    champion = None
    if champion_id:
        spec = store.registered_spec(champion_id)
        champion = {
            "experiment_id": champion_id,
            "spec_hash": spec.spec_hash,
            "validation_metrics_sha256": sha256_file(
                store.experiments_dir / champion_id / "result" / "metrics.json"
            ),
        }
    return {
        "schema_version": 1,
        "run_id": store.run_id,
        "queue_sha256": chain["queue_sha256"],
        "baseline_metrics_sha256": chain["baseline_metrics_sha256"],
        "ordered_review_decisions": chain["review_records"],
        "experiments_completed": chain["experiments_completed"],
        "champion": champion,
    }


def command_review(args: argparse.Namespace) -> int:
    store = ArtifactStore(args.artifact_root, args.run_id)
    state = store.load_state()
    if state.get("phase") == "INVALID_DATA" and state.get("loop_complete"):
        write_json_create_once(
            store.run_dir / "invalid-data-review.json",
            {
                "verdict": "INVALID_DATA_CONFIRMED",
                "reason": state.get("stop_reason"),
                "experiments_completed": int(state.get("experiments_completed", 0)),
                "final_test_accessed": False,
                "reviewed_at": _now(),
                "reviewer_role": "independent_experiment_reviewer",
            },
        )
        print(json.dumps({"verdict": "INVALID_DATA_CONFIRMED", "run_id": args.run_id}))
        return 0
    experiment_id = args.experiment_id or state.get("review_pending")
    if not experiment_id or state.get("review_pending") != experiment_id:
        raise ValueError("no matching experiment awaits independent review")
    chain = _derive_review_chain(store)
    _reconcile_review_state(state, chain, require_terminal=False)
    if chain["review_pending"] != experiment_id:
        raise ArtifactIntegrityError("review target is not next in the frozen queue")
    result_path = store.experiments_dir / experiment_id / "result" / "metrics.json"
    result = load_json(result_path)
    candidate = result["validation"]
    champion_reference = chain["champion_id"]
    if champion_reference:
        champion = load_json(store.experiments_dir / champion_reference / "result" / "metrics.json")["validation"]
    else:
        champion = load_json(store.run_dir / "benchmark" / "current-best" / "validation" / "metrics.json")
    audit = _validation_review_audit(result)
    decision = validation_promotion(candidate, champion, audit)
    write_json_create_once(
        store.experiments_dir / experiment_id / "review.json",
        {
            **decision.to_dict(),
            "spec_hash": store.registered_spec(experiment_id).spec_hash,
            "metrics_sha256": sha256_file(result_path),
            "reviewed_at": _now(),
            "reviewer_role": "independent_experiment_reviewer",
        },
    )
    if decision.promoted:
        state["validation_champion"] = experiment_id
        atomic_write_json(
            store.run_dir / "validation-champion.json",
            {
                "experiment_id": experiment_id,
                "spec_hash": store.registered_spec(experiment_id).spec_hash,
                "metrics_path": f"experiments/{experiment_id}/result/metrics.json",
                "promoted_at": _now(),
            },
        )
    state["pending_experiments"] = [item for item in state["pending_experiments"] if item != experiment_id]
    state["experiments_completed"] += 1
    state["review_pending"] = None
    if state["experiments_completed"] >= state["experiment_budget"]:
        state["loop_complete"] = True
        state["phase"] = "READY_FOR_FINAL"
        state["stop_reason"] = "budget_exhausted"
    elif not state["pending_experiments"]:
        state["loop_complete"] = True
        state["phase"] = "READY_FOR_FINAL"
        state["stop_reason"] = "queue_exhausted"
    state["updated_at"] = _now()
    store.update_state(state)
    print(json.dumps({"experiment_id": experiment_id, **decision.to_dict()}))
    return 0


def _summary_for_sensitivity(result: SimulationResult) -> dict[str, Any]:
    summary = generate_metrics(result)["summary"]
    return {
        "leverage": result.scenario.leverage,
        "scenario": result.scenario.name,
        "starting_equity_usd": summary["starting_equity_usd"],
        "ending_equity_usd": summary["ending_equity_usd"],
        "minimum_equity_usd": summary["minimum_equity_usd"],
        "profit_usd": summary["profit_usd"],
        "max_drawdown_pct": summary["max_drawdown_pct"],
        "near_ruin": summary["near_ruin"],
        "ruined": summary["ruined"],
        "liquidation_count": summary["liquidation_count"],
        "failed_stop_outage_events": int(
            (result.ledger["reason"] == "failed_stop_outage").sum()
        ) if len(result.ledger) else 0,
    }


def _blocking_stress_passed(row: Mapping[str, Any], require_profit: bool = False) -> bool:
    starting = float(row.get("starting_equity_usd", 200.0))
    minimum = float(row.get("minimum_equity_usd", 0.0))
    return bool(
        (not require_profit or float(row.get("profit_usd", 0.0)) > 0)
        and not bool(row.get("ruined", True))
        and not bool(row.get("near_ruin", minimum <= starting * 0.2))
        and int(row.get("liquidation_count", 1)) == 0
        and float(row.get("max_drawdown_pct", 100.0)) < 46.0
        and minimum > starting * 0.2
    )


def _outage_stress(
    spec: ExperimentSpec,
    eval_trade: Mapping[str, pd.DataFrame],
    eval_targets: Mapping[str, pd.DataFrame],
    eval_mark: Mapping[str, pd.DataFrame],
    eval_funding: Mapping[str, pd.DataFrame],
    reference: SimulationResult,
) -> tuple[SimulationResult | None, dict[str, Any]]:
    """Exercise a deterministic outage only while exposure is carried."""

    curve = reference.equity_curve.copy()
    curve["timestamp"] = pd.to_datetime(curve["timestamp"], utc=True)
    eligible = [
        curve.iloc[index]["timestamp"]
        for index in range(1, len(curve))
        if int(curve.iloc[index - 1]["positions"]) > 0
        and curve.iloc[index]["timestamp"] in next(iter(eval_trade.values())).index
    ]
    if not eligible:
        base = _summary_for_sensitivity(reference)
        return None, {
            **base,
            "scenario": "synchronized-outage",
            "outage_timestamp": None,
            "exposed_positions_before": 0,
            "failed_stop_outage_events": 0,
            "exercised": False,
            "reason": "no_exposed_bar_available",
        }
    outage_timestamp = eligible[len(eligible) // 2]
    outage_trade = {symbol: frame.copy() for symbol, frame in eval_trade.items()}
    outage_mark = {symbol: frame.copy() for symbol, frame in eval_mark.items()}
    price_columns = ("open", "high", "low", "close")
    for symbol in spec.universe:
        outage_trade[symbol].loc[outage_timestamp, list(price_columns)] = float("nan")
        outage_mark[symbol].loc[outage_timestamp, list(price_columns)] = float("nan")
    outage_scenario = replace(spec.scenarios[0], name="synchronized-outage", stop_delay_bps=50.0)
    result = PortfolioSimulator(outage_scenario, spec.strategy_id).run(
        outage_trade, eval_targets, outage_mark, eval_funding
    )
    row = _summary_for_sensitivity(result)
    prior = curve[curve["timestamp"] < outage_timestamp].iloc[-1]
    row.update(
        {
            "outage_timestamp": outage_timestamp.isoformat(),
            "exposed_positions_before": int(prior["positions"]),
            "exercised": bool(row["failed_stop_outage_events"] > 0),
            "reason": "deterministic_exposed_bar",
        }
    )
    return result, row


def _parameter_neighbors(spec: ExperimentSpec) -> list[ExperimentSpec]:
    """Generate a fixed local neighborhood without selecting on final results."""

    excluded = {"stop_pct", "target_pct", "bars_per_year"}
    period_names = {
        "fast", "slow", "btc_ma", "window", "regime", "lookback", "vol_window",
        "rebalance_bars", "flow_window", "vp_window", "mss_lookback",
    }
    neighbors: list[ExperimentSpec] = []
    for name in sorted(spec.parameters):
        value = spec.parameters[name]
        if name in excluded or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if name in period_names:
            candidates = sorted({max(2, int(round(float(value) * 0.9))), int(round(float(value) * 1.1))})
        else:
            candidates = [float(value) * 0.9, float(value) * 1.1]
        for candidate in candidates:
            if candidate == value:
                continue
            parameters = dict(spec.parameters)
            parameters[name] = candidate
            neighbors.append(
                ExperimentSpec(
                    experiment_id=f"ROBUST-{len(neighbors) + 1:02d}",
                    hypothesis=f"Fixed local sensitivity of {spec.experiment_id}: {name}={candidate}.",
                    strategy_id=spec.strategy_id,
                    parameters=parameters,
                    universe=spec.universe,
                    timeframe=spec.timeframe,
                    feature_sources=spec.feature_sources,
                    scenarios=(spec.scenarios[0],),
                    citations=spec.citations,
                )
            )
            if len(neighbors) >= 6:
                return neighbors
    return neighbors


def _paired_block_bootstrap(
    candidate: SimulationResult,
    baseline: SimulationResult,
    seed: int = 20261130,
    block_days: int = 7,
    samples: int = 2000,
) -> dict[str, Any]:
    """Deterministic paired daily-return bootstrap fixed before final review."""

    def daily_returns(result: SimulationResult) -> pd.Series:
        curve = result.equity_curve.copy()
        curve["timestamp"] = pd.to_datetime(curve["timestamp"], utc=True)
        endpoints = curve.set_index("timestamp")["equity"].resample("1D").last().dropna()
        returns = endpoints.pct_change()
        if len(endpoints):
            returns.iloc[0] = endpoints.iloc[0] / result.scenario.initial_equity - 1
        return returns.fillna(0.0)

    paired = pd.concat(
        (daily_returns(candidate).rename("candidate"), daily_returns(baseline).rename("baseline")),
        axis=1,
        join="inner",
    ).dropna()
    differences = (paired["candidate"] - paired["baseline"]).to_numpy(dtype=float)
    if len(differences) < max(30, block_days * 2):
        return {
            "method": "paired_moving_block_bootstrap",
            "seed": seed,
            "block_days": block_days,
            "samples": samples,
            "observations": int(len(differences)),
            "observed_excess_return_sum": float(differences.sum()),
            "lower_95pct_excess_return_sum": None,
            "probability_excess_above_zero": 0.0,
            "passed": False,
            "reason": "fewer_than_30_paired_daily_observations",
        }
    rng = np.random.default_rng(seed)
    starts = np.arange(0, max(1, len(differences) - block_days + 1))
    draws = np.empty(samples, dtype=float)
    blocks_needed = int(np.ceil(len(differences) / block_days))
    for sample in range(samples):
        selected = rng.choice(starts, size=blocks_needed, replace=True)
        values = np.concatenate(
            [differences[start : start + block_days] for start in selected]
        )[: len(differences)]
        draws[sample] = values.sum()
    lower = float(np.quantile(draws, 0.05))
    probability = float((draws > 0).mean())
    return {
        "method": "paired_moving_block_bootstrap",
        "seed": seed,
        "block_days": block_days,
        "samples": samples,
        "observations": int(len(differences)),
        "observed_excess_return_sum": float(differences.sum()),
        "lower_95pct_excess_return_sum": lower,
        "probability_excess_above_zero": probability,
        "passed": bool(lower > 0 and probability >= 0.95),
        "reason": "preregistered_one_sided_95pct_threshold",
    }


def _invalid_gate_decision(
    state: Mapping[str, Any], manifest: Mapping[str, Any]
) -> GateDecision:
    reason = str(state.get("stop_reason") or manifest.get("invalid_reason") or "invalid market data")
    audit = RobustnessAudit(
        chronological_split=False,
        final_test_runs=0,
        cost_stress_passed=False,
        delayed_stop_stress_passed=False,
        outage_stress_passed=False,
        parameter_neighborhood_passed=False,
        multiple_start_dates_passed=False,
        statistical_test_passed=False,
        leave_one_symbol_out_passed=False,
        data_coverage_passed=False,
        notes=("Final-test data was not read because recorded mark-price coverage failed closed.",),
    )
    return GateDecision(
        verdict=GateVerdict.NO_CANDIDATE,
        reasons=("invalid_recorded_market_data", reason, "final_test_not_accessed"),
        candidate_profit_usd=None,
        candidate_drawdown_pct=None,
        baseline_profit_usd=None,
        baseline_drawdown_pct=None,
        max_drawdown_pct=manifest.get("max_drawdown_pct"),
        robustness=audit,
    )


def _finalize_invalid_data(
    store: ArtifactStore, state: dict[str, Any], manifest: Mapping[str, Any]
) -> int:
    final_dir = store.run_dir / "final"
    if final_dir.exists():
        raise ImmutableArtifactError("final artifacts already exist")
    final_dir.mkdir(parents=True)
    reason = str(state.get("stop_reason") or manifest.get("invalid_reason") or "invalid market data")
    write_json_create_once(
        final_dir / "data-invalid.json",
        {
            "status": "INVALID_DATA",
            "reason": reason,
            "final_test_accessed": False,
            "validation_champion": None,
            "experiments_completed": int(state.get("experiments_completed", 0)),
        },
    )
    write_json_create_once(final_dir / "pareto.json", [])
    write_json_create_once(final_dir / "leverage-sensitivity.json", [])
    decision = _invalid_gate_decision(state, manifest)
    final_evidence_hashes = {
        path.relative_to(final_dir).as_posix(): sha256_file(path)
        for path in final_dir.rglob("*") if path.is_file()
    }
    gate = {
        **decision.to_dict(),
        "final_artifact_hashes": final_evidence_hashes,
        "reviewed_at": _now(),
        "reviewer_role": "independent_final_reviewer",
    }
    store.write_terminal_decision(gate)
    state["phase"] = "FINALIZED"
    state["terminal_verdict"] = GateVerdict.NO_CANDIDATE.value
    state["invalid_data"] = True
    state["updated_at"] = _now()
    store.update_state(state)
    store.seal_checksums()
    print(json.dumps(decision.to_dict()))
    return 0


def command_finalize(args: argparse.Namespace) -> int:
    store = ArtifactStore(args.artifact_root, args.run_id)
    state = store.load_state()
    manifest = load_json(store.run_dir / "manifest.json")
    if state.get("phase") == "INVALID_DATA" and state.get("loop_complete"):
        return _finalize_invalid_data(store, state, manifest)
    if state["phase"] != "READY_FOR_FINAL" or not state["loop_complete"]:
        raise ValueError("research loop has not reached a valid terminal state")
    chain = _derive_review_chain(store)
    _reconcile_review_state(state, chain, require_terminal=True)
    champion_id = chain["champion_id"]
    final_dir = store.run_dir / "final"
    if final_dir.exists():
        raise ImmutableArtifactError("final test artifacts already exist")
    champion_lock = store.run_dir / "validation-champion-lock.json"
    write_json_create_once(champion_lock, _champion_lock_payload(store, chain))
    final_dir.mkdir(parents=True)
    receipt = final_dir / "final-read-receipt.json"
    # Write the immutable receipt before the only cache load that contains final rows.
    loaded_all = _load_final_evaluation_splits(manifest, receipt)

    baseline_spec = current_best_spec()
    buy_hold = buy_and_hold_spec()
    baseline_result = _simulate_spec(
        baseline_spec, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=loaded_all
    )
    buy_hold_result = _simulate_spec(
        buy_hold, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=loaded_all
    )
    baseline_cohort_results: dict[str, SimulationResult] = {}
    for index, start_date in enumerate(manifest.get("multiple_start_dates", []), start=1):
        cohort_result = _simulate_spec(
            baseline_spec,
            manifest,
            tuple(SplitName),
            SplitName.FINAL_TEST,
            loaded=loaded_all,
            evaluation_start=start_date,
        )
        baseline_cohort_results[str(start_date)] = cohort_result
        _write_evaluation(
            final_dir / "current-best-multiple-starts" / f"cohort-{index:02d}",
            cohort_result,
        )
    baseline_metrics = _write_evaluation(
        final_dir / "current-best",
        baseline_result,
        start_date_results=baseline_cohort_results,
    )
    buy_hold_metrics = _write_evaluation(final_dir / "buy-and-hold", buy_hold_result)

    candidate_metrics = None
    candidate_spec = None
    sensitivity_rows: list[dict[str, Any]] = []
    stress_passed = delayed_passed = True
    outage_passed = neighborhood_passed = starts_passed = loso_passed = statistical_passed = True
    robustness_notes: list[str] = []
    cohort_rows: list[dict[str, Any]] = list(
        baseline_metrics.get("start_date_cohorts", [])
    )
    if champion_id:
        candidate_spec = store.registered_spec(champion_id)
        candidate_result = _simulate_spec(
            candidate_spec, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=loaded_all
        )
        eval_trade, eval_targets, eval_mark, eval_funding = _evaluation_inputs(
            candidate_spec, manifest, SplitName.FINAL_TEST, loaded_all
        )

        # Each frozen start is a separate flat $200 account. Signals retain only
        # pre-start indicator warm-up from the sealed in-memory data.
        cohort_results: dict[str, SimulationResult] = {}
        for index, start_date in enumerate(manifest.get("multiple_start_dates", []), start=1):
            cohort_result = _simulate_spec(
                candidate_spec,
                manifest,
                tuple(SplitName),
                SplitName.FINAL_TEST,
                loaded=loaded_all,
                evaluation_start=start_date,
            )
            cohort_results[str(start_date)] = cohort_result
            _write_evaluation(
                final_dir / "multiple-starts" / f"cohort-{index:02d}", cohort_result
            )
        candidate_metrics = _write_evaluation(
            final_dir / "candidate",
            candidate_result,
            baselines={
                "current_best": baseline_metrics["summary"],
                "buy_and_hold": buy_hold_metrics["summary"],
            },
            start_date_results=cohort_results,
        )
        cohort_rows = list(candidate_metrics.get("start_date_cohorts", []))

        statistical = _paired_block_bootstrap(candidate_result, baseline_result)
        write_json_create_once(final_dir / "paired-bootstrap.json", statistical)
        statistical_passed = bool(statistical["passed"])

        sensitivity = leverage_sensitivity(
            eval_trade, eval_targets, eval_mark, eval_funding,
            base_scenario=candidate_spec.scenarios[0], strategy_id=candidate_spec.strategy_id,
        )
        sensitivity_rows = [_summary_for_sensitivity(result) for result in sensitivity.values()]
        stress_results = []
        for scenario in adverse_scenarios(candidate_spec.scenarios[0]):
            result = PortfolioSimulator(scenario, candidate_spec.strategy_id).run(
                eval_trade, eval_targets, eval_mark, eval_funding
            )
            stress_results.append(_summary_for_sensitivity(result))
        write_json_create_once(final_dir / "stress-scenarios.json", stress_results)
        cost_rows = [row for row in stress_results if row["scenario"] == "double-cost"]
        delayed_rows = [row for row in stress_results if row["scenario"] == "delayed-stop"]
        stress_passed = bool(cost_rows) and all(
            _blocking_stress_passed(row, require_profit=True) for row in cost_rows
        )
        delayed_passed = bool(delayed_rows) and all(
            _blocking_stress_passed(row) for row in delayed_rows
        )

        outage_result, outage_row = _outage_stress(
            candidate_spec,
            eval_trade,
            eval_targets,
            eval_mark,
            eval_funding,
            candidate_result,
        )
        write_json_create_once(final_dir / "outage-stress.json", outage_row)
        if outage_result is not None:
            _write_evaluation(final_dir / "outage-stress-evidence", outage_result)
        outage_passed = bool(
            outage_row.get("exercised")
            and int(outage_row.get("failed_stop_outage_events", 0)) > 0
            and _blocking_stress_passed(outage_row)
        )

        neighborhood_rows: list[dict[str, Any]] = []
        for neighbor in _parameter_neighbors(candidate_spec):
            neighbor_result = _simulate_spec(
                neighbor, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=loaded_all
            )
            row = _summary_for_sensitivity(neighbor_result)
            row["parameters"] = dict(neighbor.parameters)
            neighborhood_rows.append(row)
        write_json_create_once(final_dir / "parameter-neighborhood.json", neighborhood_rows)
        positive_neighbors = sum(row["profit_usd"] > 0 for row in neighborhood_rows)
        neighborhood_passed = bool(neighborhood_rows) and (
            positive_neighbors / len(neighborhood_rows) >= 0.6
            and all(_blocking_stress_passed(row) for row in neighborhood_rows)
        )

        loso_rows: list[dict[str, Any]] = []
        for omitted in candidate_spec.universe:
            reduced = tuple(symbol for symbol in candidate_spec.universe if symbol != omitted)
            if not reduced:
                continue
            loso_spec = ExperimentSpec(
                experiment_id=f"LOSO-{omitted}",
                hypothesis=f"Fixed leave-one-symbol-out audit omitting {omitted}.",
                strategy_id=candidate_spec.strategy_id,
                parameters=candidate_spec.parameters,
                universe=reduced,
                timeframe=candidate_spec.timeframe,
                feature_sources=candidate_spec.feature_sources,
                scenarios=(candidate_spec.scenarios[0],),
                citations=candidate_spec.citations,
            )
            loso_result = _simulate_spec(
                loso_spec, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=loaded_all
            )
            row = _summary_for_sensitivity(loso_result)
            row["omitted_symbol"] = omitted
            loso_rows.append(row)
        write_json_create_once(final_dir / "leave-one-symbol-out.json", loso_rows)
        profitable_loso = sum(row["profit_usd"] > 0 for row in loso_rows)
        loso_passed = bool(loso_rows) and (
            profitable_loso / len(loso_rows) >= 0.7
            and all(_blocking_stress_passed(row) for row in loso_rows)
        )
        frozen_starts = list(manifest.get("multiple_start_dates", []))
        starts_passed = (
            len(frozen_starts) >= 3
            and len(cohort_rows) == len(frozen_starts)
            and sum(row["profit_usd"] > 0 for row in cohort_rows) >= 2
            and all(_blocking_stress_passed(row) for row in cohort_rows)
        )
        robustness_notes.append(
            "Final robustness artifacts were generated from the single sealed in-memory final read; "
            "multiple starts use fresh flat accounts and no check selected new parameters."
        )
    else:
        eval_trade, eval_targets, eval_mark, eval_funding = _evaluation_inputs(
            baseline_spec, manifest, SplitName.FINAL_TEST, loaded_all
        )
        sensitivity = leverage_sensitivity(
            eval_trade,
            eval_targets,
            eval_mark,
            eval_funding,
            base_scenario=baseline_spec.scenarios[0],
            strategy_id=baseline_spec.strategy_id,
        )
        sensitivity_rows = [
            _summary_for_sensitivity(result) for result in sensitivity.values()
        ]
    write_json_create_once(final_dir / "multiple-start-dates.json", cohort_rows)
    write_json_create_once(final_dir / "leverage-sensitivity.json", sensitivity_rows)

    audit = RobustnessAudit(
        final_test_runs=1,
        cost_stress_passed=stress_passed,
        delayed_stop_stress_passed=delayed_passed,
        outage_stress_passed=outage_passed,
        parameter_neighborhood_passed=neighborhood_passed,
        multiple_start_dates_passed=starts_passed,
        statistical_test_passed=statistical_passed,
        leave_one_symbol_out_passed=loso_passed,
        notes=tuple(robustness_notes),
    )
    decision = final_gate(
        candidate_metrics,
        baseline_metrics,
        audit=audit,
        max_drawdown_pct=manifest.get("max_drawdown_pct"),
    )
    candidates = [
        ("current-best", baseline_metrics),
        ("buy-and-hold", buy_hold_metrics),
    ]
    if candidate_metrics:
        candidates.append((champion_id, candidate_metrics))
    write_json_create_once(final_dir / "pareto.json", pareto_rows(candidates, "current-best"))
    final_evidence_hashes = {
        path.relative_to(final_dir).as_posix(): sha256_file(path)
        for path in final_dir.rglob("*") if path.is_file()
    }
    gate = {
        **decision.to_dict(),
        "final_artifact_hashes": final_evidence_hashes,
        "reviewed_at": _now(),
        "reviewer_role": "independent_final_reviewer",
    }
    validation_hashes = {
        "validation_champion_lock": sha256_file(champion_lock),
    }
    if champion_id:
        validation_hashes["validation_metrics"] = sha256_file(
            store.experiments_dir / champion_id / "result" / "metrics.json"
        )
    handoff = None
    if decision.approved and candidate_spec is not None:
        handoff = build_accepted_handoff(
            candidate_spec,
            decision,
            validation_hashes,
            final_evidence_hashes,
            approved_leverage=float(candidate_spec.scenarios[0].leverage),
        )
    store.write_terminal_decision(
        gate,
        accepted_candidate=handoff,
        validation_champion=champion_id,
        champion_spec_hash=candidate_spec.spec_hash if candidate_spec is not None else None,
        validation_artifact_hashes=validation_hashes,
    )
    state["phase"] = "FINALIZED"
    state["terminal_verdict"] = decision.verdict.value
    state["updated_at"] = _now()
    store.update_state(state)
    store.seal_checksums()
    print(json.dumps(decision.to_dict()))
    return 0


def command_render(args: argparse.Namespace) -> int:
    outputs = render_bundle(args.artifact_root, args.run_id)
    print(json.dumps({key: str(value) for key, value in outputs.items()}))
    return 0


def _verify_cache(manifest: Mapping[str, Any]) -> None:
    for symbol in manifest["symbols"]:
        for kind in manifest["files"][symbol].values():
            for metadata in kind.values():
                path = Path(metadata["path"])
                if not path.is_file() or sha256_file(path) != metadata["sha256"]:
                    raise ArtifactIntegrityError(f"cached source verification failed: {path}")


def _verify_data_provenance(store: ArtifactStore, manifest: Mapping[str, Any]) -> None:
    relative = manifest.get("data_provenance_path")
    if not relative:
        raise ArtifactIntegrityError("valid run is missing data provenance")
    path = store.run_dir / str(relative)
    payload = load_json(path)
    if hash_payload(payload) != manifest.get("data_provenance_sha256"):
        raise ArtifactIntegrityError("data provenance hash does not match manifest")
    patches = payload.get("mark_price_patches", [])
    if len(patches) != int(manifest.get("mark_price_patch_archive_count", -1)):
        raise ArtifactIntegrityError("mark-price patch archive count does not reconcile")
    inserted = sum(int(row["merge_provenance"]["inserted_rows"]) for row in patches)
    if inserted != int(manifest.get("mark_price_patch_inserted_rows", -1)):
        raise ArtifactIntegrityError("mark-price patch inserted-row count does not reconcile")
    for row in patches:
        archive_path = Path(row["archive_path"])
        checksum_path = Path(row["checksum_path"])
        if not archive_path.is_file() or sha256_file(archive_path) != row["archive_sha256"]:
            raise ArtifactIntegrityError(f"mark-price patch archive mismatch: {archive_path}")
        if not checksum_path.is_file() or sha256_file(checksum_path) != row["checksum_file_sha256"]:
            raise ArtifactIntegrityError(f"mark-price patch checksum mismatch: {checksum_path}")
        if row.get("checksum_sha256") != row.get("archive_sha256"):
            raise ArtifactIntegrityError("mark-price patch did not satisfy its Binance checksum")
    funding_rows = payload.get("funding_coverage", [])
    if len(funding_rows) != len(manifest["symbols"]):
        raise ArtifactIntegrityError("funding coverage does not include every symbol")
    for row in funding_rows:
        if row.get("status") != "COMPLETE" or row.get("missing_count") != 0:
            raise ArtifactIntegrityError(
                f"funding settlement coverage is incomplete for {row.get('symbol')}"
            )


def _payloads_close(left: Any, right: Any, tolerance: float = 1e-7) -> bool:
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return set(left) == set(right) and all(
            _payloads_close(left[key], right[key], tolerance) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _payloads_close(a, b, tolerance) for a, b in zip(left, right)
        )
    if (
        isinstance(left, (int, float)) and not isinstance(left, bool)
        and isinstance(right, (int, float)) and not isinstance(right, bool)
    ):
        left_value, right_value = float(left), float(right)
        return abs(left_value - right_value) <= tolerance * max(
            1.0, abs(left_value), abs(right_value)
        )
    return left == right


def _payload_mismatch_paths(
    left: Any, right: Any, path: str = "summary", tolerance: float = 1e-7
) -> list[str]:
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        missing = [f"{path}.{key}" for key in set(left).symmetric_difference(right)]
        for key in set(left).intersection(right):
            missing.extend(_payload_mismatch_paths(left[key], right[key], f"{path}.{key}", tolerance))
        return missing
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return [path]
        rows: list[str] = []
        for index, (a, b) in enumerate(zip(left, right)):
            rows.extend(_payload_mismatch_paths(a, b, f"{path}[{index}]", tolerance))
        return rows
    return [] if _payloads_close(left, right, tolerance) else [path]


def _sealed_result_from_directory(
    directory: Path, metrics: Mapping[str, Any] | None = None
) -> SimulationResult:
    metrics = dict(metrics or load_json(directory / "metrics.json"))
    summary = metrics["summary"]
    ledger = pd.read_csv(directory / "ledger.csv")
    trades = pd.read_csv(directory / "trades.csv")
    equity_curve = pd.read_csv(directory / "equity.csv")
    for frame, columns in (
        (ledger, ("timestamp",)),
        (trades, ("entry_time", "exit_time")),
        (equity_curve, ("timestamp",)),
    ):
        for column in columns:
            if column in frame:
                frame[column] = pd.to_datetime(frame[column], utc=True, format="mixed")
    return SimulationResult(
        scenario=ExecutionScenario.from_dict(metrics["scenario"]),
        strategy_id=str(metrics["strategy_id"]),
        ledger=ledger,
        trades=trades,
        equity_curve=equity_curve,
        ending_equity=float(summary["ending_equity_usd"]),
        ruined=bool(summary["ruined"]),
        liquidation_count=int(summary["liquidation_count"]),
    )


def _verify_metric_directory(directory: Path) -> None:
    metrics_path = directory / "metrics.json"
    ledger_path = directory / "ledger.csv"
    if not metrics_path.exists() or not ledger_path.exists():
        return
    metrics = load_json(metrics_path)
    ledger = pd.read_csv(ledger_path)
    summary = metrics["summary"]
    components = {
        "gross_pnl_usd": float(ledger["gross_pnl"].sum()) if len(ledger) else 0.0,
        "fees_usd": float(-ledger["fees"].sum()) if len(ledger) else 0.0,
        "slippage_usd": float(-ledger["slippage"].sum()) if len(ledger) else 0.0,
        "funding_pnl_usd": float(ledger["funding_pnl"].sum()) if len(ledger) else 0.0,
        "liquidation_pnl_usd": float(ledger["liquidation_pnl"].sum()) if len(ledger) else 0.0,
    }
    for key, actual in components.items():
        if abs(float(summary[key]) - actual) > 1e-7:
            raise ArtifactIntegrityError(f"metric/ledger mismatch in {metrics_path}: {key}")
    expected = (
        float(summary["starting_equity_usd"]) + components["gross_pnl_usd"]
        - components["fees_usd"] - components["slippage_usd"]
        + components["funding_pnl_usd"] + components["liquidation_pnl_usd"]
    )
    if abs(expected - float(summary["ending_equity_usd"])) > 1e-7:
        raise ArtifactIntegrityError(f"ending equity does not reconcile in {metrics_path}")
    trades_path = directory / "trades.csv"
    equity_path = directory / "equity.csv"
    if trades_path.is_file() and equity_path.is_file():
        replayed = _sealed_result_from_directory(directory, metrics)
        recomputed = generate_metrics(replayed)["summary"]
        if not _payloads_close(recomputed, summary):
            mismatches = ", ".join(_payload_mismatch_paths(recomputed, summary)[:8])
            raise ArtifactIntegrityError(
                f"sealed summary does not replay from ledgers: {metrics_path}: {mismatches}"
            )


def _verify_invalid_sources(store: ArtifactStore, manifest: Mapping[str, Any]) -> None:
    integrity_path = store.run_dir / str(manifest.get("data_integrity_path", "data-integrity.json"))
    integrity = load_json(integrity_path)
    if hash_payload(integrity) != manifest.get("data_integrity_sha256"):
        raise ArtifactIntegrityError("invalid-data evidence hash does not match manifest")
    if integrity.get("status") != "INVALID_DATA" or integrity.get("final_test_accessed") is not False:
        raise ArtifactIntegrityError("invalid-data evidence is malformed")
    rows = integrity.get("archive_files", [])
    if int(integrity.get("archive_file_count", -1)) != len(rows):
        raise ArtifactIntegrityError("invalid-data archive count does not reconcile")
    if int(integrity.get("archive_bytes", -1)) != sum(int(row["bytes"]) for row in rows):
        raise ArtifactIntegrityError("invalid-data archive bytes do not reconcile")
    for row in rows:
        path = Path(row["path"])
        if not path.is_file() or path.stat().st_size != int(row["bytes"]):
            raise ArtifactIntegrityError(f"invalid-data source archive is missing: {path}")
        if sha256_file(path) != row["sha256"]:
            raise ArtifactIntegrityError(f"invalid-data source archive hash mismatch: {path}")


def _recompute_final_audit(
    store: ArtifactStore,
    manifest: Mapping[str, Any],
    champion_id: str | None,
) -> RobustnessAudit:
    final_dir = store.run_dir / "final"
    final_reads = int((final_dir / "final-read-receipt.json").is_file())
    if not champion_id:
        return RobustnessAudit(final_test_runs=final_reads)

    stress_rows = load_json(final_dir / "stress-scenarios.json")
    cost_rows = [row for row in stress_rows if row.get("scenario") == "double-cost"]
    delayed_rows = [row for row in stress_rows if row.get("scenario") == "delayed-stop"]
    cost_passed = bool(cost_rows) and all(
        _blocking_stress_passed(row, require_profit=True) for row in cost_rows
    )
    delayed_passed = bool(delayed_rows) and all(
        _blocking_stress_passed(row) for row in delayed_rows
    )

    outage = load_json(final_dir / "outage-stress.json")
    outage_ledger = pd.read_csv(final_dir / "outage-stress-evidence" / "ledger.csv")
    failed_outage_events = int((outage_ledger["reason"] == "failed_stop_outage").sum())
    outage_passed = bool(
        outage.get("exercised")
        and failed_outage_events == int(outage.get("failed_stop_outage_events", -1))
        and failed_outage_events > 0
        and _blocking_stress_passed(outage)
    )

    neighbors = load_json(final_dir / "parameter-neighborhood.json")
    positive_neighbors = sum(float(row["profit_usd"]) > 0 for row in neighbors)
    neighborhood_passed = bool(neighbors) and (
        positive_neighbors / len(neighbors) >= 0.6
        and all(_blocking_stress_passed(row) for row in neighbors)
    )

    cohorts = load_json(final_dir / "multiple-start-dates.json")
    frozen_starts = list(manifest.get("multiple_start_dates", []))
    cohort_directories = sorted((final_dir / "multiple-starts").glob("cohort-*"))
    cohort_evidence_matches = len(cohort_directories) == len(cohorts)
    for row, directory in zip(cohorts, cohort_directories):
        metrics = load_json(directory / "metrics.json")
        summary = metrics["summary"]
        curve = pd.read_csv(directory / "equity.csv")
        expected = {
            "start_date": pd.Timestamp(curve.iloc[0]["timestamp"]).isoformat(),
            "end_date": pd.Timestamp(curve.iloc[-1]["timestamp"]).isoformat(),
            "starting_equity_usd": summary["starting_equity_usd"],
            "ending_equity_usd": summary["ending_equity_usd"],
            "minimum_equity_usd": summary["minimum_equity_usd"],
            "profit_usd": summary["profit_usd"],
            "return_pct": summary["return_pct"],
            "max_drawdown_pct": summary["max_drawdown_pct"],
            "ruined": summary["ruined"],
            "near_ruin": summary["near_ruin"],
            "liquidation_count": summary["liquidation_count"],
            "trade_count": summary["trade_count"],
        }
        cohort_evidence_matches = cohort_evidence_matches and all(
            _payloads_close(row.get(key), value) for key, value in expected.items()
        )
    starts_passed = bool(
        len(frozen_starts) >= 3
        and len(cohorts) == len(frozen_starts)
        and [row.get("requested_start_date") for row in cohorts] == frozen_starts
        and cohort_evidence_matches
        and sum(float(row["profit_usd"]) > 0 for row in cohorts) >= 2
        and all(bool(row.get("fresh_flat_account")) for row in cohorts)
        and all(_blocking_stress_passed(row) for row in cohorts)
    )

    loso_rows = load_json(final_dir / "leave-one-symbol-out.json")
    profitable_loso = sum(float(row["profit_usd"]) > 0 for row in loso_rows)
    loso_passed = bool(loso_rows) and (
        profitable_loso / len(loso_rows) >= 0.7
        and all(_blocking_stress_passed(row) for row in loso_rows)
    )

    stored_bootstrap = load_json(final_dir / "paired-bootstrap.json")
    candidate_result = _sealed_result_from_directory(final_dir / "candidate")
    baseline_result = _sealed_result_from_directory(final_dir / "current-best")
    replayed_bootstrap = _paired_block_bootstrap(candidate_result, baseline_result)
    if not _payloads_close(stored_bootstrap, replayed_bootstrap):
        raise ArtifactIntegrityError("paired bootstrap does not replay from sealed equity ledgers")

    coverage = manifest.get("coverage_boundaries", {})
    data_coverage_passed = bool(
        coverage.get("requested_start") == coverage.get("locked_common_start")
        and coverage.get("requested_last_open") == coverage.get("locked_common_end")
    )
    notes = (
        "Final robustness artifacts were generated from the single sealed in-memory final read; "
        "multiple starts use fresh flat accounts and no check selected new parameters.",
    )
    return RobustnessAudit(
        final_test_runs=final_reads,
        cost_stress_passed=cost_passed,
        delayed_stop_stress_passed=delayed_passed,
        outage_stress_passed=outage_passed,
        parameter_neighborhood_passed=neighborhood_passed,
        multiple_start_dates_passed=starts_passed,
        statistical_test_passed=bool(replayed_bootstrap["passed"]),
        leave_one_symbol_out_passed=loso_passed,
        data_coverage_passed=data_coverage_passed,
        notes=notes,
    )


def _decision_payload(gate: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "schema_version", "verdict", "reasons", "candidate_profit_usd",
        "candidate_drawdown_pct", "baseline_profit_usd", "baseline_drawdown_pct",
        "max_drawdown_pct", "robustness", "candidate_metrics_hash",
        "baseline_metrics_hash",
    )
    return {key: gate.get(key) for key in keys}


def _verify_terminal_decision(
    store: ArtifactStore,
    manifest: Mapping[str, Any],
    state: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    terminal_path = store.run_dir / "terminal-manifest.json"
    if not terminal_path.is_file():
        raise ArtifactIntegrityError("sealed terminal-manifest.json is missing")
    terminal = load_json(terminal_path)
    if terminal.get("run_id") != store.run_id:
        raise ArtifactIntegrityError("terminal manifest belongs to another run")

    def run_path(relative: Any) -> Path:
        if not isinstance(relative, str) or not relative:
            raise ArtifactIntegrityError("terminal manifest contains an invalid path")
        path = (store.run_dir / relative).resolve()
        try:
            path.relative_to(store.run_dir.resolve())
        except ValueError as exc:
            raise ArtifactIntegrityError("terminal path escapes the sealed run") from exc
        return path

    gate_path = run_path(terminal.get("risk_gate_path"))
    if not gate_path.is_file() or sha256_file(gate_path) != terminal.get("risk_gate_sha256"):
        raise ArtifactIntegrityError("canonical risk gate hash mismatch")
    root_gate = store.artifact_root / "risk-gate.json"
    if not root_gate.is_file() or sha256_file(root_gate) != terminal.get("risk_gate_sha256"):
        raise ArtifactIntegrityError("root risk gate does not match the sealed canonical gate")
    gate = load_json(gate_path)

    expected_final_hashes = dict(terminal.get("final_artifact_hashes", {}))
    if gate.get("final_artifact_hashes") != expected_final_hashes:
        raise ArtifactIntegrityError("gate and terminal manifest final hashes differ")
    actual_final_hashes = {
        path.relative_to(store.run_dir / "final").as_posix(): sha256_file(path)
        for path in (store.run_dir / "final").rglob("*") if path.is_file()
    }
    if actual_final_hashes != expected_final_hashes:
        raise ArtifactIntegrityError("sealed final evidence set does not match the terminal manifest")

    accepted_relative = terminal.get("accepted_candidate_path")
    handoff: dict[str, Any] | None = None
    root_accepted = store.artifact_root / "accepted-candidate.json"
    if accepted_relative is None:
        if terminal.get("accepted_candidate_sha256") is not None or root_accepted.exists():
            raise ArtifactIntegrityError("unexpected accepted-candidate artifact")
    else:
        accepted_path = run_path(accepted_relative)
        accepted_hash = terminal.get("accepted_candidate_sha256")
        if not accepted_path.is_file() or sha256_file(accepted_path) != accepted_hash:
            raise ArtifactIntegrityError("canonical accepted-candidate hash mismatch")
        if not root_accepted.is_file() or sha256_file(root_accepted) != accepted_hash:
            raise ArtifactIntegrityError("root accepted candidate does not match the sealed handoff")
        handoff = load_json(accepted_path)

    validation_hashes = dict(terminal.get("validation_artifact_hashes", {}))
    if manifest.get("status") == "INVALID_DATA":
        champion_id = None
        if terminal.get("validation_champion") is not None:
            raise ArtifactIntegrityError("invalid-data terminal names a champion")
        if state.get("validation_champion") is not None or validation_hashes:
            raise ArtifactIntegrityError("invalid-data run contains validation champion evidence")
    else:
        chain = _derive_review_chain(store)
        _reconcile_review_state(state, chain, require_terminal=True)
        champion_id = chain["champion_id"]
        if terminal.get("validation_champion") != champion_id:
            raise ArtifactIntegrityError(
                "terminal champion does not match ordered review decisions"
            )
        lock_path = store.run_dir / "validation-champion-lock.json"
        if not lock_path.is_file() or load_json(lock_path) != _champion_lock_payload(store, chain):
            raise ArtifactIntegrityError("derived validation champion lock mismatch")
        expected_validation = {
            "validation_champion_lock": sha256_file(lock_path),
        }
        if champion_id:
            spec = store.registered_spec(champion_id)
            if terminal.get("champion_spec_hash") != spec.spec_hash:
                raise ArtifactIntegrityError("terminal champion spec hash mismatch")
            expected_validation["validation_metrics"] = sha256_file(
                store.experiments_dir / champion_id / "result" / "metrics.json"
            )
        elif terminal.get("champion_spec_hash") is not None:
            raise ArtifactIntegrityError("terminal manifest binds a nonexistent champion")
        if validation_hashes != expected_validation:
            raise ArtifactIntegrityError("terminal validation artifact hash mismatch")

    if manifest.get("status") == "INVALID_DATA":
        expected_decision = _invalid_gate_decision(state, manifest)
    else:
        baseline_metrics = load_json(store.run_dir / "final" / "current-best" / "metrics.json")
        candidate_path = store.run_dir / "final" / "candidate" / "metrics.json"
        candidate_metrics = load_json(candidate_path) if champion_id and candidate_path.is_file() else None
        recomputed_audit = _recompute_final_audit(store, manifest, champion_id)
        expected_decision = final_gate(
            candidate_metrics,
            baseline_metrics,
            audit=recomputed_audit,
            max_drawdown_pct=manifest.get("max_drawdown_pct"),
        )
    if _decision_payload(gate) != expected_decision.to_dict():
        raise ArtifactIntegrityError("sealed risk gate does not match recomputed final_gate")
    if state.get("terminal_verdict") != expected_decision.verdict.value:
        raise ArtifactIntegrityError("research state verdict does not match the sealed gate")
    if (expected_decision.verdict is GateVerdict.APPROVED) != (handoff is not None):
        raise ArtifactIntegrityError("accepted-candidate existence does not match recomputed approval")

    if handoff is not None:
        claimed_hash = handoff.get("handoff_hash")
        unhashed = dict(handoff)
        unhashed.pop("handoff_hash", None)
        if claimed_hash != hash_payload(unhashed):
            raise ArtifactIntegrityError("accepted-candidate handoff hash mismatch")
        spec = store.registered_spec(champion_id)
        expected_spec_fields = {
            "experiment_id": spec.experiment_id,
            "strategy_id": spec.strategy_id,
            "timeframe": spec.timeframe,
            "universe": list(spec.universe),
            "parameters": dict(spec.parameters),
            "feature_sources": {key: value.value for key, value in spec.feature_sources.items()},
            "spec_hash": spec.spec_hash,
            "approved_leverage": float(spec.scenarios[0].leverage),
            "gate": expected_decision.to_dict(),
            "validation_artifact_hashes": validation_hashes,
            "final_artifact_hashes": expected_final_hashes,
            "real_mode_default": "OFF",
        }
        for key, expected in expected_spec_fields.items():
            if handoff.get(key) != expected:
                raise ArtifactIntegrityError(f"accepted-candidate binding mismatch: {key}")
    return gate, handoff


def command_verify(args: argparse.Namespace) -> int:
    store = ArtifactStore(args.artifact_root, args.run_id)
    manifest = load_json(store.run_dir / "manifest.json")
    state = store.load_state()
    if manifest.get("status") == "INVALID_DATA":
        _verify_invalid_sources(store, manifest)
        store.verify_registrations()
        if state.get("phase") != "FINALIZED" or not state.get("invalid_data"):
            raise ArtifactIntegrityError("invalid-data run is not terminal")
        store.verify_checksums()
        gate, _ = _verify_terminal_decision(store, manifest, state)
        if (store.run_dir / "final" / "final-read-receipt.json").exists():
            raise ArtifactIntegrityError("invalid-data run must not consume final-test data")
        verify_bundle(args.artifact_root, args.run_id)
        if args.assert_no_runtime_candidate:
            bot_root = Path(__file__).resolve().parents[1]
            forbidden = ("autopilot_service.py", "autopilot_execution.py", "autopilot_analytics.py")
            present = [name for name in forbidden if (bot_root / name).exists()]
            if present:
                raise ArtifactIntegrityError(f"runtime candidate files exist: {', '.join(present)}")
        print(json.dumps({"verified": True, "run_id": args.run_id, "phase": state["phase"]}))
        return 0
    _verify_cache(manifest)
    _verify_data_provenance(store, manifest)
    store.verify_registrations()
    if state.get("phase") == "FINALIZED":
        store.verify_checksums()
        gate, _ = _verify_terminal_decision(store, manifest, state)
        if not (store.run_dir / "final" / "final-read-receipt.json").is_file():
            raise ArtifactIntegrityError("one-time final read receipt is missing")
    for directory in store.run_dir.rglob("*"):
        if directory.is_dir():
            _verify_metric_directory(directory)
    verify_bundle(args.artifact_root, args.run_id)
    if args.assert_no_runtime_candidate:
        gate_path = Path(args.artifact_root) / "risk-gate.json"
        if gate_path.exists() and load_json(gate_path)["verdict"] == GateVerdict.APPROVED.value:
            raise ArtifactIntegrityError("gate is APPROVED; no-runtime assertion is invalid")
        bot_root = Path(__file__).resolve().parents[1]
        forbidden = ("autopilot_service.py", "autopilot_execution.py", "autopilot_analytics.py")
        present = [name for name in forbidden if (bot_root / name).exists()]
        if present:
            raise ArtifactIntegrityError(f"runtime candidate files exist: {', '.join(present)}")
    print(json.dumps({"verified": True, "run_id": args.run_id, "phase": state["phase"]}))
    return 0


def _assert_replayed_summary(path: Path, result: SimulationResult) -> None:
    stored = load_json(path)["summary"]
    replayed = generate_metrics(result)["summary"]
    if hash_payload(stored) != hash_payload(replayed):
        raise ArtifactIntegrityError(f"offline replay summary mismatch: {path}")


def _replay_evaluations(store: ArtifactStore, manifest: Mapping[str, Any], state: Mapping[str, Any]) -> None:
    research_loaded = _load_splits(manifest, (SplitName.TRAIN, SplitName.VALIDATION))
    for label, spec in (("current-best", current_best_spec()), ("buy-and-hold", buy_and_hold_spec())):
        for split_name in (SplitName.TRAIN, SplitName.VALIDATION):
            path = store.run_dir / "benchmark" / label / split_name.value / "metrics.json"
            if path.exists():
                result = _simulate_spec(
                    spec,
                    manifest,
                    (SplitName.TRAIN, SplitName.VALIDATION),
                    split_name,
                    loaded=research_loaded,
                )
                _assert_replayed_summary(path, result)
    # Final ledgers, summaries, report hashes, and the terminal gate are verified
    # by command_verify. Replay must never reopen the receipted final-test cache.
    if state.get("phase") == "FINALIZED":
        for directory in (store.run_dir / "final").rglob("*"):
            if directory.is_dir():
                _verify_metric_directory(directory)


def command_replay(args: argparse.Namespace) -> int:
    if not args.offline:
        raise ValueError("replay requires --offline and never contacts Binance")
    result = command_verify(args)
    store = ArtifactStore(args.artifact_root, args.run_id)
    manifest = load_json(store.run_dir / "manifest.json")
    state = store.load_state()
    if manifest.get("status") != "INVALID_DATA":
        _replay_evaluations(store, manifest, state)
    # Re-render in memory and compare every generated report to its source artifact.
    verify_bundle(args.artifact_root, args.run_id)
    print(json.dumps({"replayed": True, "offline": True, "run_id": args.run_id}))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m autoresearch.cli",
        description="Offline-safe causal research workflow; never imports bot.py or places orders.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare = subparsers.add_parser("prepare")
    prepare.add_argument("--artifact-root", required=True)
    prepare.add_argument("--run-id", required=True)
    prepare.add_argument("--data-cutoff", required=True)
    prepare.add_argument("--experiment-budget", type=int, default=5)
    prepare.add_argument("--max-drawdown-pct", default="unset")
    prepare.add_argument("--cache-dir", default=str(Path(__file__).resolve().parents[1] / "data" / "autoresearch"))
    prepare.add_argument("--start-date", default=DEFAULT_START)
    prepare.add_argument("--offline", action="store_true")
    prepare.add_argument("--include-metrics", action="store_true")
    prepare.add_argument("--hypothesis-set", choices=("round1", "round3", "round4", "round5"), default="round1")
    prepare.set_defaults(func=command_prepare)

    for name, function in (
        ("benchmark", command_benchmark),
        ("experiment", command_experiment),
        ("review", command_review),
        ("finalize", command_finalize),
        ("render", command_render),
        ("verify", command_verify),
        ("replay", command_replay),
    ):
        command = subparsers.add_parser(name)
        command.add_argument("--artifact-root", required=True)
        command.add_argument("--run-id", required=True)
        if name in {"experiment", "review"}:
            command.add_argument("--experiment-id")
        if name == "verify":
            command.add_argument("--assert-no-runtime-candidate", action="store_true")
        if name == "replay":
            command.add_argument("--offline", action="store_true")
            command.add_argument("--assert-no-runtime-candidate", action="store_true")
        command.set_defaults(func=function)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (
        ArchiveNotFound,
        ArtifactIntegrityError,
        ImmutableArtifactError,
        PermissionError,
        ValueError,
    ) as exc:
        print(f"autoresearch: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
