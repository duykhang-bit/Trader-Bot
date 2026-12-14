import unittest

import numpy as np
import pandas as pd

from autoresearch.engine import PortfolioSimulator, leverage_sensitivity
from autoresearch.model import ExecutionScenario
from autoresearch.strategies import compile_strategy, current_best_spec
import strategy_lab as legacy_strategy_lab


def bars(rows, start="2024-01-01"):
    index = pd.date_range(start, periods=len(rows), freq="1h", tz="UTC")
    return pd.DataFrame(rows, index=index, columns=("open", "high", "low", "close"))


def signals(index, targets, stop=0.0, target=0.0):
    return pd.DataFrame(
        {"target": targets, "stop_pct": [stop] * len(index), "target_pct": [target] * len(index)},
        index=index,
    )


def empty_funding():
    return pd.DataFrame(columns=("funding_rate",), index=pd.DatetimeIndex([], tz="UTC"))


class AutoResearchEngineTests(unittest.TestCase):
    def test_current_best_compiler_matches_repository_baseline_exactly(self):
        index = pd.date_range("2024-01-01", periods=260, freq="4h", tz="UTC")
        close = 100 + np.linspace(0, 40, len(index)) + np.sin(np.arange(len(index)) / 4) * 5
        frame = pd.DataFrame(
            {
                "open": close - 0.5,
                "high": close + 2,
                "low": close - 2,
                "close": close,
                "volume": np.full(len(index), 10.0),
            },
            index=index,
        )
        frames = {symbol: frame.copy() for symbol in current_best_spec().universe}
        actual = compile_strategy(current_best_spec()).targets(frames)["ETHUSDT"]["target"].to_numpy()
        raw = np.column_stack(
            (
                index.view("int64") / 1_000_000,
                frame["open"], frame["high"], frame["low"], frame["close"], frame["volume"],
            )
        )
        expected = legacy_strategy_lab.strat_ema_adx_btc(
            raw,
            btc=raw,
            fast=20,
            slow=100,
            adx_min=20,
            btc_ma=200,
        )
        np.testing.assert_array_equal(actual, expected)

    def run_one(self, frame, target_values, scenario=None, stop=0.0, target=0.0, mark=None, funding=None):
        return PortfolioSimulator(scenario or ExecutionScenario(), "synthetic").run(
            {"BTCUSDT": frame},
            {"BTCUSDT": signals(frame.index, target_values, stop, target)},
            {"BTCUSDT": mark if mark is not None else frame},
            {"BTCUSDT": funding if funding is not None else empty_funding()},
        )

    def test_continuous_target_rebalances_only_the_weight_delta(self):
        frame = bars([
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 101, 99, 100),
        ])
        result = self.run_one(frame, [0.5, 0.75, 0.75, 0, 0])
        increases = result.ledger[result.ledger["event"] == "rebalance_increase"]
        self.assertEqual(len(increases), 1)
        entry_quantity = result.ledger[result.ledger["event"] == "entry"].iloc[0]["quantity"]
        self.assertAlmostEqual(increases.iloc[0]["quantity"], entry_quantity * 0.5)
        result.reconcile()

    def test_closed_bar_signal_fills_at_next_bar_open(self):
        frame = bars([
            (100, 101, 99, 100),
            (110, 112, 109, 111),
            (111, 113, 110, 112),
        ])
        result = self.run_one(frame, [1, 1, 0])
        entry = result.ledger[result.ledger["event"] == "entry"].iloc[0]
        self.assertEqual(entry["timestamp"], frame.index[1])
        self.assertEqual(entry["price"], 110)
        result.reconcile()

    def test_same_bar_stop_target_collision_uses_stop_first(self):
        frame = bars([
            (100, 101, 99, 100),
            (100, 120, 80, 100),
            (100, 101, 99, 100),
        ])
        result = self.run_one(frame, [1, 1, 0], stop=0.05, target=0.10)
        exit_row = result.ledger[result.ledger["event"] == "exit"].iloc[0]
        self.assertEqual(exit_row["reason"], "stop")
        self.assertEqual(exit_row["price"], 95)
        self.assertLess(result.trades.iloc[0]["net_pnl"], 0)

    def test_gap_through_stop_uses_adverse_open(self):
        frame = bars([
            (100, 101, 99, 100),
            (100, 102, 99, 101),
            (80, 82, 75, 80),
            (80, 81, 79, 80),
        ])
        result = self.run_one(frame, [1, 1, 1, 0], stop=0.05)
        stop_exit = result.ledger[result.ledger["reason"] == "stop"].iloc[0]
        self.assertEqual(stop_exit["price"], 80)

    def test_delayed_stop_can_be_liquidated_on_mark_price(self):
        trade = bars([
            (100, 101, 99, 100),
            (100, 102, 99, 100),
            (100, 101, 80, 85),
            (85, 86, 84, 85),
        ])
        mark = trade.copy()
        scenario = ExecutionScenario(leverage=10, stop_delay_bars=1, stop_delay_bps=20)
        result = self.run_one(trade, [1, 1, 1, 0], scenario=scenario, stop=0.05, mark=mark)
        self.assertEqual(result.liquidation_count, 1)
        self.assertIn("mark_price_liquidation", set(result.ledger["reason"]))
        result.reconcile()

    def test_mark_open_liquidation_precedes_delayed_stop_and_signal_exit(self):
        scenario = ExecutionScenario(leverage=10, stop_delay_bars=1, stop_delay_bps=20)
        cases = {
            "due_delayed_stop": (
                bars([
                    (100, 101, 99, 100),
                    (100, 102, 99, 100),
                    (100, 101, 94, 95),
                    (80, 82, 75, 80),
                    (80, 81, 79, 80),
                ]),
                [1, 1, 1, 1, 0],
            ),
            "flat_signal": (
                bars([
                    (100, 101, 99, 100),
                    (100, 102, 99, 100),
                    (80, 82, 75, 80),
                    (80, 81, 79, 80),
                ]),
                [1, 0, 0, 0],
            ),
        }
        for name, (frame, targets) in cases.items():
            with self.subTest(name=name):
                result = self.run_one(
                    frame, targets, scenario=scenario, stop=0.05, mark=frame
                )
                liquidation = result.ledger[
                    result.ledger["reason"] == "mark_price_liquidation"
                ]
                self.assertEqual(result.liquidation_count, 1)
                self.assertEqual(len(liquidation), 1)
                row = liquidation.iloc[0]
                self.assertEqual(row["event"], "liquidation")
                self.assertAlmostEqual(
                    row["liquidation_pnl"],
                    -abs(row["quantity"] * row["price"])
                    * scenario.liquidation_fee_rate,
                )
                self.assertNotIn(
                    "delayed_stop", set(result.ledger["reason"])
                )
                self.assertNotIn(
                    "signal_change", set(result.ledger["reason"])
                )
                result.reconcile()

    def test_actual_funding_fees_and_slippage_reconcile(self):
        frame = bars([
            (100, 101, 99, 100),
            (100, 102, 99, 101),
            (101, 103, 100, 102),
            (102, 104, 101, 103),
        ])
        funding = pd.DataFrame(
            {"funding_rate": [0.001]}, index=pd.DatetimeIndex([frame.index[2]])
        )
        scenario = ExecutionScenario(fee_rate=0.001, slippage_bps=5)
        result = self.run_one(frame, [1, 1, 0, 0], scenario=scenario, funding=funding)
        self.assertLess(result.ledger["fees"].sum(), 0)
        self.assertLess(result.ledger["slippage"].sum(), 0)
        self.assertLess(result.ledger["funding_pnl"].sum(), 0)
        funding_event = result.ledger[result.ledger["event"] == "funding"].iloc[0]
        self.assertEqual(funding_event["price"], frame.loc[frame.index[2], "open"])
        self.assertAlmostEqual(result.reconcile(), 0.0)

    def test_funding_books_before_same_bar_stop(self):
        frame = bars([
            (100, 101, 99, 100),
            (100, 102, 99, 101),
            (101, 102, 90, 95),
            (95, 96, 94, 95),
        ])
        funding = pd.DataFrame(
            {"funding_rate": [0.001]}, index=pd.DatetimeIndex([frame.index[2]])
        )
        result = self.run_one(frame, [1, 1, 1, 0], stop=0.05, funding=funding)
        events = result.ledger.reset_index(drop=True)
        funding_index = events.index[events["event"] == "funding"][0]
        stop_index = events.index[events["reason"] == "stop"][0]
        self.assertLess(funding_index, stop_index)
        self.assertLess(events.loc[funding_index, "funding_pnl"], 0)
        self.assertLess(result.trades.iloc[0]["funding_pnl"], 0)
        result.reconcile()

    def test_leverage_sensitivity_covers_one_through_ten(self):
        frame = bars([
            (100, 101, 99, 100),
            (100, 102, 99, 101),
            (101, 103, 100, 102),
            (102, 104, 101, 103),
        ])
        signal = signals(frame.index, [1, 1, 0, 0])
        results = leverage_sensitivity(
            {"BTCUSDT": frame}, {"BTCUSDT": signal}, {"BTCUSDT": frame},
            {"BTCUSDT": empty_funding()},
        )
        self.assertEqual(set(results), set(range(1, 11)))
        for leverage, result in results.items():
            self.assertEqual(result.scenario.initial_equity, 200)
            self.assertEqual(result.scenario.leverage, leverage)
            result.reconcile()

    def test_missing_bar_forces_outage_flatten_with_adverse_cost(self):
        frame = bars([
            (100, 101, 99, 100),
            (100, 102, 99, 101),
            (np.nan, np.nan, np.nan, np.nan),
            (90, 91, 89, 90),
        ])
        scenario = ExecutionScenario(stop_delay_bps=25)
        result = self.run_one(frame, [1, 1, 1, 0], scenario=scenario)
        outage = result.ledger[result.ledger["reason"] == "failed_stop_outage"]
        self.assertEqual(len(outage), 1)
        self.assertLess(outage.iloc[0]["slippage"], 0)


if __name__ == "__main__":
    unittest.main()
