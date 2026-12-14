import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

import autoresearch.cli as cli
from autoresearch.artifacts import (
    ArtifactIntegrityError,
    ArtifactStore,
    hash_payload,
    sha256_file,
    write_json_create_once,
)
from autoresearch.gate import validation_promotion
from autoresearch.model import ExecutionScenario, ExperimentSpec, SourceKind, SplitName
from autoresearch.strategies import CURRENT_BEST_UNIVERSE


class AutoResearchCliIntegrationTests(unittest.TestCase):
    def test_champion_is_derived_from_ordered_reviews_not_mutable_state(self):
        spec = ExperimentSpec(
            experiment_id="EXP-001",
            hypothesis="A preregistered validation improvement.",
            strategy_id="buy_and_hold_equal_weight",
            parameters={},
            universe=("BTCUSDT",),
            timeframe="1h",
            feature_sources={"ohlcv": SourceKind.RECORDED},
            scenarios=(ExecutionScenario(),),
        )
        hypothesis = spec.to_dict()
        hypothesis.update({"queue_order": 1, "spec_hash": spec.spec_hash})
        baseline = {
            "summary": {
                "profit_usd": 1.0,
                "max_drawdown_pct": 10.0,
                "ruined": False,
                "liquidation_count": 0,
            }
        }
        candidate = {
            "summary": {
                "profit_usd": 10.0,
                "max_drawdown_pct": 5.0,
                "ruined": False,
                "liquidation_count": 0,
            }
        }
        healthy = {
            "starting_equity_usd": 200.0,
            "minimum_equity_usd": 190.0,
            "profit_usd": 2.0,
            "max_drawdown_pct": 5.0,
            "near_ruin": False,
            "ruined": False,
            "liquidation_count": 0,
        }
        result = {
            "experiment_id": spec.experiment_id,
            "spec_hash": spec.spec_hash,
            "validation": candidate,
            "validation_stress": [
                {**healthy, "scenario": "double-cost"},
                {**healthy, "scenario": "delayed-stop"},
                {
                    **healthy,
                    "scenario": "synchronized-outage",
                    "exercised": True,
                    "failed_stop_outage_events": 1,
                },
            ],
            "final_test_accessed": False,
        }
        with tempfile.TemporaryDirectory() as temporary:
            store = ArtifactStore(temporary, "ordered-review")
            store.initialize_run(
                {"run_id": "ordered-review", "experiment_budget": 1},
                [hypothesis],
                {},
            )
            benchmark = store.run_dir / "benchmark" / "current-best" / "validation"
            benchmark.mkdir(parents=True)
            write_json_create_once(benchmark / "metrics.json", baseline)
            store.register_experiment(spec)
            store.write_experiment_results(spec.experiment_id, result)
            result_path = store.experiments_dir / spec.experiment_id / "result" / "metrics.json"
            stored_result = json.loads(result_path.read_text(encoding="utf-8"))
            decision = validation_promotion(
                stored_result["validation"],
                baseline,
                cli._validation_review_audit(stored_result),
            )
            write_json_create_once(
                store.experiments_dir / spec.experiment_id / "review.json",
                {
                    **decision.to_dict(),
                    "spec_hash": spec.spec_hash,
                    "metrics_sha256": sha256_file(result_path),
                    "reviewer_role": "independent_experiment_reviewer",
                },
            )
            forged_state = {
                "run_id": "ordered-review",
                "phase": "READY_FOR_FINAL",
                "experiment_budget": 1,
                "experiments_completed": 1,
                "pending_experiments": [],
                "review_pending": None,
                "validation_champion": "FORGED",
                "loop_complete": True,
            }
            chain = cli._derive_review_chain(store)
            self.assertEqual(chain["champion_id"], spec.experiment_id)
            with self.assertRaisesRegex(
                ArtifactIntegrityError, "validation_champion"
            ):
                cli._reconcile_review_state(
                    forged_state, chain, require_terminal=True
                )

    def test_offline_valid_data_run_replays_without_final_cache_access(self):
        start = "2024-01-01"
        cutoff = "2024-06-30"
        index = pd.date_range(
            f"{start}T00:00:00Z", f"{cutoff}T23:00:00Z", freq="1h"
        )
        trend = np.linspace(100.0, 180.0, len(index))
        close = trend + np.sin(np.arange(len(index)) / 12.0) * 0.2
        bars = pd.DataFrame(
            {
                "open_time": index,
                "open": close - 0.03,
                "high": close + 0.25,
                "low": close - 0.25,
                "close": close,
                "volume": np.full(len(index), 100.0),
                "close_time": index + pd.Timedelta(minutes=59, seconds=59),
                "quote_volume": close * 100.0,
                "trade_count": np.full(len(index), 100),
                "taker_buy_base": np.full(len(index), 55.0),
                "taker_buy_quote": close * 55.0,
                "ignore": np.zeros(len(index)),
            },
            index=index,
        )
        funding_base = index[::8]
        funding_index = pd.DatetimeIndex(
            [
                timestamp
                + (pd.Timedelta(milliseconds=8) if offset % 2 else pd.Timedelta(0))
                for offset, timestamp in enumerate(funding_base)
            ]
        )
        funding = pd.DataFrame(
            {
                "funding_time": funding_index,
                "funding_rate": np.full(len(funding_index), 0.00005),
                "funding_interval_hours": np.full(len(funding_index), 8),
            },
            index=funding_index,
        )

        def synthetic_months(client, symbol, dataset, interval, months, offline, optional=False):
            if dataset == "fundingRate":
                return funding.copy()
            return bars.copy()

        candidate = ExperimentSpec(
            experiment_id="EXP-001",
            hypothesis="Synthetic causal CTA integration candidate.",
            strategy_id="cta_vol_target",
            parameters={
                "lookbacks": [20, 40, 60],
                "vol_window": 20,
                "vol_target": 0.4,
                "long_only": True,
                "stop_pct": 0.08,
            },
            universe=CURRENT_BEST_UNIVERSE[:2],
            timeframe="1h",
            feature_sources={"ohlcv": SourceKind.RECORDED},
            scenarios=(ExecutionScenario(fee_rate=0.0, slippage_bps=0.0),),
        )
        hypothesis = candidate.to_dict()
        hypothesis.update({"queue_order": 1, "spec_hash": candidate.spec_hash})

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "artifacts"
            cache = Path(temporary) / "cache"
            prepare = Namespace(
                artifact_root=str(root),
                run_id="synthetic-valid",
                data_cutoff=cutoff,
                experiment_budget=1,
                max_drawdown_pct="unset",
                cache_dir=str(cache),
                start_date=start,
                offline=True,
                include_metrics=False,
            )
            common = Namespace(
                artifact_root=str(root),
                run_id="synthetic-valid",
                experiment_id=None,
                offline=True,
                assert_no_runtime_candidate=False,
            )
            with (
                patch("autoresearch.cli._load_months", side_effect=synthetic_months),
                patch("autoresearch.cli._default_hypotheses", return_value=[hypothesis]),
            ):
                self.assertEqual(cli.command_prepare(prepare), 0)
            self.assertEqual(cli.command_benchmark(common), 0)
            self.assertEqual(cli.command_experiment(common), 0)
            self.assertEqual(cli.command_review(common), 0)
            self.assertEqual(cli.command_finalize(common), 0)
            self.assertEqual(cli.command_render(common), 0)
            self.assertEqual(cli.command_verify(common), 0)
            gate = json.loads((root / "risk-gate.json").read_text(encoding="utf-8"))
            self.assertEqual(gate["verdict"], "APPROVED")
            self.assertTrue((root / "accepted-candidate.json").is_file())

            original_load = cli._load_splits
            requested_splits = []

            def recording_load(manifest, splits):
                values = tuple(splits)
                requested_splits.append(values)
                return original_load(manifest, values)

            with patch("autoresearch.cli._load_splits", side_effect=recording_load):
                self.assertEqual(cli.command_replay(common), 0)
            self.assertTrue(requested_splits)
            self.assertTrue(
                all(SplitName.FINAL_TEST not in splits for splits in requested_splits)
            )

            run = root / "runs" / "synthetic-valid"
            terminal = json.loads(
                (run / "terminal-manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(terminal["run_id"], "synthetic-valid")
            self.assertTrue((run / terminal["risk_gate_path"]).is_file())
            self.assertEqual(
                (root / "risk-gate.json").read_bytes(),
                (run / terminal["risk_gate_path"]).read_bytes(),
            )
            manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["coverage_boundaries"]["requested_start"],
                manifest["coverage_boundaries"]["locked_common_start"],
            )
            self.assertEqual(
                manifest["coverage_boundaries"]["requested_last_open"],
                manifest["coverage_boundaries"]["locked_common_end"],
            )

            rewritten = json.loads((root / "risk-gate.json").read_text(encoding="utf-8"))
            rewritten["verdict"] = "APPROVED"
            (root / "risk-gate.json").write_text(
                json.dumps(rewritten, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            forged = {"spec_hash": "forged", "gate": rewritten}
            forged["handoff_hash"] = hash_payload(forged)
            (root / "accepted-candidate.json").write_text(
                json.dumps(forged, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            with self.assertRaises(ArtifactIntegrityError):
                cli.command_verify(common)


if __name__ == "__main__":
    unittest.main()
