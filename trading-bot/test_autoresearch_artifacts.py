import json
import tempfile
import unittest
from pathlib import Path

from autoresearch.artifacts import (
    ArtifactIntegrityError,
    ArtifactStore,
    ImmutableArtifactError,
)
from autoresearch.model import ExecutionScenario, ExperimentSpec, SourceKind


class AutoResearchArtifactTests(unittest.TestCase):
    def spec(self):
        return ExperimentSpec(
            experiment_id="EXP-001",
            hypothesis="A preregistered causal hypothesis.",
            strategy_id="buy_and_hold_equal_weight",
            parameters={},
            universe=("BTCUSDT",),
            timeframe="1h",
            feature_sources={"ohlcv": SourceKind.RECORDED},
            scenarios=(ExecutionScenario(),),
        )

    def test_registration_precedes_result_and_paths_are_immutable(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ArtifactStore(temporary, "run-001")
            store.initialize_run({"manifest": 1}, [self.spec().to_dict()], {"gate": 1})
            with self.assertRaises(ArtifactIntegrityError):
                store.write_experiment_results("EXP-001", {"profit": 1})
            store.register_experiment(self.spec())
            stored = json.loads(
                (store.experiments_dir / "EXP-001" / "registration.json").read_text(encoding="utf-8")
            )
            self.assertEqual(stored["spec_hash"], self.spec().spec_hash)
            self.assertFalse(stored["final_split_access"])
            store.write_experiment_results("EXP-001", {"profit": -1}, {"ledger": [{"pnl": -1}]})
            with self.assertRaises(ImmutableArtifactError):
                store.write_experiment_results("EXP-001", {"profit": 99})
            with self.assertRaises(ImmutableArtifactError):
                store.register_experiment(self.spec())

    def test_checksum_seal_detects_change_and_unsealed_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ArtifactStore(temporary, "run-001")
            store.initialize_run({"manifest": 1}, [], {"gate": 1})
            store.seal_checksums()
            self.assertTrue(store.verify_checksums())
            (store.run_dir / "manifest.json").write_text('{"changed": true}\n', encoding="utf-8")
            with self.assertRaises(ArtifactIntegrityError):
                store.verify_checksums()

    def test_state_is_atomic_and_run_bound(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ArtifactStore(temporary, "run-001")
            state = {
                "run_id": "run-001",
                "phase": "RESEARCH",
                "experiments_completed": 0,
                "loop_complete": False,
            }
            store.update_state(state)
            self.assertEqual(store.load_state()["phase"], "RESEARCH")
            state["run_id"] = "other"
            with self.assertRaises(ValueError):
                store.update_state(state)

    def test_artifact_path_cannot_escape_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ArtifactStore(temporary, "run-001")
            store.initialize_run({"manifest": 1}, [], {"gate": 1})
            with self.assertRaises(ValueError):
                store.immutable_json("../escape.json", {})


if __name__ == "__main__":
    unittest.main()
