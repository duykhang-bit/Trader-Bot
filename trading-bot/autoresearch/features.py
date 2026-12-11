"""Causal feature builders with explicit historical-source labels."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

import numpy as np
import pandas as pd

from .model import SourceKind


class FeatureUnavailableError(ValueError):
    pass


@dataclass(frozen=True)
class FeatureDefinition:
    name: str
    kind: SourceKind
    required_columns: tuple[str, ...]
    description: str


FEATURE_CATALOG: dict[str, FeatureDefinition] = {
    "ohlcv": FeatureDefinition(
        "ohlcv", SourceKind.RECORDED, ("open", "high", "low", "close", "volume"),
        "Recorded aggregate trade candle fields.",
    ),
    "recorded_taker_flow": FeatureDefinition(
        "recorded_taker_flow", SourceKind.RECORDED, ("volume", "taker_buy_base"),
        "Recorded taker-buy volume from the Binance kline archive.",
    ),
    "funding": FeatureDefinition(
        "funding", SourceKind.RECORDED, ("funding_rate",),
        "Archived funding settlements.",
    ),
    "mark_price": FeatureDefinition(
        "mark_price", SourceKind.RECORDED, ("open", "high", "low", "close"),
        "Archived mark-price candles.",
    ),
    "volume_profile": FeatureDefinition(
        "volume_profile", SourceKind.PROXY, ("high", "low", "close", "volume"),
        "OHLCV allocation proxy; it is not price-level trade or order-book data.",
    ),
    "liquidity_sweep": FeatureDefinition(
        "liquidity_sweep", SourceKind.PROXY, ("high", "low", "close"),
        "Candle sweep proxy against prior closed-bar extrema.",
    ),
    "market_structure_shift": FeatureDefinition(
        "market_structure_shift", SourceKind.PROXY, ("high", "low", "close"),
        "Closed-candle break of prior swing ranges.",
    ),
    "archived_open_interest": FeatureDefinition(
        "archived_open_interest", SourceKind.RECORDED, ("open_interest",),
        "Recorded archived open-interest metric when coverage exists.",
    ),
    "liquidation_zone_estimate": FeatureDefinition(
        "liquidation_zone_estimate", SourceKind.ESTIMATED,
        ("open_interest", "long_short_ratio", "close"),
        "Scenario estimate derived from archived OI and ratios, not liquidation events.",
    ),
    "historical_orderbook": FeatureDefinition(
        "historical_orderbook", SourceKind.UNAVAILABLE, (),
        "No historical depth snapshots exist in the selected archive.",
    ),
    "force_liquidation_events": FeatureDefinition(
        "force_liquidation_events", SourceKind.UNAVAILABLE, (),
        "Live force-order events were not recorded and cannot be backfilled.",
    ),
}


def classify_feature(name: str) -> SourceKind:
    try:
        return FEATURE_CATALOG[name].kind
    except KeyError as exc:
        raise KeyError(f"unknown feature: {name}") from exc


def feature_provenance(names: Iterable[str]) -> dict[str, str]:
    return {name: classify_feature(name).value for name in names}


def require_columns(frame: pd.DataFrame, columns: Iterable[str], feature: str) -> None:
    missing = sorted(set(columns).difference(frame.columns))
    if missing:
        raise FeatureUnavailableError(f"{feature} requires recorded columns: {', '.join(missing)}")


def validate_feature_request(names: Iterable[str], frames: Mapping[str, pd.DataFrame]) -> None:
    for name in names:
        definition = FEATURE_CATALOG.get(name)
        if definition is None:
            raise FeatureUnavailableError(f"feature is not registered: {name}")
        if definition.kind is SourceKind.UNAVAILABLE:
            raise FeatureUnavailableError(f"{name} is unavailable historically and cannot be invented")
        for symbol, frame in frames.items():
            try:
                require_columns(frame, definition.required_columns, name)
            except FeatureUnavailableError as exc:
                raise FeatureUnavailableError(f"{symbol}: {exc}") from exc


def recorded_taker_flow(frame: pd.DataFrame, window: int = 20) -> pd.DataFrame:
    """Build delta/CVD only from the recorded taker-buy field, never a fallback."""

    require_columns(frame, ("volume", "taker_buy_base"), "recorded_taker_flow")
    if window < 2:
        raise ValueError("window must be at least two")
    volume = pd.to_numeric(frame["volume"], errors="raise").astype(float)
    taker_buy = pd.to_numeric(frame["taker_buy_base"], errors="raise").astype(float)
    if ((taker_buy < 0) | (taker_buy > volume + 1e-9)).any():
        raise ValueError("recorded taker-buy volume is outside [0, total volume]")
    delta = taker_buy - (volume - taker_buy)
    total = volume.rolling(window, min_periods=window).sum().replace(0, np.nan)
    result = pd.DataFrame(index=frame.index)
    result["taker_delta"] = delta
    result["taker_cvd"] = delta.rolling(window, min_periods=window).sum()
    result["taker_buy_ratio"] = taker_buy.rolling(window, min_periods=window).sum() / total
    result.attrs["source_kind"] = SourceKind.RECORDED.value
    return result


def volume_profile_proxy(frame: pd.DataFrame, window: int = 50) -> pd.DataFrame:
    """OHLCV-only rolling value proxy, clearly distinct from recorded depth."""

    require_columns(frame, ("high", "low", "close", "volume"), "volume_profile")
    if window < 2:
        raise ValueError("window must be at least two")
    typical = (frame["high"].astype(float) + frame["low"].astype(float) + frame["close"].astype(float)) / 3
    volume = frame["volume"].astype(float)
    denominator = volume.rolling(window, min_periods=window).sum().replace(0, np.nan)
    center = (typical * volume).rolling(window, min_periods=window).sum() / denominator
    deviation = typical.rolling(window, min_periods=window).std(ddof=0)
    result = pd.DataFrame(index=frame.index)
    result["vp_proxy_center"] = center
    result["vp_proxy_value_high"] = center + deviation
    result["vp_proxy_value_low"] = center - deviation
    result["vp_proxy_position"] = (frame["close"].astype(float) - center) / deviation.replace(0, np.nan)
    result.attrs["source_kind"] = SourceKind.PROXY.value
    result.attrs["warning"] = "OHLCV proxy; no historical order-book levels are implied"
    return result


def liquidity_mss_proxy(frame: pd.DataFrame, lookback: int = 20) -> pd.DataFrame:
    """Use only prior closed extrema for sweep and structure-shift labels."""

    require_columns(frame, ("high", "low", "close"), "liquidity_sweep")
    if lookback < 2:
        raise ValueError("lookback must be at least two")
    high = frame["high"].astype(float)
    low = frame["low"].astype(float)
    close = frame["close"].astype(float)
    prior_high = high.shift(1).rolling(lookback, min_periods=lookback).max()
    prior_low = low.shift(1).rolling(lookback, min_periods=lookback).min()
    result = pd.DataFrame(index=frame.index)
    result["sweep_low_proxy"] = (low < prior_low) & (close > prior_low)
    result["sweep_high_proxy"] = (high > prior_high) & (close < prior_high)
    result["bullish_mss_proxy"] = close > prior_high
    result["bearish_mss_proxy"] = close < prior_low
    result["prior_liquidity_high_proxy"] = prior_high
    result["prior_liquidity_low_proxy"] = prior_low
    result.attrs["source_kind"] = SourceKind.PROXY.value
    result.attrs["warning"] = "Candle extrema proxy; no historical resting liquidity is claimed"
    return result


def liquidation_zone_estimate(metrics: pd.DataFrame, leverage_assumption: float = 10.0) -> pd.DataFrame:
    """Estimate scenario zones from recorded OI/ratios, never label them as events."""

    require_columns(metrics, ("open_interest", "long_short_ratio", "close"), "liquidation_zone_estimate")
    if not 1 <= leverage_assumption <= 100:
        raise ValueError("leverage_assumption is outside the supported scenario range")
    price = metrics["close"].astype(float)
    ratio = metrics["long_short_ratio"].astype(float).clip(lower=0)
    distance = 1 / leverage_assumption
    result = pd.DataFrame(index=metrics.index)
    result["estimated_long_liquidation_zone"] = price * (1 - distance)
    result["estimated_short_liquidation_zone"] = price * (1 + distance)
    result["estimated_long_weight"] = ratio / (1 + ratio)
    result["estimated_short_weight"] = 1 / (1 + ratio)
    result.attrs["source_kind"] = SourceKind.ESTIMATED.value
    result.attrs["warning"] = "Scenario estimate, not recorded liquidation or order-book data"
    return result


_BUILDERS: dict[str, Callable[..., pd.DataFrame]] = {
    "recorded_taker_flow": recorded_taker_flow,
    "volume_profile": volume_profile_proxy,
    "liquidity_sweep": liquidity_mss_proxy,
    "market_structure_shift": liquidity_mss_proxy,
    "liquidation_zone_estimate": liquidation_zone_estimate,
}


def build_features(frame: pd.DataFrame, names: Iterable[str]) -> tuple[pd.DataFrame, dict[str, str]]:
    """Append requested causal features and return their provenance labels."""

    output = frame.copy()
    provenance: dict[str, str] = {}
    built: set[str] = set()
    for name in names:
        definition = FEATURE_CATALOG.get(name)
        if definition is None:
            raise FeatureUnavailableError(f"feature is not registered: {name}")
        if definition.kind is SourceKind.UNAVAILABLE:
            raise FeatureUnavailableError(f"{name} is unavailable historically and cannot be invented")
        require_columns(output, definition.required_columns, name)
        builder = _BUILDERS.get(name)
        if builder and builder.__name__ not in built:
            generated = builder(output)
            for column in generated.columns:
                output[column] = generated[column]
            built.add(builder.__name__)
        provenance[name] = definition.kind.value
    output.attrs["feature_provenance"] = provenance
    return output, provenance
