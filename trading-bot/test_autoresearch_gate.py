import unittest

from autoresearch.cli import _blocking_stress_passed
from autoresearch.gate import RobustnessAudit, final_gate, validation_promotion
from autoresearch.model import GateVerdict


def metrics(profit, drawdown, ruined=False, liquidations=0):
    return {
        "summary": {
            "starting_equity_usd": 200.0,
            "ending_equity_usd": 200.0 + profit,
            "profit_usd": profit,
            "max_drawdown_pct": drawdown,
            "ruined": ruined,
            "liquidation_count": liquidations,
        }
    }


class AutoResearchGateTests(unittest.TestCase):
    def test_strict_pareto_candidate_is_approved(self):
        decision = final_gate(metrics(60, 10), metrics(40, 12), RobustnessAudit())
        self.assertEqual(decision.verdict, GateVerdict.APPROVED)
        self.assertIn("strict_final_pareto_improvement", decision.reasons)

    def test_higher_return_higher_drawdown_needs_risk_decision_when_unset(self):
        decision = final_gate(metrics(60, 20), metrics(40, 12), RobustnessAudit())
        self.assertEqual(decision.verdict, GateVerdict.NEEDS_RISK_DECISION)

    def test_reviewed_cap_can_resolve_tradeoff_below_46(self):
        decision = final_gate(
            metrics(60, 20), metrics(40, 12), RobustnessAudit(), max_drawdown_pct=25
        )
        self.assertEqual(decision.verdict, GateVerdict.APPROVED)

    def test_46pct_ruin_liquidation_and_failed_stress_are_rejected(self):
        cases = (
            (metrics(100, 46), RobustnessAudit()),
            (metrics(100, 10, ruined=True), RobustnessAudit()),
            (metrics(100, 10, liquidations=1), RobustnessAudit()),
            (metrics(100, 10), RobustnessAudit(cost_stress_passed=False)),
            (metrics(100, 10), RobustnessAudit(statistical_test_passed=False)),
            (metrics(100, 10), RobustnessAudit(no_lookahead=False)),
            (metrics(100, 10), RobustnessAudit(final_test_runs=2)),
        )
        for candidate, audit in cases:
            with self.subTest(candidate=candidate, audit=audit):
                self.assertEqual(
                    final_gate(candidate, metrics(40, 12), audit).verdict,
                    GateVerdict.REJECTED,
                )

    def test_blocking_stress_rejects_drawdown_and_near_ruin(self):
        safe = {
            "starting_equity_usd": 200,
            "minimum_equity_usd": 150,
            "profit_usd": 10,
            "max_drawdown_pct": 20,
            "near_ruin": False,
            "ruined": False,
            "liquidation_count": 0,
        }
        self.assertTrue(_blocking_stress_passed(safe, require_profit=True))
        self.assertFalse(_blocking_stress_passed({**safe, "max_drawdown_pct": 46}))
        self.assertFalse(
            _blocking_stress_passed(
                {**safe, "minimum_equity_usd": 40, "near_ruin": True}
            )
        )
        self.assertFalse(_blocking_stress_passed({**safe, "liquidation_count": 1}))

    def test_no_candidate_is_explicit(self):
        decision = final_gate(None, metrics(40, 12), RobustnessAudit())
        self.assertEqual(decision.verdict, GateVerdict.NO_CANDIDATE)

    def test_validation_retains_only_genuine_pareto_improvement(self):
        promoted = validation_promotion(metrics(50, 10), metrics(40, 12), RobustnessAudit())
        tradeoff = validation_promotion(metrics(50, 13), metrics(40, 12), RobustnessAudit())
        weak = validation_promotion(metrics(39, 8), metrics(40, 12), RobustnessAudit())
        self.assertTrue(promoted.promoted)
        self.assertFalse(tradeoff.promoted)
        self.assertFalse(weak.promoted)


if __name__ == "__main__":
    unittest.main()
