import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from autoresearch.engine import PortfolioSimulator
from autoresearch.metrics import generate_metrics, write_metrics_artifacts
from autoresearch.model import ExecutionScenario
from autoresearch.reporting import render_metrics_file, verify_metrics_report


class AutoResearchMetricsTests(unittest.TestCase):
    def result(self, start_index=0):
        full_index = pd.date_range("2024-01-01", periods=75, freq="1D", tz="UTC")
        full_close = np.concatenate((np.linspace(100, 80, 31), np.linspace(80, 125, 44)))
        index = full_index[start_index:]
        close = full_close[start_index:]
        frame = pd.DataFrame(
            {
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
            },
            index=index,
        )
        signal = pd.DataFrame(
            {"target": np.ones(len(index)), "stop_pct": np.zeros(len(index)), "target_pct": np.zeros(len(index))},
            index=index,
        )
        funding = pd.DataFrame(
            {"funding_rate": [0.0001, -0.00005]},
            index=pd.DatetimeIndex([full_index[20], full_index[50]]),
        )
        funding = funding.loc[funding.index >= index[0]]
        return PortfolioSimulator(ExecutionScenario(), "metrics-synthetic").run(
            {"BTCUSDT": frame}, {"BTCUSDT": signal}, {"BTCUSDT": frame},
            {"BTCUSDT": funding},
        )

    def test_all_requested_metric_dimensions_are_generated(self):
        result = self.result()
        metrics = generate_metrics(
            result,
            baselines={"current_best": {"profit_usd": 5}, "buy_and_hold": {"profit_usd": 10}},
            start_date_results={
                "2024-01-01": self.result(0),
                "2024-01-20": self.result(19),
                "2024-02-07": self.result(37),
            },
        )
        expected_summary = {
            "starting_equity_usd", "ending_equity_usd", "profit_usd", "gross_pnl_usd",
            "fees_usd", "slippage_usd", "funding_pnl_usd", "liquidation_pnl_usd",
            "max_drawdown_pct", "max_drawdown_usd", "max_drawdown_duration_days",
            "average_exposure_pct", "trade_count", "wins", "losses", "win_rate_pct",
            "profit_factor", "sharpe", "calmar", "ruined", "liquidation_count",
        }
        self.assertTrue(expected_summary.issubset(metrics["summary"]))
        for dimension in (
            "daily", "monthly", "yearly", "per_symbol", "per_strategy",
            "trade_distribution", "start_date_cohorts", "losing_months", "baselines",
        ):
            self.assertIn(dimension, metrics)
        self.assertEqual(metrics["per_symbol"][0]["symbol"], "BTCUSDT")
        self.assertGreaterEqual(len(metrics["start_date_cohorts"]), 3)
        self.assertTrue(all(row["starting_equity_usd"] == 200 for row in metrics["start_date_cohorts"]))
        self.assertTrue(all(row["fresh_flat_account"] for row in metrics["start_date_cohorts"]))
        self.assertTrue(all("minimum_equity_usd" in row for row in metrics["start_date_cohorts"]))
        self.assertTrue(any(row["net_pnl_usd"] < 0 for row in metrics["monthly"]))
        self.assertTrue(metrics["losing_months"])
        self.assertAlmostEqual(metrics["summary"]["reconciliation_error_usd"], 0.0)

    def test_artifacts_and_report_are_derived_from_ledgers(self):
        result = self.result()
        metrics = generate_metrics(result)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = write_metrics_artifacts(root / "machine", metrics, result)
            report = root / "report.md"
            render_metrics_file(paths["metrics"], report, "Synthetic Validation")
            verify_metrics_report(paths["metrics"], report, "Synthetic Validation")
            text = report.read_text(encoding="utf-8")
            self.assertIn(str(metrics["summary"]["trade_count"]), text)
            report.write_text(text.replace("Synthetic Validation", "Edited"), encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_metrics_report(paths["metrics"], report, "Synthetic Validation")

    def test_period_net_pnl_reconciles_to_total_profit(self):
        metrics = generate_metrics(self.result())
        self.assertAlmostEqual(
            sum(row["net_pnl_usd"] for row in metrics["daily"]),
            metrics["summary"]["profit_usd"],
            places=7,
        )
        self.assertAlmostEqual(
            sum(row["net_pnl_usd"] for row in metrics["monthly"]),
            metrics["summary"]["profit_usd"],
            places=7,
        )


if __name__ == "__main__":
    unittest.main()
