"""Causal event-driven portfolio simulator with realistic adverse execution rules."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .model import ExecutionScenario


class SimulationError(ValueError):
    pass


@dataclass
class Position:
    symbol: str
    direction: int
    quantity: float
    entry_price: float
    entry_time: pd.Timestamp
    margin: float
    stop_price: float | None
    target_price: float | None
    liquidation_price: float
    target_value: float
    entry_fee: float
    entry_slippage: float
    funding_pnl: float = 0.0
    pending_stop_due: int | None = None

    @property
    def side(self) -> str:
        return "LONG" if self.direction > 0 else "SHORT"

    def notional(self, price: float) -> float:
        return abs(self.quantity * price)

    def unrealized(self, price: float) -> float:
        return self.direction * self.quantity * (price - self.entry_price)


@dataclass(frozen=True)
class SimulationResult:
    scenario: ExecutionScenario
    strategy_id: str
    ledger: pd.DataFrame
    trades: pd.DataFrame
    equity_curve: pd.DataFrame
    ending_equity: float
    ruined: bool
    liquidation_count: int
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def reconcile(self, tolerance: float = 1e-8) -> float:
        components = ("gross_pnl", "fees", "slippage", "funding_pnl", "liquidation_pnl")
        delta = float(self.ledger[list(components)].sum().sum()) if len(self.ledger) else 0.0
        expected = self.scenario.initial_equity + delta
        difference = self.ending_equity - expected
        if abs(difference) > tolerance:
            raise SimulationError(
                f"ledger does not reconcile: ending={self.ending_equity}, expected={expected}"
            )
        return difference

    def ledger_records(self) -> list[dict[str, Any]]:
        return _records(self.ledger)

    def trade_records(self) -> list[dict[str, Any]]:
        return _records(self.trades)

    def equity_records(self) -> list[dict[str, Any]]:
        return _records(self.equity_curve)


def _records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        converted: dict[str, Any] = {}
        for key, value in row.items():
            if isinstance(value, pd.Timestamp):
                converted[key] = value.isoformat()
            elif isinstance(value, np.generic):
                converted[key] = value.item()
            elif pd.isna(value):
                converted[key] = None
            else:
                converted[key] = value
        output.append(converted)
    return output


def _as_utc_index(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    result = frame.copy()
    if not isinstance(result.index, pd.DatetimeIndex):
        column = "open_time" if "open_time" in result else "timestamp" if "timestamp" in result else None
        if column is None:
            raise SimulationError(f"{name} needs a DatetimeIndex or timestamp column")
        result.index = pd.to_datetime(result[column], utc=True)
    elif result.index.tz is None:
        result.index = result.index.tz_localize("UTC")
    else:
        result.index = result.index.tz_convert("UTC")
    if result.index.has_duplicates or not result.index.is_monotonic_increasing:
        raise SimulationError(f"{name} timestamps must be unique and increasing")
    return result


def _signal_frame(value: pd.DataFrame | pd.Series, index: pd.DatetimeIndex) -> pd.DataFrame:
    if isinstance(value, pd.Series):
        result = value.to_frame("target")
    else:
        result = value.copy()
    result = _as_utc_index(result, "signals")
    if "target" not in result:
        raise SimulationError("signals need a target column")
    result = result.reindex(index)
    if result["target"].isna().any():
        raise SimulationError("signals do not cover every trade bar")
    for column in ("stop_pct", "target_pct"):
        if column not in result:
            result[column] = 0.0
        result[column] = result[column].fillna(0.0).astype(float)
    result["target"] = result["target"].astype(float)
    if not np.isfinite(result["target"].to_numpy()).all():
        raise SimulationError("target exposure must be finite")
    if (result[["stop_pct", "target_pct"]] < 0).any().any():
        raise SimulationError("stop and target percentages cannot be negative")
    return result


class PortfolioSimulator:
    """Execute closed-bar targets at the next bar and account every cash flow."""

    REQUIRED_BAR_COLUMNS = ("open", "high", "low", "close")

    def __init__(self, scenario: ExecutionScenario, strategy_id: str = "candidate") -> None:
        self.scenario = scenario
        self.strategy_id = strategy_id

    def run(
        self,
        trade_bars: Mapping[str, pd.DataFrame],
        signals: Mapping[str, pd.DataFrame | pd.Series],
        mark_bars: Mapping[str, pd.DataFrame] | None = None,
        funding: Mapping[str, pd.DataFrame] | None = None,
    ) -> SimulationResult:
        symbols = tuple(sorted(trade_bars))
        if not symbols or set(symbols) != set(signals):
            raise SimulationError("trade bars and signals must have the same non-empty universe")
        mark_bars = mark_bars or trade_bars
        if set(mark_bars) != set(symbols):
            raise SimulationError("mark bars must cover the same universe")
        funding = funding or {symbol: pd.DataFrame(columns=("funding_rate",)) for symbol in symbols}
        if set(funding) != set(symbols):
            raise SimulationError("funding must cover the same universe")

        trades_by_symbol = {
            symbol: _as_utc_index(trade_bars[symbol], f"trade bars for {symbol}")
            for symbol in symbols
        }
        marks_by_symbol = {
            symbol: _as_utc_index(mark_bars[symbol], f"mark bars for {symbol}")
            for symbol in symbols
        }
        common = trades_by_symbol[symbols[0]].index
        for symbol in symbols:
            common = common.intersection(trades_by_symbol[symbol].index)
            common = common.intersection(marks_by_symbol[symbol].index)
        common = common.sort_values()
        if len(common) < 2:
            raise SimulationError("at least two common bars are required")
        for symbol in symbols:
            trade = trades_by_symbol[symbol].reindex(common)
            mark = marks_by_symbol[symbol].reindex(common)
            missing_columns = set(self.REQUIRED_BAR_COLUMNS).difference(trade.columns) | set(
                self.REQUIRED_BAR_COLUMNS
            ).difference(mark.columns)
            if missing_columns:
                raise SimulationError(f"{symbol} is missing bar columns: {', '.join(sorted(missing_columns))}")
            trades_by_symbol[symbol] = trade
            marks_by_symbol[symbol] = mark
        signal_by_symbol = {
            symbol: _signal_frame(signals[symbol], common) for symbol in symbols
        }
        aggregate_target = sum(frame["target"].abs() for frame in signal_by_symbol.values())
        if (aggregate_target > len(symbols) + 1e-12).any():
            raise SimulationError("aggregate target allocation exceeds configured portfolio capital")
        funding_by_symbol = {
            symbol: self._funding_frame(funding[symbol]) for symbol in symbols
        }

        equity = float(self.scenario.initial_equity)
        sizing_equity = equity
        positions: dict[str, Position] = {}
        blocked = {symbol: False for symbol in symbols}
        ledger: list[dict[str, Any]] = []
        completed_trades: list[dict[str, Any]] = []
        curve: list[dict[str, Any]] = []
        liquidation_count = 0
        ruined = False

        def add_event(
            timestamp: pd.Timestamp,
            event: str,
            symbol: str,
            price: float,
            quantity: float,
            reason: str,
            gross_pnl: float = 0.0,
            fees: float = 0.0,
            slippage: float = 0.0,
            funding_pnl: float = 0.0,
            liquidation_pnl: float = 0.0,
        ) -> None:
            nonlocal equity, ruined
            net = gross_pnl + fees + slippage + funding_pnl + liquidation_pnl
            equity += net
            if equity <= 0:
                ruined = True
            direction = positions[symbol].direction if symbol in positions else 0
            ledger.append(
                {
                    "timestamp": timestamp,
                    "event": event,
                    "symbol": symbol,
                    "strategy": self.strategy_id,
                    "side": "LONG" if direction > 0 else "SHORT" if direction < 0 else "FLAT",
                    "quantity": float(quantity),
                    "price": float(price),
                    "notional": float(abs(quantity * price)),
                    "gross_pnl": float(gross_pnl),
                    "fees": float(fees),
                    "slippage": float(slippage),
                    "funding_pnl": float(funding_pnl),
                    "liquidation_pnl": float(liquidation_pnl),
                    "net_pnl": float(net),
                    "equity_after": float(equity),
                    "reason": reason,
                    "leverage": float(self.scenario.leverage),
                }
            )

        def close_position(
            symbol: str,
            timestamp: pd.Timestamp,
            price: float,
            reason: str,
            liquidation: bool = False,
            extra_slippage_bps: float = 0.0,
        ) -> None:
            nonlocal liquidation_count
            position = positions[symbol]
            notional = position.notional(price)
            gross = position.direction * position.quantity * (price - position.entry_price)
            if liquidation:
                fee = 0.0
                slip = 0.0
                liquidation_pnl = -notional * self.scenario.liquidation_fee_rate
                liquidation_count += 1
            else:
                fee = -notional * self.scenario.fee_rate
                slip = -notional * (
                    self.scenario.slippage_bps + extra_slippage_bps
                ) / 10_000
                liquidation_pnl = 0.0
            add_event(
                timestamp,
                "liquidation" if liquidation else "exit",
                symbol,
                price,
                position.quantity,
                reason,
                gross_pnl=gross,
                fees=fee,
                slippage=slip,
                liquidation_pnl=liquidation_pnl,
            )
            completed_trades.append(
                {
                    "symbol": symbol,
                    "strategy": self.strategy_id,
                    "side": position.side,
                    "entry_time": position.entry_time,
                    "exit_time": timestamp,
                    "entry_price": position.entry_price,
                    "exit_price": float(price),
                    "quantity": position.quantity,
                    "gross_pnl": float(gross),
                    "fees": float(-position.entry_fee + fee),
                    "slippage": float(-position.entry_slippage + slip),
                    "funding_pnl": float(position.funding_pnl),
                    "liquidation_pnl": float(liquidation_pnl),
                    "net_pnl": float(
                        gross - position.entry_fee - position.entry_slippage
                        + fee + slip + position.funding_pnl + liquidation_pnl
                    ),
                    "return_on_margin_pct": float(
                        (gross - position.entry_fee - position.entry_slippage + fee + slip
                         + position.funding_pnl + liquidation_pnl)
                        / position.margin * 100
                    ) if position.margin else 0.0,
                    "reason": reason,
                    "leverage": float(self.scenario.leverage),
                }
            )
            del positions[symbol]

        def open_position(
            symbol: str,
            timestamp: pd.Timestamp,
            price: float,
            target: float,
            stop_pct: float,
            target_pct: float,
        ) -> None:
            nonlocal equity
            direction = 1 if target > 0 else -1
            allocation = self.scenario.allocation_fraction / len(symbols) * abs(target)
            # Reserve deterministic entry costs so a full-margin position does not
            # become insolvent solely because its opening commission was ignored.
            cost_rate = self.scenario.fee_rate + self.scenario.slippage_bps / 10_000
            margin = max(sizing_equity, 0.0) * allocation / (1 + self.scenario.leverage * cost_rate)
            notional = margin * self.scenario.leverage
            if notional <= 0:
                return
            quantity = notional / price
            fee = notional * self.scenario.fee_rate
            slip = notional * self.scenario.slippage_bps / 10_000
            stop_price = price * (1 - direction * stop_pct) if stop_pct > 0 else None
            take_price = price * (1 + direction * target_pct) if target_pct > 0 else None
            if direction > 0:
                liquidation_price = price * (
                    1 - 1 / self.scenario.leverage + self.scenario.maintenance_margin_rate
                )
                liquidation_price = max(0.0, liquidation_price)
            else:
                liquidation_price = price * (
                    1 + 1 / self.scenario.leverage - self.scenario.maintenance_margin_rate
                )
            positions[symbol] = Position(
                symbol=symbol,
                direction=direction,
                quantity=quantity,
                entry_price=price,
                entry_time=timestamp,
                margin=margin,
                stop_price=stop_price,
                target_price=take_price,
                liquidation_price=liquidation_price,
                target_value=target,
                entry_fee=fee,
                entry_slippage=slip,
            )
            add_event(
                timestamp,
                "entry",
                symbol,
                price,
                quantity,
                "next_bar_open",
                fees=-fee,
                slippage=-slip,
            )

        def rebalance_position(
            symbol: str,
            timestamp: pd.Timestamp,
            price: float,
            target: float,
            stop_pct: float,
            target_pct: float,
        ) -> None:
            """Trade only the weight delta when a continuous target changes."""

            position = positions[symbol]
            if abs(target - position.target_value) <= 1e-12:
                return
            scale = abs(target / position.target_value)
            desired_margin = position.margin * scale
            desired_quantity = position.quantity * scale
            difference = desired_quantity - position.quantity
            if abs(difference) <= max(1e-12, position.quantity * 1e-9):
                return
            if difference > 0:
                added_quantity = difference
                notional = added_quantity * price
                fee_cost = notional * self.scenario.fee_rate
                slippage_cost = notional * self.scenario.slippage_bps / 10_000
                old_quantity = position.quantity
                position.entry_price = (
                    position.entry_price * old_quantity + price * added_quantity
                ) / desired_quantity
                position.quantity = desired_quantity
                position.margin = desired_margin
                position.entry_fee += fee_cost
                position.entry_slippage += slippage_cost
                add_event(
                    timestamp,
                    "rebalance_increase",
                    symbol,
                    price,
                    added_quantity,
                    "target_weight_change",
                    fees=-fee_cost,
                    slippage=-slippage_cost,
                )
            else:
                reduced_quantity = -difference
                old_quantity = position.quantity
                fraction = reduced_quantity / old_quantity
                gross = position.direction * reduced_quantity * (price - position.entry_price)
                notional = reduced_quantity * price
                fee = -notional * self.scenario.fee_rate
                slip = -notional * self.scenario.slippage_bps / 10_000
                allocated_entry_fee = position.entry_fee * fraction
                allocated_entry_slippage = position.entry_slippage * fraction
                allocated_funding = position.funding_pnl * fraction
                allocated_margin = position.margin * fraction
                add_event(
                    timestamp,
                    "rebalance_decrease",
                    symbol,
                    price,
                    reduced_quantity,
                    "target_weight_change",
                    gross_pnl=gross,
                    fees=fee,
                    slippage=slip,
                )
                completed_trades.append(
                    {
                        "symbol": symbol,
                        "strategy": self.strategy_id,
                        "side": position.side,
                        "entry_time": position.entry_time,
                        "exit_time": timestamp,
                        "entry_price": position.entry_price,
                        "exit_price": float(price),
                        "quantity": reduced_quantity,
                        "gross_pnl": float(gross),
                        "fees": float(-allocated_entry_fee + fee),
                        "slippage": float(-allocated_entry_slippage + slip),
                        "funding_pnl": float(allocated_funding),
                        "liquidation_pnl": 0.0,
                        "net_pnl": float(
                            gross - allocated_entry_fee - allocated_entry_slippage
                            + fee + slip + allocated_funding
                        ),
                        "return_on_margin_pct": float(
                            (gross - allocated_entry_fee - allocated_entry_slippage
                             + fee + slip + allocated_funding) / allocated_margin * 100
                        ) if allocated_margin else 0.0,
                        "reason": "target_weight_change",
                        "leverage": float(self.scenario.leverage),
                    }
                )
                position.quantity = desired_quantity
                position.margin = desired_margin
                position.entry_fee -= allocated_entry_fee
                position.entry_slippage -= allocated_entry_slippage
                position.funding_pnl -= allocated_funding
            position.target_value = target
            position.stop_price = (
                position.entry_price * (1 - position.direction * stop_pct)
                if stop_pct > 0 else None
            )
            position.target_price = (
                position.entry_price * (1 + position.direction * target_pct)
                if target_pct > 0 else None
            )
            if position.direction > 0:
                position.liquidation_price = max(
                    0.0,
                    position.entry_price * (
                        1 - 1 / self.scenario.leverage + self.scenario.maintenance_margin_rate
                    ),
                )
            else:
                position.liquidation_price = position.entry_price * (
                    1 + 1 / self.scenario.leverage - self.scenario.maintenance_margin_rate
                )

        def apply_funding(
            symbol: str,
            settlements: pd.DataFrame,
            bar_index: int,
        ) -> None:
            """Book archived settlements before any later same-bar exit."""

            if settlements.empty or symbol not in positions:
                return
            position = positions[symbol]
            mark_price = float(marks_by_symbol[symbol].iloc[bar_index]["open"])
            if not np.isfinite(mark_price):
                mark_price = (
                    float(marks_by_symbol[symbol].iloc[bar_index - 1]["close"])
                    if bar_index > 0
                    else position.entry_price
                )
            for funding_time, row in settlements.iterrows():
                position = positions.get(symbol)
                if position is None:
                    break
                rate = float(row["funding_rate"])
                payment = -position.direction * position.notional(mark_price) * rate
                position.funding_pnl += payment
                add_event(
                    funding_time,
                    "funding",
                    symbol,
                    mark_price,
                    position.quantity,
                    "archived_funding_settlement",
                    funding_pnl=payment,
                )

        for bar_index, timestamp in enumerate(common):
            next_timestamp = common[bar_index + 1] if bar_index + 1 < len(common) else timestamp + (
                common[-1] - common[-2]
            )
            # Positions carried across an exact settlement timestamp fund before
            # any delayed stop, signal exit, outage flatten, or intrabar trigger.
            for symbol in list(positions):
                settlements = funding_by_symbol[symbol]
                if not settlements.empty and timestamp in settlements.index:
                    apply_funding(symbol, settlements.loc[[timestamp]], bar_index)

            # A carried position already beyond liquidation at the mark open is
            # liquidated before an outage, delayed stop, rebalance, or signal exit.
            for symbol in list(positions):
                position = positions[symbol]
                mark_open = float(marks_by_symbol[symbol].loc[timestamp, "open"])
                trade_open = float(trades_by_symbol[symbol].loc[timestamp, "open"])
                if not np.isfinite(mark_open) or not np.isfinite(trade_open):
                    continue
                liquidation_gap = (
                    mark_open <= position.liquidation_price
                    if position.direction > 0
                    else mark_open >= position.liquidation_price
                )
                if liquidation_gap:
                    fill_price = (
                        min(trade_open, position.liquidation_price)
                        if position.direction > 0
                        else max(trade_open, position.liquidation_price)
                    )
                    close_position(
                        symbol,
                        timestamp,
                        fill_price,
                        "mark_price_liquidation",
                        liquidation=True,
                    )
                    blocked[symbol] = True

            # Missing data is an explicit outage scenario, never silently forward-filled.
            invalid_symbols = []
            for symbol in symbols:
                values = trades_by_symbol[symbol].loc[timestamp, list(self.REQUIRED_BAR_COLUMNS)]
                mark_values = marks_by_symbol[symbol].loc[timestamp, list(self.REQUIRED_BAR_COLUMNS)]
                if not np.isfinite(values.astype(float)).all() or not np.isfinite(mark_values.astype(float)).all():
                    invalid_symbols.append(symbol)
            for symbol in invalid_symbols:
                if symbol in positions and self.scenario.force_close_on_missing_bar:
                    prior_index = max(0, bar_index - 1)
                    prior_price = float(trades_by_symbol[symbol].iloc[prior_index]["close"])
                    close_position(
                        symbol,
                        timestamp,
                        prior_price,
                        "failed_stop_outage",
                        extra_slippage_bps=self.scenario.stop_delay_bps,
                    )
                    blocked[symbol] = True
            if invalid_symbols:
                if set(invalid_symbols) == set(symbols):
                    self._append_curve(curve, timestamp, equity, positions, trades_by_symbol, bar_index)
                    continue

            # Delayed stops execute at a later open, with deterministic adverse cost.
            for symbol in list(positions):
                position = positions[symbol]
                if position.pending_stop_due is not None and bar_index >= position.pending_stop_due:
                    open_price = float(trades_by_symbol[symbol].loc[timestamp, "open"])
                    close_position(
                        symbol,
                        timestamp,
                        open_price,
                        "delayed_stop",
                        extra_slippage_bps=self.scenario.stop_delay_bps,
                    )
                    blocked[symbol] = True

            # A target decided at close i-1 can only execute at open i.
            if bar_index > 0:
                sizing_equity = equity
                for symbol in symbols:
                    if symbol in invalid_symbols:
                        continue
                    signal = signal_by_symbol[symbol].iloc[bar_index - 1]
                    target = float(signal["target"])
                    if target == 0:
                        blocked[symbol] = False
                    desired_direction = 0 if target == 0 else (1 if target > 0 else -1)
                    open_price = float(trades_by_symbol[symbol].loc[timestamp, "open"])
                    current = positions.get(symbol)
                    if current and current.pending_stop_due is not None:
                        continue
                    if current and current.direction != desired_direction:
                        close_position(symbol, timestamp, open_price, "signal_change")
                        current = None
                    if desired_direction and current is not None and not ruined:
                        rebalance_position(
                            symbol,
                            timestamp,
                            open_price,
                            target,
                            float(signal["stop_pct"]),
                            float(signal["target_pct"]),
                        )
                    if (
                        desired_direction
                        and current is None
                        and not blocked[symbol]
                        and not ruined
                    ):
                        open_position(
                            symbol,
                            timestamp,
                            open_price,
                            target,
                            float(signal["stop_pct"]),
                            float(signal["target_pct"]),
                        )

            # Settlements later inside an aggregate bar occur after open-time
            # actions but before unknown-time intrabar exits. This conservative
            # ordering cannot omit funding from a position exposed at settlement.
            for symbol in list(positions):
                settlements = funding_by_symbol[symbol]
                if settlements.empty:
                    continue
                inside = settlements.loc[
                    (settlements.index > timestamp) & (settlements.index < next_timestamp)
                ]
                apply_funding(symbol, inside, bar_index)

            # Conservative intrabar trigger ordering uses mark highs/lows.
            for symbol in list(positions):
                if symbol in invalid_symbols:
                    continue
                position = positions[symbol]
                trade = trades_by_symbol[symbol].loc[timestamp]
                mark = marks_by_symbol[symbol].loc[timestamp]
                action, fill_price = self._intrabar_action(position, trade, mark)
                if action == "stop":
                    if self.scenario.stop_delay_bars:
                        position.pending_stop_due = bar_index + self.scenario.stop_delay_bars
                    else:
                        close_position(
                            symbol,
                            timestamp,
                            fill_price,
                            "stop",
                            extra_slippage_bps=self.scenario.stop_delay_bps,
                        )
                        blocked[symbol] = True
                elif action == "target":
                    close_position(symbol, timestamp, fill_price, "target")
                elif action == "liquidation":
                    close_position(symbol, timestamp, fill_price, "mark_price_liquidation", liquidation=True)
                    blocked[symbol] = True

            self._append_curve(curve, timestamp, equity, positions, trades_by_symbol, bar_index)
            if ruined:
                for symbol in list(positions):
                    price = float(trades_by_symbol[symbol].loc[timestamp, "close"])
                    close_position(symbol, timestamp, price, "account_ruin")
                break

        # Close open positions at the last executable trade close for exact reconciliation.
        final_timestamp = common[min(len(curve), len(common)) - 1]
        for symbol in list(positions):
            price = float(trades_by_symbol[symbol].loc[final_timestamp, "close"])
            close_position(symbol, final_timestamp, price, "end_of_test")
        if curve:
            curve[-1]["equity"] = float(equity)
            curve[-1]["realized_equity"] = float(equity)
            curve[-1]["gross_notional"] = 0.0
            curve[-1]["exposure"] = 0.0
            curve[-1]["positions"] = 0

        ledger_frame = pd.DataFrame(ledger, columns=(
            "timestamp", "event", "symbol", "strategy", "side", "quantity", "price",
            "notional", "gross_pnl", "fees", "slippage", "funding_pnl",
            "liquidation_pnl", "net_pnl", "equity_after", "reason", "leverage",
        ))
        trade_frame = pd.DataFrame(completed_trades, columns=(
            "symbol", "strategy", "side", "entry_time", "exit_time", "entry_price",
            "exit_price", "quantity", "gross_pnl", "fees", "slippage", "funding_pnl",
            "liquidation_pnl", "net_pnl", "return_on_margin_pct", "reason", "leverage",
        ))
        curve_frame = pd.DataFrame(curve, columns=(
            "timestamp", "equity", "realized_equity", "gross_notional", "exposure", "positions"
        ))
        result = SimulationResult(
            scenario=self.scenario,
            strategy_id=self.strategy_id,
            ledger=ledger_frame,
            trades=trade_frame,
            equity_curve=curve_frame,
            ending_equity=float(equity),
            ruined=bool(ruined or equity <= 0),
            liquidation_count=liquidation_count,
            metadata={
                "execution_timing": "closed-bar decision, next-bar open fill",
                "trigger_source": "mark-price high/low",
                "fill_source": "trade-price bar",
                "collision_policy": "stop before target; liquidation when protection cannot precede it",
                "funding_ordering": "exact-bar settlements precede open exits; interior settlements precede intrabar exits",
                "symbols": list(symbols),
            },
        )
        result.reconcile(tolerance=1e-7)
        return result

    @staticmethod
    def _funding_frame(frame: pd.DataFrame) -> pd.DataFrame:
        if frame is None or frame.empty:
            return pd.DataFrame(columns=("funding_rate",), index=pd.DatetimeIndex([], tz="UTC"))
        result = frame.copy()
        if not isinstance(result.index, pd.DatetimeIndex):
            column = "funding_time" if "funding_time" in result else "timestamp" if "timestamp" in result else None
            if column is None:
                raise SimulationError("funding needs funding_time or a DatetimeIndex")
            result.index = pd.to_datetime(result[column], utc=True)
        elif result.index.tz is None:
            result.index = result.index.tz_localize("UTC")
        else:
            result.index = result.index.tz_convert("UTC")
        if "funding_rate" not in result:
            raise SimulationError("funding frame needs funding_rate")
        if result.index.has_duplicates:
            raise SimulationError("funding timestamps must be unique")
        return result.sort_index()

    def _intrabar_action(
        self, position: Position, trade: pd.Series, mark: pd.Series
    ) -> tuple[str | None, float]:
        direction = position.direction
        mark_open = float(mark["open"])
        mark_high = float(mark["high"])
        mark_low = float(mark["low"])
        trade_open = float(trade["open"])
        liquidation_hit = (
            mark_low <= position.liquidation_price if direction > 0
            else mark_high >= position.liquidation_price
        )
        liquidation_gap = (
            mark_open <= position.liquidation_price if direction > 0
            else mark_open >= position.liquidation_price
        )
        stop_hit = False
        stop_gap = False
        if position.stop_price is not None:
            stop_hit = (
                mark_low <= position.stop_price if direction > 0
                else mark_high >= position.stop_price
            )
            stop_gap = (
                mark_open <= position.stop_price if direction > 0
                else mark_open >= position.stop_price
            )
        target_hit = False
        if position.target_price is not None:
            target_hit = (
                mark_high >= position.target_price if direction > 0
                else mark_low <= position.target_price
            )

        if liquidation_gap:
            fill = min(trade_open, position.liquidation_price) if direction > 0 else max(
                trade_open, position.liquidation_price
            )
            return "liquidation", fill
        if stop_gap and not (
            liquidation_hit and self.scenario.stop_delay_bars
        ):
            # A stop below the liquidation threshold cannot protect the position.
            protects = (
                position.stop_price > position.liquidation_price if direction > 0
                else position.stop_price < position.liquidation_price
            )
            if protects:
                fill = min(trade_open, position.stop_price) if direction > 0 else max(
                    trade_open, position.stop_price
                )
                return "stop", fill
        if liquidation_hit and (
            not stop_hit
            or self.scenario.stop_delay_bars > 0
            or (
                direction > 0 and position.stop_price <= position.liquidation_price
            )
            or (
                direction < 0 and position.stop_price >= position.liquidation_price
            )
        ):
            return "liquidation", position.liquidation_price
        if stop_hit:
            return "stop", float(position.stop_price)
        if liquidation_hit:
            return "liquidation", position.liquidation_price
        if target_hit:
            return "target", float(position.target_price)
        return None, 0.0

    @staticmethod
    def _append_curve(
        curve: list[dict[str, Any]],
        timestamp: pd.Timestamp,
        realized_equity: float,
        positions: Mapping[str, Position],
        trade_bars: Mapping[str, pd.DataFrame],
        bar_index: int,
    ) -> None:
        unrealized = 0.0
        gross_notional = 0.0
        for symbol, position in positions.items():
            price = float(trade_bars[symbol].iloc[bar_index]["close"])
            unrealized += position.unrealized(price)
            gross_notional += position.notional(price)
        marked_equity = realized_equity + unrealized
        curve.append(
            {
                "timestamp": timestamp,
                "equity": float(marked_equity),
                "realized_equity": float(realized_equity),
                "gross_notional": float(gross_notional),
                "exposure": float(gross_notional / marked_equity) if marked_equity > 0 else 0.0,
                "positions": len(positions),
            }
        )


def leverage_sensitivity(
    trade_bars: Mapping[str, pd.DataFrame],
    signals: Mapping[str, pd.DataFrame | pd.Series],
    mark_bars: Mapping[str, pd.DataFrame],
    funding: Mapping[str, pd.DataFrame],
    base_scenario: ExecutionScenario | None = None,
    strategy_id: str = "candidate",
) -> dict[int, SimulationResult]:
    """Run the same fixed rules at every configurable leverage from 1x to 10x."""

    base = base_scenario or ExecutionScenario()
    return {
        leverage: PortfolioSimulator(
            replace(base, name=f"{base.name}-{leverage}x", leverage=float(leverage)),
            strategy_id=strategy_id,
        ).run(trade_bars, signals, mark_bars, funding)
        for leverage in range(1, 11)
    }


def adverse_scenarios(base: ExecutionScenario | None = None) -> tuple[ExecutionScenario, ...]:
    base = base or ExecutionScenario()
    return (
        base,
        replace(
            base,
            name="double-cost",
            fee_rate=base.fee_rate * 2,
            slippage_bps=base.slippage_bps * 2,
        ),
        replace(
            base,
            name="delayed-stop",
            stop_delay_bars=max(1, base.stop_delay_bars),
            stop_delay_bps=max(20.0, base.stop_delay_bps),
        ),
    )
