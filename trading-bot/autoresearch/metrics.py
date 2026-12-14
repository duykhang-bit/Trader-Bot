"""Machine-generated performance, attribution, risk, and period analytics."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .artifacts import write_csv_create_once, write_json_create_once
from .engine import SimulationResult
from .model import ensure_finite


_COMPONENTS = ("gross_pnl", "fees", "slippage", "funding_pnl", "liquidation_pnl", "net_pnl")


def _safe_float(value: Any) -> float:
    result = float(value)
    if not math.isfinite(result):
        return 0.0
    return result


def _drawdown(equity: pd.Series, timestamps: pd.Series) -> dict[str, Any]:
    values = np.asarray(equity, dtype=float)
    if len(values) == 0:
        return {
            "max_drawdown_pct": 0.0,
            "max_drawdown_usd": 0.0,
            "max_drawdown_duration_bars": 0,
            "max_drawdown_duration_days": 0.0,
            "drawdown_start": None,
            "drawdown_end": None,
            "recovery_time": None,
        }
    peak = np.maximum.accumulate(values)
    amount = peak - values
    percentage = np.divide(amount, peak, out=np.zeros_like(amount), where=peak > 0)
    trough = int(np.argmax(percentage))
    start = int(np.argmax(values[: trough + 1]))
    recovery_candidates = np.flatnonzero(values[trough + 1:] >= peak[start])
    recovery = trough + 1 + int(recovery_candidates[0]) if len(recovery_candidates) else None

    longest = 0
    current_start: int | None = None
    duration_start = duration_end = 0
    for index, below in enumerate(values < peak - 1e-12):
        if below and current_start is None:
            current_start = index
        if current_start is not None and (not below or index == len(values) - 1):
            end = index if below and index == len(values) - 1 else index - 1
            duration = end - current_start + 1
            if duration > longest:
                longest = duration
                duration_start, duration_end = current_start, end
            current_start = None
    ts = pd.to_datetime(timestamps, utc=True)
    duration_days = 0.0
    if longest and len(ts):
        duration_days = (ts.iloc[duration_end] - ts.iloc[duration_start]).total_seconds() / 86_400
    return {
        "max_drawdown_pct": _safe_float(percentage[trough] * 100),
        "max_drawdown_usd": _safe_float(amount[trough]),
        "max_drawdown_duration_bars": int(longest),
        "max_drawdown_duration_days": _safe_float(duration_days),
        "drawdown_start": ts.iloc[start].isoformat() if len(ts) else None,
        "drawdown_end": ts.iloc[trough].isoformat() if len(ts) else None,
        "recovery_time": ts.iloc[recovery].isoformat() if recovery is not None else None,
    }


def _annualized_return(starting: float, ending: float, timestamps: pd.Series) -> float:
    if starting <= 0 or ending <= 0 or len(timestamps) < 2:
        return -100.0 if ending <= 0 else 0.0
    values = pd.to_datetime(timestamps, utc=True)
    years = (values.iloc[-1] - values.iloc[0]).total_seconds() / (365.25 * 86_400)
    if years <= 0:
        return 0.0
    return _safe_float(((ending / starting) ** (1 / years) - 1) * 100)


def _trade_distribution(trades: pd.DataFrame) -> dict[str, Any]:
    pnl = trades["net_pnl"].astype(float) if len(trades) else pd.Series(dtype=float)
    wins = pnl[pnl > 0]
    losses = pnl[pnl < 0]
    gross_wins = float(wins.sum())
    gross_losses = float(-losses.sum())
    profit_factor = gross_wins / gross_losses if gross_losses > 0 else None
    consecutive_wins = consecutive_losses = run_wins = run_losses = 0
    for value in pnl:
        if value > 0:
            run_wins += 1
            run_losses = 0
        elif value < 0:
            run_losses += 1
            run_wins = 0
        else:
            run_wins = run_losses = 0
        consecutive_wins = max(consecutive_wins, run_wins)
        consecutive_losses = max(consecutive_losses, run_losses)
    quantiles = pnl.quantile([0, 0.1, 0.25, 0.5, 0.75, 0.9, 1]).to_dict() if len(pnl) else {}
    return {
        "trade_count": int(len(pnl)),
        "wins": int((pnl > 0).sum()),
        "losses": int((pnl < 0).sum()),
        "breakeven": int((pnl == 0).sum()),
        "win_rate_pct": _safe_float((pnl > 0).mean() * 100) if len(pnl) else 0.0,
        "profit_factor": _safe_float(profit_factor) if profit_factor is not None else None,
        "gross_wins_usd": _safe_float(gross_wins),
        "gross_losses_usd": _safe_float(gross_losses),
        "average_trade_usd": _safe_float(pnl.mean()) if len(pnl) else 0.0,
        "average_win_usd": _safe_float(wins.mean()) if len(wins) else 0.0,
        "average_loss_usd": _safe_float(losses.mean()) if len(losses) else 0.0,
        "best_trade_usd": _safe_float(pnl.max()) if len(pnl) else 0.0,
        "worst_trade_usd": _safe_float(pnl.min()) if len(pnl) else 0.0,
        "max_consecutive_wins": int(consecutive_wins),
        "max_consecutive_losses": int(consecutive_losses),
        "net_pnl_quantiles_usd": {str(key): _safe_float(value) for key, value in quantiles.items()},
    }


def _daily_curve(result: SimulationResult) -> pd.DataFrame:
    curve = result.equity_curve.copy()
    if curve.empty:
        return pd.DataFrame(columns=("timestamp", "equity", "exposure"))
    curve["timestamp"] = pd.to_datetime(curve["timestamp"], utc=True)
    return curve.sort_values("timestamp")


def _period_rows(result: SimulationResult, frequency: str, label_format: str) -> list[dict[str, Any]]:
    curve = _daily_curve(result)
    if curve.empty:
        return []
    indexed = curve.set_index("timestamp")
    endpoints = indexed["equity"].resample(frequency).last().dropna()
    exposure = indexed["exposure"].resample(frequency).mean().reindex(endpoints.index).fillna(0)
    starts = endpoints.shift(1)
    starts.iloc[0] = result.scenario.initial_equity
    net = endpoints - starts

    ledger = result.ledger.copy()
    if len(ledger):
        ledger["timestamp"] = pd.to_datetime(ledger["timestamp"], utc=True)
        ledger = ledger.set_index("timestamp")
        components = ledger[list(_COMPONENTS)].resample(frequency).sum()
    else:
        components = pd.DataFrame(index=endpoints.index, columns=_COMPONENTS).fillna(0.0)
    components = components.reindex(endpoints.index).fillna(0.0)

    trades = result.trades.copy()
    if len(trades):
        trades["exit_time"] = pd.to_datetime(trades["exit_time"], utc=True)
        trades = trades.set_index("exit_time")
        trade_count = trades["net_pnl"].resample(frequency).count().reindex(endpoints.index).fillna(0)
        wins = (trades["net_pnl"] > 0).astype(int).resample(frequency).sum().reindex(endpoints.index).fillna(0)
        losses = (trades["net_pnl"] < 0).astype(int).resample(frequency).sum().reindex(endpoints.index).fillna(0)
    else:
        trade_count = wins = losses = pd.Series(0, index=endpoints.index)

    rows: list[dict[str, Any]] = []
    for timestamp in endpoints.index:
        fees = -float(components.loc[timestamp, "fees"])
        slippage = -float(components.loc[timestamp, "slippage"])
        funding_pnl = float(components.loc[timestamp, "funding_pnl"])
        liquidation_pnl = float(components.loc[timestamp, "liquidation_pnl"])
        marked_net = float(net.loc[timestamp])
        marked_gross = marked_net + fees + slippage - funding_pnl - liquidation_pnl
        start_equity = float(starts.loc[timestamp])
        rows.append(
            {
                "period": timestamp.strftime(label_format),
                "gross_pnl_usd": _safe_float(marked_gross),
                "fees_usd": _safe_float(fees),
                "slippage_usd": _safe_float(slippage),
                "funding_pnl_usd": _safe_float(funding_pnl),
                "liquidation_pnl_usd": _safe_float(liquidation_pnl),
                "net_pnl_usd": _safe_float(marked_net),
                "return_pct": _safe_float(marked_net / start_equity * 100) if start_equity else 0.0,
                "ending_equity_usd": _safe_float(endpoints.loc[timestamp]),
                "average_exposure_pct": _safe_float(exposure.loc[timestamp] * 100),
                "trade_count": int(trade_count.loc[timestamp]),
                "wins": int(wins.loc[timestamp]),
                "losses": int(losses.loc[timestamp]),
            }
        )
    return rows


def _group_attribution(result: SimulationResult, column: str) -> list[dict[str, Any]]:
    ledger = result.ledger
    trades = result.trades
    names = sorted(set(ledger[column]) | set(trades[column])) if len(ledger) or len(trades) else []
    rows: list[dict[str, Any]] = []
    for name in names:
        events = ledger[ledger[column] == name] if len(ledger) else ledger
        closed = trades[trades[column] == name] if len(trades) else trades
        values = closed["net_pnl"].astype(float) if len(closed) else pd.Series(dtype=float)
        losses = -values[values < 0].sum()
        gains = values[values > 0].sum()
        rows.append(
            {
                column: name,
                "gross_pnl_usd": _safe_float(events["gross_pnl"].sum()) if len(events) else 0.0,
                "fees_usd": _safe_float(-events["fees"].sum()) if len(events) else 0.0,
                "slippage_usd": _safe_float(-events["slippage"].sum()) if len(events) else 0.0,
                "funding_pnl_usd": _safe_float(events["funding_pnl"].sum()) if len(events) else 0.0,
                "liquidation_pnl_usd": _safe_float(events["liquidation_pnl"].sum()) if len(events) else 0.0,
                "net_pnl_usd": _safe_float(events["net_pnl"].sum()) if len(events) else 0.0,
                "trade_count": int(len(closed)),
                "wins": int((values > 0).sum()),
                "losses": int((values < 0).sum()),
                "win_rate_pct": _safe_float((values > 0).mean() * 100) if len(values) else 0.0,
                "profit_factor": _safe_float(gains / losses) if losses > 0 else None,
                "average_win_usd": _safe_float(values[values > 0].mean()) if (values > 0).any() else 0.0,
                "average_loss_usd": _safe_float(values[values < 0].mean()) if (values < 0).any() else 0.0,
            }
        )
    return rows


def build_start_date_cohorts(
    cohort_results: Mapping[str | pd.Timestamp, SimulationResult] | None,
) -> list[dict[str, Any]]:
    """Summarize independently simulated flat-account start-date cohorts."""

    rows: list[dict[str, Any]] = []
    for raw_start, result in (cohort_results or {}).items():
        result.reconcile(tolerance=1e-7)
        curve = _daily_curve(result)
        if curve.empty:
            continue
        requested_start = pd.Timestamp(raw_start)
        requested_start = (
            requested_start.tz_localize("UTC")
            if requested_start.tzinfo is None
            else requested_start.tz_convert("UTC")
        )
        starting = float(result.scenario.initial_equity)
        ending = float(result.ending_equity)
        minimum = float(curve["equity"].min())
        drawdown = _drawdown(curve["equity"], curve["timestamp"])
        rows.append(
            {
                "requested_start_date": requested_start.isoformat(),
                "start_date": curve.iloc[0]["timestamp"].isoformat(),
                "end_date": curve.iloc[-1]["timestamp"].isoformat(),
                "starting_equity_usd": _safe_float(starting),
                "ending_equity_usd": _safe_float(ending),
                "minimum_equity_usd": _safe_float(minimum),
                "profit_usd": _safe_float(ending - starting),
                "return_pct": _safe_float((ending / starting - 1) * 100),
                "max_drawdown_pct": drawdown["max_drawdown_pct"],
                "ruined": bool(result.ruined),
                "near_ruin": bool(minimum <= starting * 0.2),
                "liquidation_count": int(result.liquidation_count),
                "trade_count": int(len(result.trades)),
                "fresh_flat_account": True,
            }
        )
    return rows


def _losing_months(monthly: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for month in monthly:
        if month["net_pnl_usd"] >= 0:
            continue
        negative = {
            "adverse_price_move": min(month["gross_pnl_usd"], 0.0),
            "fees": -month["fees_usd"],
            "slippage": -month["slippage_usd"],
            "funding": min(month["funding_pnl_usd"], 0.0),
            "liquidation": min(month["liquidation_pnl_usd"], 0.0),
        }
        primary = min(negative, key=negative.get)
        rows.append(
            {
                "month": month["period"],
                "net_pnl_usd": month["net_pnl_usd"],
                "gross_pnl_usd": month["gross_pnl_usd"],
                "fees_usd": month["fees_usd"],
                "slippage_usd": month["slippage_usd"],
                "funding_pnl_usd": month["funding_pnl_usd"],
                "liquidation_pnl_usd": month["liquidation_pnl_usd"],
                "primary_cause": primary,
                "cause_note": {
                    "adverse_price_move": "Marked strategy exposure lost money before costs.",
                    "fees": "Trading commissions were the largest negative component.",
                    "slippage": "Modeled execution slippage was the largest negative component.",
                    "funding": "Archived funding settlements were the largest negative component.",
                    "liquidation": "Liquidation loss was the largest negative component.",
                }[primary],
            }
        )
    return rows


def generate_metrics(
    result: SimulationResult,
    baselines: Mapping[str, Mapping[str, Any]] | None = None,
    start_date_results: Mapping[str | pd.Timestamp, SimulationResult] | None = None,
) -> dict[str, Any]:
    """Generate every reported number from simulator ledgers and marked equity."""

    result.reconcile(tolerance=1e-7)
    ledger = result.ledger
    trades = result.trades
    curve = _daily_curve(result)
    starting = result.scenario.initial_equity
    ending = result.ending_equity
    gross = float(ledger["gross_pnl"].sum()) if len(ledger) else 0.0
    fees = -float(ledger["fees"].sum()) if len(ledger) else 0.0
    slippage = -float(ledger["slippage"].sum()) if len(ledger) else 0.0
    funding = float(ledger["funding_pnl"].sum()) if len(ledger) else 0.0
    liquidation = float(ledger["liquidation_pnl"].sum()) if len(ledger) else 0.0
    drawdown = _drawdown(curve["equity"], curve["timestamp"])
    daily = _period_rows(result, "1D", "%Y-%m-%d")
    monthly = _period_rows(result, "ME", "%Y-%m")
    yearly = _period_rows(result, "YE", "%Y")
    daily_returns = np.asarray([row["return_pct"] / 100 for row in daily], dtype=float)
    standard_deviation = float(daily_returns.std(ddof=0)) if len(daily_returns) else 0.0
    sharpe = float(daily_returns.mean() / standard_deviation * np.sqrt(365)) if standard_deviation else 0.0
    cagr = _annualized_return(starting, ending, curve["timestamp"])
    calmar = cagr / drawdown["max_drawdown_pct"] if drawdown["max_drawdown_pct"] > 0 else 0.0
    distribution = _trade_distribution(trades)
    summary = {
        "starting_equity_usd": _safe_float(starting),
        "ending_equity_usd": _safe_float(ending),
        "minimum_equity_usd": _safe_float(curve["equity"].min()) if len(curve) else _safe_float(ending),
        "profit_usd": _safe_float(ending - starting),
        "return_pct": _safe_float((ending / starting - 1) * 100),
        "gross_pnl_usd": _safe_float(gross),
        "fees_usd": _safe_float(fees),
        "slippage_usd": _safe_float(slippage),
        "funding_pnl_usd": _safe_float(funding),
        "liquidation_pnl_usd": _safe_float(liquidation),
        "net_pnl_usd": _safe_float(gross - fees - slippage + funding + liquidation),
        **drawdown,
        "average_exposure_pct": _safe_float(curve["exposure"].mean() * 100) if len(curve) else 0.0,
        "maximum_exposure_pct": _safe_float(curve["exposure"].max() * 100) if len(curve) else 0.0,
        "bars": int(len(curve)),
        "cagr_pct": _safe_float(cagr),
        "sharpe": _safe_float(sharpe),
        "calmar": _safe_float(calmar),
        "ruined": bool(result.ruined),
        "near_ruin": bool(len(curve) and curve["equity"].min() <= starting * 0.2),
        "liquidation_count": int(result.liquidation_count),
        **distribution,
    }
    summary["reconciliation_error_usd"] = _safe_float(
        ending - (starting + gross - fees - slippage + funding + liquidation)
    )
    metrics = {
        "schema_version": 1,
        "strategy_id": result.strategy_id,
        "scenario": result.scenario.to_dict(),
        "summary": summary,
        "daily": daily,
        "monthly": monthly,
        "yearly": yearly,
        "per_symbol": _group_attribution(result, "symbol"),
        "per_strategy": _group_attribution(result, "strategy"),
        "trade_distribution": distribution,
        "start_date_cohorts": build_start_date_cohorts(start_date_results),
        "losing_months": _losing_months(monthly),
        "baselines": dict(baselines or {}),
        "model_limitations": [
            "Historical order-book and force-liquidation events are unavailable unless separately recorded.",
            "OHLCV liquidity, MSS, and volume-profile fields are proxies, not recorded depth.",
            "Intrabar paths are unknown; stop/target collisions use the adverse stop-first rule.",
            "Funding uses the causal mark-bar open for settlement notional when only aggregated mark bars are available.",
            "Outages and failed stops are deterministic stress scenarios, not predictions.",
        ],
    }
    ensure_finite(metrics)
    return metrics


def write_metrics_artifacts(
    directory: str | Path,
    metrics: Mapping[str, Any],
    result: SimulationResult,
) -> dict[str, Path]:
    """Write create-once machine artifacts used by renderers and reviewers."""

    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    period_fields = (
        "period", "gross_pnl_usd", "fees_usd", "slippage_usd", "funding_pnl_usd",
        "liquidation_pnl_usd", "net_pnl_usd", "return_pct", "ending_equity_usd",
        "average_exposure_pct", "trade_count", "wins", "losses",
    )
    attribution_fields = (
        "symbol", "gross_pnl_usd", "fees_usd", "slippage_usd", "funding_pnl_usd",
        "liquidation_pnl_usd", "net_pnl_usd", "trade_count", "wins", "losses",
        "win_rate_pct", "profit_factor", "average_win_usd", "average_loss_usd",
    )
    strategy_fields = ("strategy",) + attribution_fields[1:]
    paths = {
        "metrics": write_json_create_once(root / "metrics.json", metrics),
        "daily": write_csv_create_once(root / "daily.csv", metrics["daily"], period_fields),
        "monthly": write_csv_create_once(root / "monthly.csv", metrics["monthly"], period_fields),
        "yearly": write_csv_create_once(root / "yearly.csv", metrics["yearly"], period_fields),
        "per_symbol": write_csv_create_once(root / "per-symbol.csv", metrics["per_symbol"], attribution_fields),
        "per_strategy": write_csv_create_once(root / "per-strategy.csv", metrics["per_strategy"], strategy_fields),
        "trades": write_csv_create_once(root / "trades.csv", result.trade_records(), tuple(result.trades.columns)),
        "ledger": write_csv_create_once(root / "ledger.csv", result.ledger_records(), tuple(result.ledger.columns)),
        "equity": write_csv_create_once(root / "equity.csv", result.equity_records(), tuple(result.equity_curve.columns)),
    }
    return paths
