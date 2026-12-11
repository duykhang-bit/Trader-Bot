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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_drawdown(value: str | None) -> float | None:
    if value is None or value.strip().lower() in {"", "unset", "none", "null"}:
        return None
    return float(value)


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
    integrity = {
        "status": "INVALID_DATA",
        "recorded_at": _now(),
        "error_type": type(error).__name__,
        "reason": str(error),
        "archive_file_count": len(archive_files),
        "archive_bytes": sum(int(row["bytes"]) for row in archive_files),
        "archive_files": archive_files,
        "bar_quality": _bar_quality_rows(trades, marks, "1h"),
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
        "invalid_reason": str(error),
    }
    store = ArtifactStore(artifact_root, args.run_id)
    store.initialize_run(manifest, _default_hypotheses(), _gate_manifest(max_drawdown))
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
    try:
        for symbol in CURRENT_BEST_UNIVERSE:
            trades[symbol] = _load_months(client, symbol, "klines", "1h", months, args.offline)
            marks[symbol] = _load_months(client, symbol, "markPriceKlines", "1h", months, args.offline)
            funding[symbol] = _load_months(client, symbol, "fundingRate", None, months, args.offline)
            metrics[symbol] = _load_metrics_days(
                client, symbol, args.start_date, args.data_cutoff, args.offline
            ) if args.include_metrics else None
        trades, marks, common = lock_common_coverage(trades, marks, "1h", cutoff=cutoff)
    except (ArchiveNotFound, DataIntegrityError) as exc:
        return _record_invalid_data_run(
            args, artifact_root, cache_dir, budget, max_drawdown, exc, trades, marks
        )
    normalized_root = cache_dir / "normalized" / args.run_id
    file_manifest: dict[str, dict[str, Any]] = {}
    # Build the split before writing files so research commands never open a file
    # that contains sealed final rows.
    provisional = build_manifest(
        CURRENT_BEST_UNIVERSE, "1h", args.data_cutoff, common, {}, created_at=_now()
    )
    split = provisional.split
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
            "archive_contract": "Official Binance USD-M monthly ZIP plus .CHECKSUM SHA-256",
        }
    )
    hypotheses = _default_hypotheses()
    gate_manifest = _gate_manifest(max_drawdown)
    store = ArtifactStore(artifact_root, args.run_id)
    store.initialize_run(manifest, hypotheses, gate_manifest)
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
        frame[time_column] = pd.to_datetime(frame[time_column], utc=True)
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


def _simulate_spec(
    spec: ExperimentSpec,
    manifest: Mapping[str, Any],
    allowed_splits: tuple[SplitName, ...],
    evaluation_split: SplitName,
    scenario: ExecutionScenario | None = None,
    loaded: tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame]] | None = None,
) -> SimulationResult:
    if evaluation_split not in allowed_splits:
        raise PermissionError("evaluation split was not loaded by this command")
    trades, marks, funding = loaded or _load_splits(manifest, allowed_splits)
    resampled_trade, resampled_mark = _resample_maps(trades, marks, spec.timeframe)
    compiled = compile_strategy(spec)
    targets = compiled.targets(resampled_trade)
    # Compilers may need a benchmark context symbol (for example BTC), but the
    # simulator must allocate capital only to the preregistered universe.
    resampled_trade = {symbol: resampled_trade[symbol] for symbol in spec.universe}
    resampled_mark = {symbol: resampled_mark[symbol] for symbol in spec.universe}
    targets = {symbol: targets[symbol] for symbol in spec.universe}
    split = SplitManifest.from_dict(manifest["split"])
    lower, upper = split.interval(evaluation_split)
    eval_trade = _slice_map(resampled_trade, lower, upper)
    eval_mark = _slice_map(resampled_mark, lower, upper)
    # Signal timestamps are held in the index rather than in a data column.
    eval_targets = {
        symbol: frame.loc[(frame.index >= pd.Timestamp(lower)) & (frame.index < pd.Timestamp(upper))].copy()
        for symbol, frame in targets.items()
    }
    eval_funding = {}
    for symbol in spec.universe:
        frame = funding[symbol]
        if frame.empty:
            eval_funding[symbol] = frame
            continue
        values = pd.to_datetime(frame["funding_time"], utc=True)
        eval_funding[symbol] = frame.loc[(values >= pd.Timestamp(lower)) & (values < pd.Timestamp(upper))].copy()
    return PortfolioSimulator(scenario or spec.scenarios[0], strategy_id=spec.strategy_id).run(
        eval_trade, eval_targets, eval_mark, eval_funding
    )


def _write_evaluation(directory: Path, result: SimulationResult, baselines: Mapping[str, Any] | None = None) -> dict[str, Any]:
    metrics = generate_metrics(result, baselines=baselines)
    write_metrics_artifacts(directory, metrics, result)
    return metrics


def command_benchmark(args: argparse.Namespace) -> int:
    store = ArtifactStore(args.artifact_root, args.run_id)
    manifest = load_json(store.run_dir / "manifest.json")
    state = store.load_state()
    benchmark_root = store.run_dir / "benchmark"
    if benchmark_root.exists():
        raise ImmutableArtifactError("benchmark artifacts already exist")
    if state.get("phase") == "INVALID_DATA":
        benchmark_root.mkdir(parents=True)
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
    benchmark_root.mkdir(parents=True)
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
        {
            "validation-ledger": validation_result.ledger_records(),
            "validation-trades": validation_result.trade_records(),
            "validation-equity": validation_result.equity_records(),
        },
    )
    state["review_pending"] = experiment_id
    state["updated_at"] = _now()
    store.update_state(state)
    print(json.dumps({"experiment_id": experiment_id, "validation": validation_metrics["summary"]}))
    return 0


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
    result_path = store.experiments_dir / experiment_id / "result" / "metrics.json"
    result = load_json(result_path)
    candidate = result["validation"]
    champion_reference = state.get("validation_champion")
    if champion_reference:
        champion = load_json(store.experiments_dir / champion_reference / "result" / "metrics.json")["validation"]
    else:
        champion = load_json(store.run_dir / "benchmark" / "current-best" / "validation" / "metrics.json")
    stress_rows = result.get("validation_stress", [])
    cost_rows = [row for row in stress_rows if row.get("scenario") == "double-cost"]
    delayed_rows = [row for row in stress_rows if row.get("scenario") == "delayed-stop"]
    audit = RobustnessAudit(
        final_test_runs=0,
        cost_stress_passed=bool(cost_rows) and all(
            row["profit_usd"] > 0 and not row["ruined"] and row["liquidation_count"] == 0
            for row in cost_rows
        ),
        delayed_stop_stress_passed=bool(delayed_rows) and all(
            not row["ruined"] and row["liquidation_count"] == 0
            and row["max_drawdown_pct"] < 46.0
            for row in delayed_rows
        ),
    )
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
        "profit_usd": summary["profit_usd"],
        "max_drawdown_pct": summary["max_drawdown_pct"],
        "ruined": summary["ruined"],
        "liquidation_count": summary["liquidation_count"],
    }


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
    decision = GateDecision(
        verdict=GateVerdict.NO_CANDIDATE,
        reasons=("invalid_recorded_market_data", reason, "final_test_not_accessed"),
        candidate_profit_usd=None,
        candidate_drawdown_pct=None,
        baseline_profit_usd=None,
        baseline_drawdown_pct=None,
        max_drawdown_pct=manifest.get("max_drawdown_pct"),
        robustness=audit,
    )
    final_evidence_hashes = {
        path.relative_to(final_dir).as_posix(): sha256_file(path)
        for path in final_dir.rglob("*") if path.is_file()
    }
    write_json_create_once(
        store.artifact_root / "risk-gate.json",
        {
            **decision.to_dict(),
            "final_artifact_hashes": final_evidence_hashes,
            "reviewed_at": _now(),
            "reviewer_role": "independent_final_reviewer",
        },
    )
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
    final_dir = store.run_dir / "final"
    if final_dir.exists():
        raise ImmutableArtifactError("final test artifacts already exist")
    final_dir.mkdir(parents=True)
    receipt = final_dir / "final-read-receipt.json"
    # Write the immutable receipt before the only cache load that contains final rows.
    loaded_all = _load_final_evaluation_splits(manifest, receipt)
    split = SplitManifest.from_dict(manifest["split"])

    baseline_spec = current_best_spec()
    buy_hold = buy_and_hold_spec()
    baseline_result = _simulate_spec(
        baseline_spec, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=loaded_all
    )
    buy_hold_result = _simulate_spec(
        buy_hold, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=loaded_all
    )
    baseline_metrics = _write_evaluation(final_dir / "current-best", baseline_result)
    buy_hold_metrics = _write_evaluation(final_dir / "buy-and-hold", buy_hold_result)

    champion_id = state.get("validation_champion")
    candidate_metrics = None
    candidate_spec = None
    sensitivity_rows: list[dict[str, Any]] = []
    stress_passed = delayed_passed = True
    outage_passed = neighborhood_passed = starts_passed = loso_passed = statistical_passed = True
    robustness_notes: list[str] = []
    if champion_id:
        candidate_spec = store.registered_spec(champion_id)
        candidate_result = _simulate_spec(
            candidate_spec, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=loaded_all
        )
        candidate_metrics = _write_evaluation(
            final_dir / "candidate", candidate_result,
            baselines={"current_best": baseline_metrics["summary"], "buy_and_hold": buy_hold_metrics["summary"]},
        )
        statistical = _paired_block_bootstrap(candidate_result, baseline_result)
        write_json_create_once(final_dir / "paired-bootstrap.json", statistical)
        statistical_passed = bool(statistical["passed"])
        # Same frozen signals, all 1x-10x leverage and preregistered adverse settings.
        trades, marks, funding = loaded_all
        trade_context, mark_context = _resample_maps(trades, marks, candidate_spec.timeframe)
        targets = compile_strategy(candidate_spec).targets(trade_context)
        lower, upper = split.interval(SplitName.FINAL_TEST)
        eval_trade = {
            symbol: _slice_map({symbol: trade_context[symbol]}, lower, upper)[symbol]
            for symbol in candidate_spec.universe
        }
        eval_mark = {
            symbol: _slice_map({symbol: mark_context[symbol]}, lower, upper)[symbol]
            for symbol in candidate_spec.universe
        }
        eval_targets = {
            symbol: targets[symbol].loc[
                (targets[symbol].index >= pd.Timestamp(lower))
                & (targets[symbol].index < pd.Timestamp(upper))
            ].copy()
            for symbol in candidate_spec.universe
        }
        eval_funding = {
            symbol: funding[symbol].loc[
                (pd.to_datetime(funding[symbol]["funding_time"], utc=True) >= pd.Timestamp(lower))
                & (pd.to_datetime(funding[symbol]["funding_time"], utc=True) < pd.Timestamp(upper))
            ].copy() if len(funding[symbol]) else funding[symbol].copy()
            for symbol in candidate_spec.universe
        }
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
        stress_passed = all(
            not row["ruined"] and row["liquidation_count"] == 0 and row["profit_usd"] > 0
            for row in stress_results if row["scenario"] == "double-cost"
        )
        delayed_passed = all(
            not row["ruined"] and row["liquidation_count"] == 0
            and row["max_drawdown_pct"] < 46.0
            for row in stress_results if row["scenario"] == "delayed-stop"
        )

        # Deterministic synchronized outage: no forward fill, forced adverse flatten.
        outage_trade = {symbol: frame.copy() for symbol, frame in eval_trade.items()}
        outage_mark = {symbol: frame.copy() for symbol, frame in eval_mark.items()}
        outage_index = len(next(iter(outage_trade.values()))) // 2
        for symbol in candidate_spec.universe:
            outage_trade[symbol].iloc[
                outage_index,
                [outage_trade[symbol].columns.get_loc(column) for column in ("open", "high", "low", "close")],
            ] = float("nan")
            outage_mark[symbol].iloc[
                outage_index,
                [outage_mark[symbol].columns.get_loc(column) for column in ("open", "high", "low", "close")],
            ] = float("nan")
        outage_scenario = replace(
            candidate_spec.scenarios[0], name="synchronized-outage", stop_delay_bps=50.0
        )
        outage_result = PortfolioSimulator(outage_scenario, candidate_spec.strategy_id).run(
            outage_trade, eval_targets, outage_mark, eval_funding
        )
        outage_row = _summary_for_sensitivity(outage_result)
        write_json_create_once(final_dir / "outage-stress.json", outage_row)
        outage_passed = (
            not outage_row["ruined"]
            and outage_row["liquidation_count"] == 0
            and outage_row["max_drawdown_pct"] < 46.0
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
            and all(
                not row["ruined"] and row["liquidation_count"] == 0
                and row["max_drawdown_pct"] < 46.0
                for row in neighborhood_rows
            )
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
            and all(
                not row["ruined"] and row["liquidation_count"] == 0
                and row["max_drawdown_pct"] < 46.0
                for row in loso_rows
            )
        )
        cohorts = candidate_metrics.get("start_date_cohorts", [])
        starts_passed = len(cohorts) >= 3 and sum(row["profit_usd"] > 0 for row in cohorts) >= 2
        robustness_notes.append(
            "Final robustness artifacts were generated from the single sealed in-memory final read; none selected new parameters."
        )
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
    gate_path = Path(args.artifact_root) / "risk-gate.json"
    write_json_create_once(
        gate_path,
        {
            **decision.to_dict(),
            "final_artifact_hashes": final_evidence_hashes,
            "reviewed_at": _now(),
            "reviewer_role": "independent_final_reviewer",
        },
    )
    if decision.approved and candidate_spec is not None:
        candidate_hashes = {
            path.relative_to(final_dir).as_posix(): sha256_file(path)
            for path in final_dir.rglob("*") if path.is_file()
        }
        handoff = build_accepted_handoff(
            candidate_spec,
            decision,
            {"validation_metrics": sha256_file(store.experiments_dir / champion_id / "result" / "metrics.json")},
            candidate_hashes,
            approved_leverage=float(candidate_spec.scenarios[0].leverage),
        )
        write_json_create_once(Path(args.artifact_root) / "accepted-candidate.json", handoff)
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
        gate = load_json(Path(args.artifact_root) / "risk-gate.json")
        if gate.get("verdict") != GateVerdict.NO_CANDIDATE.value:
            raise ArtifactIntegrityError("invalid-data run must end with NO_CANDIDATE")
        if (Path(args.artifact_root) / "accepted-candidate.json").exists():
            raise ArtifactIntegrityError("invalid-data run cannot have an accepted candidate")
        if (store.run_dir / "final" / "final-read-receipt.json").exists():
            raise ArtifactIntegrityError("invalid-data run must not consume final-test data")
        for relative, expected_hash in gate.get("final_artifact_hashes", {}).items():
            path = store.run_dir / "final" / relative
            if not path.is_file() or sha256_file(path) != expected_hash:
                raise ArtifactIntegrityError(f"terminal invalid-data evidence hash mismatch: {relative}")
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
    store.verify_registrations()
    if state.get("phase") == "FINALIZED":
        store.verify_checksums()
        gate = load_json(Path(args.artifact_root) / "risk-gate.json")
        for relative, expected_hash in gate.get("final_artifact_hashes", {}).items():
            path = store.run_dir / "final" / relative
            if not path.is_file() or sha256_file(path) != expected_hash:
                raise ArtifactIntegrityError(f"terminal gate evidence hash mismatch: {relative}")
        accepted = Path(args.artifact_root) / "accepted-candidate.json"
        if (gate["verdict"] == GateVerdict.APPROVED.value) != accepted.exists():
            raise ArtifactIntegrityError("accepted-candidate existence does not match the terminal gate")
        if accepted.exists():
            handoff = load_json(accepted)
            handoff_hash = handoff.pop("handoff_hash", None)
            if handoff_hash != hash_payload(handoff):
                raise ArtifactIntegrityError("accepted-candidate handoff hash mismatch")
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
    if state.get("phase") != "FINALIZED":
        return
    all_loaded = _load_splits(
        manifest, (SplitName.TRAIN, SplitName.VALIDATION, SplitName.FINAL_TEST)
    )
    for label, spec in (("current-best", current_best_spec()), ("buy-and-hold", buy_and_hold_spec())):
        path = store.run_dir / "final" / label / "metrics.json"
        result = _simulate_spec(
            spec, manifest, tuple(SplitName), SplitName.FINAL_TEST, loaded=all_loaded
        )
        _assert_replayed_summary(path, result)
    champion_id = state.get("validation_champion")
    candidate_path = store.run_dir / "final" / "candidate" / "metrics.json"
    if champion_id and candidate_path.exists():
        result = _simulate_spec(
            store.registered_spec(champion_id),
            manifest,
            tuple(SplitName),
            SplitName.FINAL_TEST,
            loaded=all_loaded,
        )
        _assert_replayed_summary(candidate_path, result)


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
