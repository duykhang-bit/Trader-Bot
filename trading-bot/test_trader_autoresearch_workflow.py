import json
import unittest
from pathlib import Path

from autoresearch.cli import build_parser


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".kiro" / "workflows" / "trader-autoresearch.workflow.json"


class TraderAutoResearchWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))

    def test_required_inputs_and_single_bounded_repeat(self):
        self.assertEqual(
            set(self.workflow["inputs"]),
            {"worktree", "artifact_root", "run_id", "data_cutoff", "experiment_budget", "max_drawdown_pct"},
        )
        repeats = [step for step in self.workflow["steps"] if step["type"] == "repeat"]
        self.assertEqual(len(repeats), 1)
        repeat = repeats[0]
        self.assertEqual(repeat["id"], "one-experiment-at-a-time")
        self.assertEqual(repeat["maxIterations"], 5)
        self.assertEqual(repeat["onMaxIterations"], "pause")
        self.assertEqual(repeat["stopCondition"]["fileCheck"]["jsonPath"], "loop_complete")
        self.assertIs(repeat["stopCondition"]["fileCheck"]["value"], True)

    def test_experiment_and_review_are_sequential_and_independent(self):
        repeat = next(step for step in self.workflow["steps"] if step["type"] == "repeat")
        self.assertEqual(
            [step["id"] for step in repeat["steps"]],
            ["research-one", "independent-experiment-review"],
        )
        self.assertNotEqual(repeat["steps"][0]["agent"], repeat["steps"][1]["agent"])
        final = next(step for step in self.workflow["steps"] if step["id"] == "independent-final-gate")
        self.assertEqual(final["agent"], "wf-code-reviewer")
        self.assertIn("exactly once", final["prompt"])
        self.assertIn("final-read-receipt", final["prompt"])

    def test_artifacts_and_normal_stop_policy_are_explicit(self):
        text = json.dumps(self.workflow)
        for required in (
            "manifest.json", "hypotheses.json", "research-state.json", "risk-gate.json",
            "data-provenance.md", "benchmark-report.md", "validation-report.md",
            "risk-pareto-report.md", "budget_exhausted", "queue_exhausted", "INVALID_DATA",
        ):
            self.assertIn(required, text)

    def test_workflow_forbids_live_and_repository_integration_actions(self):
        prompts = "\n".join(
            step.get("prompt", "")
            for step in self.workflow["steps"]
            if step["type"] == "step"
        )
        repeat = next(step for step in self.workflow["steps"] if step["type"] == "repeat")
        prompts += "\n" + "\n".join(step["prompt"] for step in repeat["steps"])
        lowered = prompts.lower()
        for phrase in ("no secrets", "never start bot.py", "live trading", "real", "no merge", "push"):
            self.assertIn(phrase, lowered)
        self.assertIn("do not implement AutoPilot here", prompts)

    def test_cli_exposes_every_workflow_command(self):
        parser = build_parser()
        for command in ("prepare", "benchmark", "experiment", "review", "finalize", "render", "verify", "replay"):
            arguments = [command, "--artifact-root", "C:\\artifacts", "--run-id", "run-001"]
            if command == "prepare":
                arguments.extend(("--data-cutoff", "2024-12-31"))
            parsed = parser.parse_args(arguments)
            self.assertEqual(parsed.command, command)
            self.assertTrue(callable(parsed.func))

    def test_renderer_and_offline_replay_are_required(self):
        render = next(step for step in self.workflow["steps"] if step["id"] == "render-and-verify")
        self.assertIn("autoresearch.cli render", render["prompt"])
        self.assertIn("autoresearch.cli verify", render["prompt"])
        self.assertIn("autoresearch.cli replay", render["prompt"])
        self.assertIn("--offline", render["prompt"])
        self.assertIn("without opening any final-test cache file again", render["prompt"])
        final = next(step for step in self.workflow["steps"] if step["id"] == "independent-final-gate")
        self.assertIn("terminal-manifest.json", final["prompt"])
        self.assertIn("fresh-flat-account $200", final["prompt"])
        self.assertIn("recorded failed-stop flatten", final["prompt"])


if __name__ == "__main__":
    unittest.main()
