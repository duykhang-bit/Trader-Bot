"""Allow-listed declarative strategies shared by research and a gated handoff."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

import numpy as np
import pandas as pd

from .features import liquidity_mss_proxy, recorded_taker_flow, volume_profile_proxy
from .model import ExecutionScenario, ExperimentSpec, SourceKind


CURRENT_BEST_UNIVERSE = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "DOGEUSDT",
    "LINKUSDT",
    "AVAXUSDT",
    "ADAUSDT",
    "LTCUSDT",
)
CURRENT_BEST_PARAMETERS = {"fast": 20, "slow": 100, "adx_min": 20.0, "btc_ma": 200}


class StrategyCompileError(ValueError):
    pass


def ema(values: np.ndarray | pd.Series, period: int) -> np.ndarray:
    values = np.asarray(values, dtype=float)
    if period < 1 or len(values) == 0:
        raise ValueError("EMA period and input must be non-empty")
    output = np.empty_like(values)
    alpha = 2 / (period + 1)
    output[0] = values[0]
    for index in range(1, len(values)):
        output[index] = alpha * values[index] + (1 - alpha) * output[index - 1]
    return output


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    previous = np.roll(close, 1)
    previous[0] = close[0]
    true_range = np.maximum(high - low, np.maximum(abs(high - previous), abs(low - previous)))
    return ema(true_range, 2 * period - 1)


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    """Match strategy_lab.py's Wilder-style ADX implementation exactly."""

    up = np.diff(high, prepend=high[0])
    down = -np.diff(low, prepend=low[0])
    positive = np.where((up > down) & (up > 0), up, 0.0)
    negative = np.where((down > up) & (down > 0), down, 0.0)
    average_range = atr(high, low, close, period)
    positive_di = 100 * ema(positive, 2 * period - 1) / np.maximum(average_range, 1e-12)
    negative_di = 100 * ema(negative, 2 * period - 1) / np.maximum(average_range, 1e-12)
    dx = 100 * abs(positive_di - negative_di) / np.maximum(positive_di + negative_di, 1e-12)
    return ema(dx, 2 * period - 1)


def _require_bars(frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...]) -> pd.DatetimeIndex:
    missing = sorted(set(universe).difference(frames))
    if missing:
        raise StrategyCompileError(f"missing symbols: {', '.join(missing)}")
    common: pd.DatetimeIndex | None = None
    required = {"open", "high", "low", "close", "volume"}
    for symbol in universe:
        frame = frames[symbol]
        absent = required.difference(frame.columns)
        if absent:
            raise StrategyCompileError(f"{symbol} is missing columns: {', '.join(sorted(absent))}")
        index = pd.DatetimeIndex(frame.index)
        if index.tz is None:
            raise StrategyCompileError("strategy bars need timezone-aware indexes")
        common = index if common is None else common.intersection(index)
    if common is None or len(common) < 2:
        raise StrategyCompileError("strategy universe has insufficient common bars")
    return common.sort_values()


def _target_frame(index: pd.DatetimeIndex, values: np.ndarray, parameters: Mapping[str, Any]) -> pd.DataFrame:
    result = pd.DataFrame(index=index)
    result["target"] = np.asarray(values, dtype=float)
    result["stop_pct"] = float(parameters.get("stop_pct", 0.0))
    result["target_pct"] = float(parameters.get("target_pct", 0.0))
    return result


def _baseline_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    fast = int(parameters["fast"])
    slow = int(parameters["slow"])
    adx_min = float(parameters["adx_min"])
    btc_ma = int(parameters["btc_ma"])
    btc_close = frames["BTCUSDT"].loc[common, "close"].to_numpy(dtype=float)
    btc_ok = btc_close > ema(btc_close, btc_ma)
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        bars = frames[symbol].loc[common]
        high = bars["high"].to_numpy(dtype=float)
        low = bars["low"].to_numpy(dtype=float)
        close = bars["close"].to_numpy(dtype=float)
        position = ((ema(close, fast) > ema(close, slow)) & (adx(high, low, close) > adx_min) & btc_ok)
        position = position.astype(float)
        position[:slow] = 0.0
        output[symbol] = _target_frame(common, position, parameters)
    return output


def _buy_hold_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    return {symbol: _target_frame(common, np.ones(len(common)), parameters) for symbol in universe}


def _cta_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    lookbacks = tuple(int(value) for value in parameters["lookbacks"])
    vol_window = int(parameters["vol_window"])
    vol_target = float(parameters["vol_target"])
    long_only = bool(parameters["long_only"])
    bars_per_year = float(parameters.get("bars_per_year", 6 * 365))
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        close = frames[symbol].loc[common, "close"].to_numpy(dtype=float)
        signal = np.zeros(len(close))
        for lookback in lookbacks:
            component = np.zeros(len(close))
            component[lookback:] = np.sign(close[lookback:] / close[:-lookback] - 1)
            signal += component / len(lookbacks)
        if long_only:
            signal = np.maximum(signal, 0)
        returns = pd.Series(close).pct_change()
        volatility = returns.rolling(vol_window, min_periods=vol_window).std(ddof=0).to_numpy() * np.sqrt(bars_per_year)
        size = np.clip(vol_target / np.maximum(volatility, 1e-12), 0, 1)
        target = np.nan_to_num(signal * size)
        target[: max(max(lookbacks), vol_window)] = 0
        output[symbol] = _target_frame(common, target, parameters)
    return output


def _cross_sectional_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    lookback = int(parameters["lookback"])
    top = int(parameters["top"])
    long_short = bool(parameters["long_short"])
    rebalance = int(parameters["rebalance_bars"])
    if top * (2 if long_short else 1) > len(universe):
        raise StrategyCompileError("cross-sectional buckets exceed the universe")
    closes = np.vstack([frames[symbol].loc[common, "close"].to_numpy(dtype=float) for symbol in universe])
    target = np.zeros_like(closes)
    current = np.zeros(len(universe))
    denominator = top * (2 if long_short else 1)
    for index in range(lookback, len(common)):
        if index == lookback or (index - lookback) % rebalance == 0:
            trailing = closes[:, index] / closes[:, index - lookback] - 1
            order = np.argsort(trailing, kind="stable")
            current = np.zeros(len(universe))
            current[order[-top:]] = len(universe) / denominator
            if long_short:
                current[order[:top]] = -len(universe) / denominator
        target[:, index] = current
    return {
        symbol: _target_frame(common, target[row], parameters)
        for row, symbol in enumerate(universe)
    }


def _mean_reversion_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    window = int(parameters["window"])
    entry_z = float(parameters["entry_z"])
    regime = int(parameters["regime"])
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        close = frames[symbol].loc[common, "close"].astype(float)
        mean = close.rolling(window, min_periods=window).mean()
        deviation = close.rolling(window, min_periods=window).std(ddof=0).replace(0, np.nan)
        zscore = (close - mean) / deviation
        regime_mean = close.rolling(regime, min_periods=regime).mean()
        target = ((zscore < -entry_z) & (close > regime_mean)).astype(float).to_numpy()
        output[symbol] = _target_frame(common, target, parameters)
    return output


def _funding_carry_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    """Short rich funding; metadata requires a separately recorded spot hedge."""

    common = _require_bars(frames, universe)
    window = int(parameters["window"])
    threshold = float(parameters["threshold"])
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        frame = frames[symbol].loc[common]
        if "funding_rate" not in frame:
            raise StrategyCompileError("funding_carry requires recorded funding_rate aligned to bars")
        average = frame["funding_rate"].astype(float).rolling(window, min_periods=window).mean()
        target = -(average > threshold).astype(float).to_numpy()
        result = _target_frame(common, target, parameters)
        result.attrs["requires_spot_hedge"] = True
        output[symbol] = result
    return output


def _taker_flow_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    window = int(parameters["window"])
    threshold = float(parameters["buy_ratio"])
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        frame = frames[symbol].loc[common]
        feature = recorded_taker_flow(frame, window=window)
        target = (feature["taker_buy_ratio"] >= threshold).astype(float).to_numpy()
        output[symbol] = _target_frame(common, target, parameters)
    return output


def _liquidity_mss_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    lookback = int(parameters["lookback"])
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        feature = liquidity_mss_proxy(frames[symbol].loc[common], lookback=lookback)
        target = (feature["sweep_low_proxy"] & feature["bullish_mss_proxy"]).astype(float).to_numpy()
        output[symbol] = _target_frame(common, target, parameters)
    return output


def _combined_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    """Current-best trend signal filtered by explicitly selected causal features."""

    baseline_parameters = {key: parameters[key] for key in CURRENT_BEST_PARAMETERS}
    baseline_parameters.update({key: parameters[key] for key in ("stop_pct", "target_pct") if key in parameters})
    output = _baseline_targets(frames, universe, baseline_parameters)
    filters = tuple(parameters.get("filters", ()))
    allowed = {"recorded_taker_flow", "volume_profile", "liquidity_mss"}
    unknown = set(filters).difference(allowed)
    if unknown:
        raise StrategyCompileError(f"unsupported combined filters: {', '.join(sorted(unknown))}")
    for symbol in universe:
        frame = frames[symbol].loc[output[symbol].index]
        keep = pd.Series(True, index=frame.index)
        if "recorded_taker_flow" in filters:
            flow = recorded_taker_flow(frame, int(parameters.get("flow_window", 20)))
            keep &= flow["taker_buy_ratio"] >= float(parameters.get("flow_ratio", 0.5))
        if "volume_profile" in filters:
            profile = volume_profile_proxy(frame, int(parameters.get("vp_window", 50)))
            keep &= frame["close"] >= profile["vp_proxy_center"]
        if "liquidity_mss" in filters:
            structure = liquidity_mss_proxy(frame, int(parameters.get("mss_lookback", 20)))
            keep &= structure["bullish_mss_proxy"] | structure["sweep_low_proxy"]
        output[symbol]["target"] *= keep.fillna(False).astype(float)
    return output


def _vol_scale(close: np.ndarray, vol_window: int, vol_target: float, bars_per_year: float) -> np.ndarray:
    if vol_target <= 0:
        return np.ones(len(close))
    returns = pd.Series(close).pct_change()
    volatility = returns.rolling(vol_window, min_periods=vol_window).std(ddof=0).to_numpy()
    volatility = volatility * np.sqrt(bars_per_year)
    return np.nan_to_num(np.clip(vol_target / np.maximum(volatility, 1e-12), 0, 1))


def _btc_regime(
    frames: Mapping[str, pd.DataFrame], common: pd.DatetimeIndex, period: int
) -> np.ndarray:
    """+1 when BTC closes above its EMA, -1 below, 0 when the gate is disabled."""

    if period <= 0:
        return np.zeros(len(common))
    btc_close = frames["BTCUSDT"].loc[common, "close"].to_numpy(dtype=float)
    regime = np.where(btc_close > ema(btc_close, period), 1.0, -1.0)
    regime[:period] = 0.0
    return regime


def _breakout_positions(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    regime: np.ndarray | None,
    entry: int,
    exit_lookback: int,
    trail_atr: float,
    atr_period: int,
    allow_short: bool,
) -> np.ndarray:
    """Donchian breakout entry with a chandelier ATR trail, decided on closed bars."""

    average_range = atr(high, low, close, atr_period)
    position = np.zeros(len(close))
    state = 0
    extreme = 0.0
    warmup = max(entry, exit_lookback, atr_period * 2)
    for index in range(warmup, len(close)):
        prior_high = high[index - entry:index].max()
        prior_low = low[index - entry:index].min()
        exit_high = high[index - exit_lookback:index].max()
        exit_low = low[index - exit_lookback:index].min()
        gate = 0.0 if regime is None else regime[index]
        if state > 0:
            extreme = max(extreme, close[index])
            if close[index] < extreme - trail_atr * average_range[index] or close[index] < exit_low:
                state = 0
        elif state < 0:
            extreme = min(extreme, close[index])
            if close[index] > extreme + trail_atr * average_range[index] or close[index] > exit_high:
                state = 0
        if state == 0:
            long_ok = regime is None or gate > 0
            short_ok = allow_short and (regime is None or gate < 0)
            if close[index] > prior_high and long_ok:
                state, extreme = 1, close[index]
            elif close[index] < prior_low and short_ok:
                state, extreme = -1, close[index]
        position[index] = state
    return position


def _trend_breakout_ls_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    btc_period = int(parameters["btc_regime"])
    regime = _btc_regime(frames, common, btc_period) if btc_period > 0 else None
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        bars = frames[symbol].loc[common]
        high = bars["high"].to_numpy(dtype=float)
        low = bars["low"].to_numpy(dtype=float)
        close = bars["close"].to_numpy(dtype=float)
        direction = _breakout_positions(
            high, low, close, regime,
            int(parameters["entry"]), int(parameters["exit_lookback"]),
            float(parameters["trail_atr"]), int(parameters["atr_period"]),
            bool(parameters["allow_short"]),
        )
        size = _vol_scale(
            close, int(parameters["vol_window"]), float(parameters["vol_target"]),
            float(parameters.get("bars_per_year", 6 * 365)),
        )
        target = direction * size
        # Keep size fixed for the life of a trade so the simulator does not churn fees.
        for index in range(1, len(target)):
            if direction[index] != 0 and direction[index] == direction[index - 1]:
                target[index] = target[index - 1]
        output[symbol] = _target_frame(common, target, parameters)
    return output


def _sweep_reclaim_positions(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    parameters: Mapping[str, Any],
    allowed_long: np.ndarray,
    allowed_short: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Liquidity sweep of a prior extreme followed by a closed-bar reclaim.

    The stop sits beyond the sweep wick and the target is a fixed reward multiple.
    Exits are evaluated on later bars only, so no decision uses unseen data.
    """

    lookback = int(parameters["lookback"])
    reward = float(parameters["reward_risk"])
    max_hold = int(parameters["max_hold"])
    buffer = float(parameters.get("stop_buffer_pct", 0.001))
    max_risk = float(parameters.get("max_risk_pct", 0.08))
    position = np.zeros(len(close))
    stops = np.zeros(len(close))
    takes = np.zeros(len(close))
    state = 0
    stop_level = take_level = 0.0
    held = 0
    stop_pct = take_pct = 0.0
    for index in range(lookback, len(close)):
        if state != 0:
            held += 1
            if state > 0:
                hit = low[index] <= stop_level or high[index] >= take_level
            else:
                hit = high[index] >= stop_level or low[index] <= take_level
            if hit or held >= max_hold:
                state = 0
        if state == 0:
            prior_low = low[index - lookback:index].min()
            prior_high = high[index - lookback:index].max()
            if low[index] < prior_low and close[index] > prior_low and allowed_long[index]:
                candidate_stop = low[index] * (1 - buffer)
                risk = (close[index] - candidate_stop) / close[index]
                if 0 < risk <= max_risk:
                    state, held = 1, 0
                    stop_level = candidate_stop
                    take_level = close[index] * (1 + reward * risk)
                    stop_pct, take_pct = risk, reward * risk
            elif high[index] > prior_high and close[index] < prior_high and allowed_short[index]:
                candidate_stop = high[index] * (1 + buffer)
                risk = (candidate_stop - close[index]) / close[index]
                if 0 < risk <= max_risk:
                    state, held = -1, 0
                    stop_level = candidate_stop
                    take_level = close[index] * (1 - reward * risk)
                    stop_pct, take_pct = risk, reward * risk
        position[index] = state
        stops[index] = stop_pct if state else 0.0
        takes[index] = take_pct if state else 0.0
    return position, stops, takes


def _sweep_reclaim_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    common = _require_bars(frames, universe)
    trend_period = int(parameters["trend_ema"])
    adx_max = float(parameters["adx_max"])
    allow_short = bool(parameters["allow_short"])
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        bars = frames[symbol].loc[common]
        open_ = bars["open"].to_numpy(dtype=float)
        high = bars["high"].to_numpy(dtype=float)
        low = bars["low"].to_numpy(dtype=float)
        close = bars["close"].to_numpy(dtype=float)
        allowed_long = np.ones(len(close), dtype=bool)
        allowed_short = np.full(len(close), allow_short, dtype=bool)
        if trend_period > 0:
            trend = ema(close, trend_period)
            allowed_long &= close > trend
            allowed_short &= close < trend
            allowed_long[:trend_period] = False
            allowed_short[:trend_period] = False
        if adx_max > 0:
            ranging = adx(high, low, close) < adx_max
            allowed_long &= ranging
            allowed_short &= ranging
        direction, stops, takes = _sweep_reclaim_positions(
            open_, high, low, close, parameters, allowed_long, allowed_short
        )
        result = pd.DataFrame(index=common)
        result["target"] = direction
        result["stop_pct"] = stops
        result["target_pct"] = takes
        output[symbol] = result
    return output


def _blend_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    """Equal-risk blend of the breakout trend and sweep-reclaim sleeves."""

    trend_keys = ("entry", "exit_lookback", "trail_atr", "atr_period", "btc_regime",
                  "vol_window", "vol_target", "allow_short")
    sweep_keys = ("lookback", "reward_risk", "max_hold", "trend_ema", "adx_max", "allow_short")
    trend = _trend_breakout_ls_targets(frames, universe, {key: parameters[key] for key in trend_keys})
    sweep = _sweep_reclaim_targets(frames, universe, {key: parameters[key] for key in sweep_keys})
    weight = float(parameters["trend_weight"])
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        combined = weight * trend[symbol]["target"] + (1 - weight) * sweep[symbol]["target"]
        result = pd.DataFrame(index=trend[symbol].index)
        result["target"] = combined.to_numpy(dtype=float)
        result["stop_pct"] = float(parameters.get("stop_pct", 0.0))
        result["target_pct"] = 0.0
        output[symbol] = result
    return output


_TURTLE_KEYS = ("entry", "exit_lookback", "trail_atr", "atr_period", "btc_regime",
                "vol_window", "vol_target", "allow_short")


def _baseline_turtle_combo_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    """Combine the long-only EMA/ADX baseline with the long/short Turtle sleeve.

    mode="switch": BTC above its EMA uses the baseline, below uses the Turtle sleeve.
    mode="blend": fixed weights on both sleeves at all times.
    mode="short_overlay": baseline longs plus only the Turtle sleeve's short side.
    All inputs are closed-bar values, so the combination adds no lookahead.
    """

    common = _require_bars(frames, universe)
    baseline = _baseline_targets(
        frames, universe, {key: parameters[key] for key in CURRENT_BEST_PARAMETERS}
    )
    turtle = _trend_breakout_ls_targets(
        frames, universe, {key: parameters[key] for key in _TURTLE_KEYS}
    )
    mode = str(parameters["mode"])
    weight = float(parameters["baseline_weight"])
    switch = _btc_regime(frames, common, int(parameters["switch_ema"]))
    output: dict[str, pd.DataFrame] = {}
    for symbol in universe:
        base = baseline[symbol]["target"].to_numpy(dtype=float)
        sleeve = turtle[symbol]["target"].to_numpy(dtype=float)
        if mode == "switch":
            target = np.where(switch > 0, base, np.where(switch < 0, sleeve, 0.0))
        elif mode == "blend":
            target = weight * base + (1 - weight) * sleeve
        elif mode == "short_overlay":
            target = weight * base + (1 - weight) * np.minimum(sleeve, 0.0)
        else:
            raise StrategyCompileError(f"unsupported combo mode: {mode}")
        output[symbol] = _target_frame(common, target, parameters)
    return output


def _baseline_concentrated_targets(
    frames: Mapping[str, pd.DataFrame], universe: tuple[str, ...], parameters: Mapping[str, Any]
) -> dict[str, pd.DataFrame]:
    """Current-best EMA/ADX/BTC long signal, but capital is concentrated in at most
    ``top_k`` coins ranked by trailing ``rank_lookback``-bar return.

    Selection is recomputed every ``rebalance_bars`` bars from closed bars only;
    a held coin is dropped immediately when its baseline signal turns off.
    Each selected coin gets weight N/top_k, so total exposure never exceeds the
    portfolio (sum of |target| <= N, enforced by the engine).
    """

    common = _require_bars(frames, universe)
    baseline = _baseline_targets(
        frames, universe, {key: parameters[key] for key in CURRENT_BEST_PARAMETERS}
    )
    top_k = int(parameters["top_k"])
    lookback = int(parameters["rank_lookback"])
    rebalance = int(parameters["rebalance_bars"])
    if not 1 <= top_k <= len(universe):
        raise StrategyCompileError("top_k must be between 1 and the universe size")
    n = len(universe)
    active = np.vstack([baseline[symbol]["target"].to_numpy(dtype=float) > 0 for symbol in universe])
    closes = np.vstack([frames[symbol].loc[common, "close"].to_numpy(dtype=float) for symbol in universe])
    momentum = np.full_like(closes, -np.inf)
    momentum[:, lookback:] = closes[:, lookback:] / closes[:, :-lookback] - 1.0
    chosen = np.zeros_like(closes, dtype=bool)
    selected: set[int] = set()
    for i in range(closes.shape[1]):
        selected = {j for j in selected if active[j, i]}
        if i % rebalance == 0 or not selected:
            eligible = [j for j in range(n) if active[j, i] and np.isfinite(momentum[j, i])]
            eligible.sort(key=lambda j: momentum[j, i], reverse=True)
            selected = set(eligible[:top_k])
        for j in selected:
            chosen[j, i] = True
    weight = n / top_k
    return {
        symbol: _target_frame(common, chosen[j].astype(float) * weight, parameters)
        for j, symbol in enumerate(universe)
    }


@dataclass(frozen=True)
class StrategyTemplate:
    strategy_id: str
    defaults: Mapping[str, Any]
    allowed_parameters: frozenset[str]
    feature_sources: Mapping[str, SourceKind]
    builder: Callable[[Mapping[str, pd.DataFrame], tuple[str, ...], Mapping[str, Any]], dict[str, pd.DataFrame]]
    description: str


_COMMON_RISK_PARAMETERS = frozenset({"stop_pct", "target_pct"})
STRATEGY_REGISTRY: dict[str, StrategyTemplate] = {
    "current_best_ema_adx_btc": StrategyTemplate(
        "current_best_ema_adx_btc", CURRENT_BEST_PARAMETERS,
        frozenset(CURRENT_BEST_PARAMETERS) | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED}, _baseline_targets,
        "Exact repository current-best: 4h long-only EMA20/100 + ADX20 + BTC EMA200.",
    ),
    "buy_and_hold_equal_weight": StrategyTemplate(
        "buy_and_hold_equal_weight", {}, _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED}, _buy_hold_targets,
        "Equal-weight buy-and-hold baseline.",
    ),
    "cta_vol_target": StrategyTemplate(
        "cta_vol_target",
        {"lookbacks": (20, 60, 120), "vol_window": 30, "vol_target": 0.4, "long_only": True},
        frozenset({"lookbacks", "vol_window", "vol_target", "long_only", "bars_per_year"}) | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED}, _cta_targets,
        "Multi-horizon time-series momentum with volatility targeting.",
    ),
    "cross_sectional_momentum": StrategyTemplate(
        "cross_sectional_momentum",
        {"lookback": 42, "top": 2, "long_short": False, "rebalance_bars": 42},
        frozenset({"lookback", "top", "long_short", "rebalance_bars"}) | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED}, _cross_sectional_targets,
        "Cross-sectional trailing-return ranks with fixed rebalance dates.",
    ),
    "funding_carry": StrategyTemplate(
        "funding_carry", {"window": 21, "threshold": 0.0001},
        frozenset({"window", "threshold"}) | _COMMON_RISK_PARAMETERS,
        {"funding": SourceKind.RECORDED, "spot_hedge": SourceKind.RECORDED}, _funding_carry_targets,
        "Funding carry requiring a separately recorded spot hedge and its costs.",
    ),
    "trend_mean_reversion": StrategyTemplate(
        "trend_mean_reversion", {"window": 20, "entry_z": 2.0, "regime": 200},
        frozenset({"window", "entry_z", "regime"}) | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED}, _mean_reversion_targets,
        "Mean reversion only inside a causal long-term regime.",
    ),
    "recorded_taker_flow": StrategyTemplate(
        "recorded_taker_flow", {"window": 20, "buy_ratio": 0.55},
        frozenset({"window", "buy_ratio"}) | _COMMON_RISK_PARAMETERS,
        {"recorded_taker_flow": SourceKind.RECORDED}, _taker_flow_targets,
        "Recorded kline taker-flow pressure, without OHLCV fallback.",
    ),
    "liquidity_mss_proxy": StrategyTemplate(
        "liquidity_mss_proxy", {"lookback": 20},
        frozenset({"lookback"}) | _COMMON_RISK_PARAMETERS,
        {"liquidity_sweep": SourceKind.PROXY, "market_structure_shift": SourceKind.PROXY},
        _liquidity_mss_targets,
        "Candle-extrema liquidity/MSS proxy, not recorded resting liquidity.",
    ),
    "combined_systematic": StrategyTemplate(
        "combined_systematic",
        {**CURRENT_BEST_PARAMETERS, "filters": ()},
        frozenset(CURRENT_BEST_PARAMETERS) | frozenset({
            "filters", "flow_window", "flow_ratio", "vp_window", "mss_lookback"
        }) | _COMMON_RISK_PARAMETERS,
        {
            "ohlcv": SourceKind.RECORDED,
            "recorded_taker_flow": SourceKind.RECORDED,
            "volume_profile": SourceKind.PROXY,
            "liquidity_sweep": SourceKind.PROXY,
            "market_structure_shift": SourceKind.PROXY,
        },
        _combined_targets,
        "Current-best trend signal plus an allow-listed recorded/proxy filter set.",
    ),
    "trend_breakout_ls": StrategyTemplate(
        "trend_breakout_ls",
        {"entry": 20, "exit_lookback": 10, "trail_atr": 3.0, "atr_period": 14, "btc_regime": 200,
         "vol_window": 42, "vol_target": 0.6, "allow_short": True},
        frozenset({"entry", "exit_lookback", "trail_atr", "atr_period", "btc_regime",
                   "vol_window", "vol_target", "allow_short", "bars_per_year"}) | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED}, _trend_breakout_ls_targets,
        "Long/short Donchian breakout with chandelier ATR exit and volatility sizing.",
    ),
    "sweep_reclaim": StrategyTemplate(
        "sweep_reclaim",
        {"lookback": 20, "reward_risk": 2.0, "max_hold": 30, "trend_ema": 200, "adx_max": 0.0,
         "allow_short": True},
        frozenset({"lookback", "reward_risk", "max_hold", "trend_ema", "adx_max", "allow_short",
                   "stop_buffer_pct", "max_risk_pct"}) | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED, "liquidity_sweep": SourceKind.PROXY},
        _sweep_reclaim_targets,
        "Candle liquidity sweep of a prior extreme plus closed-bar reclaim; wick stop and R-multiple target.",
    ),
    "trend_sweep_blend": StrategyTemplate(
        "trend_sweep_blend",
        {"entry": 20, "exit_lookback": 10, "trail_atr": 3.0, "atr_period": 14, "btc_regime": 200,
         "vol_window": 42, "vol_target": 0.6, "allow_short": True, "lookback": 20,
         "reward_risk": 2.0, "max_hold": 30, "trend_ema": 200, "adx_max": 0.0, "trend_weight": 0.5},
        frozenset({"entry", "exit_lookback", "trail_atr", "atr_period", "btc_regime", "vol_window",
                   "vol_target", "allow_short", "lookback", "reward_risk", "max_hold", "trend_ema",
                   "adx_max", "trend_weight"}) | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED, "liquidity_sweep": SourceKind.PROXY},
        _blend_targets,
        "Equal blend of the long/short breakout and sweep-reclaim sleeves.",
    ),
    "baseline_turtle_combo": StrategyTemplate(
        "baseline_turtle_combo",
        {**CURRENT_BEST_PARAMETERS, "entry": 55, "exit_lookback": 20, "trail_atr": 4.0,
         "atr_period": 14, "btc_regime": 0, "vol_window": 42, "vol_target": 0.6,
         "allow_short": True, "mode": "switch", "baseline_weight": 0.5, "switch_ema": 200},
        frozenset(CURRENT_BEST_PARAMETERS) | frozenset(_TURTLE_KEYS) | frozenset({
            "mode", "baseline_weight", "switch_ema", "bars_per_year"
        }) | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED}, _baseline_turtle_combo_targets,
        "Current-best long-only trend combined with the long/short 55/20 Turtle sleeve.",
    ),

    "baseline_concentrated": StrategyTemplate(
        "baseline_concentrated",
        {**CURRENT_BEST_PARAMETERS, "top_k": 4, "rank_lookback": 42, "rebalance_bars": 6},
        frozenset(CURRENT_BEST_PARAMETERS) | frozenset({"top_k", "rank_lookback", "rebalance_bars"})
        | _COMMON_RISK_PARAMETERS,
        {"ohlcv": SourceKind.RECORDED}, _baseline_concentrated_targets,
        "Current-best long signal with capital concentrated in the top-K momentum coins.",
    ),
}


@dataclass(frozen=True)
class CompiledStrategy:
    strategy_id: str
    parameters: Mapping[str, Any]
    universe: tuple[str, ...]
    timeframe: str
    feature_sources: Mapping[str, SourceKind]
    _builder: Callable[[Mapping[str, pd.DataFrame], tuple[str, ...], Mapping[str, Any]], dict[str, pd.DataFrame]]

    def targets(self, frames: Mapping[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        return self._builder(frames, self.universe, self.parameters)

    def decision(self, frames: Mapping[str, pd.DataFrame]) -> dict[str, float]:
        """Return only the latest closed-bar target for exact live/backtest parity."""

        targets = self.targets(frames)
        return {symbol: float(frame["target"].iloc[-1]) for symbol, frame in targets.items()}


def _validate_parameters(strategy_id: str, parameters: Mapping[str, Any]) -> dict[str, Any]:
    try:
        template = STRATEGY_REGISTRY[strategy_id]
    except KeyError as exc:
        raise StrategyCompileError(f"strategy is not allow-listed: {strategy_id}") from exc
    unknown = set(parameters).difference(template.allowed_parameters)
    if unknown:
        raise StrategyCompileError(f"unsupported parameters: {', '.join(sorted(unknown))}")
    merged = dict(template.defaults)
    merged.update(parameters)
    for name in ("fast", "slow", "btc_ma", "window", "regime", "lookback", "vol_window", "rebalance_bars", "rank_lookback"):
        if name in merged and int(merged[name]) < 2:
            raise StrategyCompileError(f"{name} must be at least two")
    for name in ("stop_pct", "target_pct"):
        if name in merged and not 0 <= float(merged[name]) < 1:
            raise StrategyCompileError(f"{name} must be in [0, 1)")
    return merged


def compile_strategy(spec: ExperimentSpec | Mapping[str, Any]) -> CompiledStrategy:
    if not isinstance(spec, ExperimentSpec):
        spec = ExperimentSpec.from_dict(spec)
    template = STRATEGY_REGISTRY.get(spec.strategy_id)
    if template is None:
        raise StrategyCompileError(f"strategy is not allow-listed: {spec.strategy_id}")
    parameters = _validate_parameters(spec.strategy_id, spec.parameters)
    declared = {key: SourceKind(value) for key, value in spec.feature_sources.items()}
    required_sources = dict(template.feature_sources)
    if spec.strategy_id == "combined_systematic":
        active = {"ohlcv"}
        filters = set(parameters.get("filters", ()))
        if "recorded_taker_flow" in filters:
            active.add("recorded_taker_flow")
        if "volume_profile" in filters:
            active.add("volume_profile")
        if "liquidity_mss" in filters:
            active.update({"liquidity_sweep", "market_structure_shift"})
        required_sources = {key: value for key, value in required_sources.items() if key in active}
    for feature, expected in required_sources.items():
        if feature not in declared:
            raise StrategyCompileError(f"feature source must be declared: {feature}")
        actual = declared[feature]
        if actual is not expected:
            raise StrategyCompileError(
                f"{feature} must be labelled {expected.value}, not {actual.value}"
            )
    unknown_sources = set(declared).difference(template.feature_sources)
    if unknown_sources:
        raise StrategyCompileError(f"unsupported feature sources: {', '.join(sorted(unknown_sources))}")
    return CompiledStrategy(
        strategy_id=spec.strategy_id,
        parameters=parameters,
        universe=spec.universe,
        timeframe=spec.timeframe,
        feature_sources=required_sources,
        _builder=template.builder,
    )


def current_best_spec(experiment_id: str = "BASELINE-CURRENT") -> ExperimentSpec:
    return ExperimentSpec(
        experiment_id=experiment_id,
        hypothesis="Repository current-best baseline, fixed before candidate research.",
        strategy_id="current_best_ema_adx_btc",
        parameters=CURRENT_BEST_PARAMETERS,
        universe=CURRENT_BEST_UNIVERSE,
        timeframe="4h",
        feature_sources={"ohlcv": SourceKind.RECORDED},
        scenarios=(ExecutionScenario(),),
        citations=("trading-bot/strategy_lab.py:strat_ema_adx_btc",),
    )


def buy_and_hold_spec(experiment_id: str = "BASELINE-BUY-HOLD") -> ExperimentSpec:
    return ExperimentSpec(
        experiment_id=experiment_id,
        hypothesis="Equal-weight buy-and-hold comparison, fixed before candidate research.",
        strategy_id="buy_and_hold_equal_weight",
        parameters={},
        universe=CURRENT_BEST_UNIVERSE,
        timeframe="4h",
        feature_sources={"ohlcv": SourceKind.RECORDED},
        scenarios=(ExecutionScenario(),),
        citations=("Standard passive benchmark",),
    )
