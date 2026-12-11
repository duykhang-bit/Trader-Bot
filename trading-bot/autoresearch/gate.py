"""Validation promotion and strict independent final risk/robustness gate."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .artifacts import hash_payload
from .model import ExperimentSpec, GateVerdict, ensure_finite


REJECTED_DRAWDOWN_PCT = 46.0


@dataclass(frozen=True)
class RobustnessAudit:
    no_lookahead: bool = True
    chronological_split: bool = True
    final_test_runs: int = 1
    hypothesis_preregistered: bool = True
    immutable_artifacts: bool = True
    cost_stress_passed: bool = True
    delayed_stop_stress_passed: bool = True
    outage_stress_passed: bool = True
    parameter_neighborhood_passed: bool = True
    multiple_start_dates_passed: bool = True
    statistical_test_passed: bool = True
    leave_one_symbol_out_passed: bool = True
    data_coverage_passed: bool = True
    notes: tuple[str, ...] = ()

    def failures(self, include_final_test: bool = True) -> list[str]:
        checks = {
            "lookahead_or_future_leakage": self.no_lookahead,
            "non_chronological_split": self.chronological_split,
            "hypothesis_not_preregistered": self.hypothesis_preregistered,
            "mutable_or_unbound_artifacts": self.immutable_artifacts,
            "cost_stress_failed": self.cost_stress_passed,
            "delayed_stop_stress_failed": self.delayed_stop_stress_passed,
            "outage_stress_failed": self.outage_stress_passed,
            "parameter_neighborhood_failed": self.parameter_neighborhood_passed,
            "multiple_start_dates_failed": self.multiple_start_dates_passed,
            "statistical_test_failed": self.statistical_test_passed,
            "leave_one_symbol_out_failed": self.leave_one_symbol_out_passed,
            "data_coverage_failed": self.data_coverage_passed,
        }
        failures = [name for name, passed in checks.items() if not passed]
        if include_final_test and self.final_test_runs != 1:
            failures.append("final_test_must_run_exactly_once")
        return failures

    def to_dict(self) -> dict[str, Any]:
        return {
            "no_lookahead": self.no_lookahead,
            "chronological_split": self.chronological_split,
            "final_test_runs": self.final_test_runs,
            "hypothesis_preregistered": self.hypothesis_preregistered,
            "immutable_artifacts": self.immutable_artifacts,
            "cost_stress_passed": self.cost_stress_passed,
            "delayed_stop_stress_passed": self.delayed_stop_stress_passed,
            "outage_stress_passed": self.outage_stress_passed,
            "parameter_neighborhood_passed": self.parameter_neighborhood_passed,
            "multiple_start_dates_passed": self.multiple_start_dates_passed,
            "statistical_test_passed": self.statistical_test_passed,
            "leave_one_symbol_out_passed": self.leave_one_symbol_out_passed,
            "data_coverage_passed": self.data_coverage_passed,
            "notes": list(self.notes),
            "failures": self.failures(),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "RobustnessAudit":
        if value is None:
            return cls()
        allowed = {
            "no_lookahead", "chronological_split", "final_test_runs",
            "hypothesis_preregistered", "immutable_artifacts", "cost_stress_passed",
            "delayed_stop_stress_passed", "outage_stress_passed",
            "parameter_neighborhood_passed", "multiple_start_dates_passed",
            "statistical_test_passed", "leave_one_symbol_out_passed", "data_coverage_passed", "notes",
        }
        values = {key: item for key, item in value.items() if key in allowed}
        if "notes" in values:
            values["notes"] = tuple(values["notes"])
        return cls(**values)


@dataclass(frozen=True)
class GateDecision:
    verdict: GateVerdict
    reasons: tuple[str, ...]
    candidate_profit_usd: float | None
    candidate_drawdown_pct: float | None
    baseline_profit_usd: float | None
    baseline_drawdown_pct: float | None
    max_drawdown_pct: float | None
    robustness: RobustnessAudit
    candidate_metrics_hash: str | None = None
    baseline_metrics_hash: str | None = None

    @property
    def approved(self) -> bool:
        return self.verdict is GateVerdict.APPROVED

    def to_dict(self) -> dict[str, Any]:
        value = {
            "schema_version": 1,
            "verdict": self.verdict.value,
            "reasons": list(self.reasons),
            "candidate_profit_usd": self.candidate_profit_usd,
            "candidate_drawdown_pct": self.candidate_drawdown_pct,
            "baseline_profit_usd": self.baseline_profit_usd,
            "baseline_drawdown_pct": self.baseline_drawdown_pct,
            "max_drawdown_pct": self.max_drawdown_pct,
            "robustness": self.robustness.to_dict(),
            "candidate_metrics_hash": self.candidate_metrics_hash,
            "baseline_metrics_hash": self.baseline_metrics_hash,
        }
        ensure_finite(value)
        return value


@dataclass(frozen=True)
class ValidationDecision:
    promoted: bool
    reasons: tuple[str, ...]
    candidate_profit_usd: float
    champion_profit_usd: float
    candidate_drawdown_pct: float
    champion_drawdown_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "promoted": self.promoted,
            "reasons": list(self.reasons),
            "candidate_profit_usd": self.candidate_profit_usd,
            "champion_profit_usd": self.champion_profit_usd,
            "candidate_drawdown_pct": self.candidate_drawdown_pct,
            "champion_drawdown_pct": self.champion_drawdown_pct,
        }


def _summary(metrics: Mapping[str, Any]) -> Mapping[str, Any]:
    value = metrics.get("summary", metrics)
    if not isinstance(value, Mapping):
        raise ValueError("metrics summary is malformed")
    required = {"profit_usd", "max_drawdown_pct", "ruined", "liquidation_count"}
    missing = required.difference(value)
    if missing:
        raise ValueError(f"metrics summary is missing: {', '.join(sorted(missing))}")
    return value


def validation_promotion(
    candidate_metrics: Mapping[str, Any],
    champion_metrics: Mapping[str, Any],
    audit: RobustnessAudit | Mapping[str, Any] | None = None,
) -> ValidationDecision:
    """Retain only a genuine validation Pareto improvement, never final-test output."""

    candidate = _summary(candidate_metrics)
    champion = _summary(champion_metrics)
    robustness = audit if isinstance(audit, RobustnessAudit) else RobustnessAudit.from_mapping(audit)
    reasons: list[str] = []
    validation_failures = robustness.failures(include_final_test=False)
    if validation_failures:
        reasons.extend(validation_failures)
    if bool(candidate["ruined"]) or int(candidate["liquidation_count"]) > 0:
        reasons.append("candidate_ruin_or_liquidation")
    if float(candidate["max_drawdown_pct"]) >= REJECTED_DRAWDOWN_PCT:
        reasons.append("candidate_reaches_rejected_46pct_drawdown")
    if float(candidate["profit_usd"]) <= float(champion["profit_usd"]):
        reasons.append("candidate_does_not_improve_validation_profit")
    if float(candidate["max_drawdown_pct"]) > float(champion["max_drawdown_pct"]):
        reasons.append("candidate_validation_drawdown_is_worse")
    return ValidationDecision(
        promoted=not reasons,
        reasons=tuple(reasons or ("strict_validation_pareto_improvement",)),
        candidate_profit_usd=float(candidate["profit_usd"]),
        champion_profit_usd=float(champion["profit_usd"]),
        candidate_drawdown_pct=float(candidate["max_drawdown_pct"]),
        champion_drawdown_pct=float(champion["max_drawdown_pct"]),
    )


def final_gate(
    candidate_metrics: Mapping[str, Any] | None,
    baseline_metrics: Mapping[str, Any],
    audit: RobustnessAudit | Mapping[str, Any] | None = None,
    max_drawdown_pct: float | None = None,
) -> GateDecision:
    """Apply the one-time final gate without hiding the unresolved risk choice."""

    baseline = _summary(baseline_metrics)
    robustness = audit if isinstance(audit, RobustnessAudit) else RobustnessAudit.from_mapping(audit)
    baseline_hash = hash_payload(baseline_metrics)
    if candidate_metrics is None:
        return GateDecision(
            GateVerdict.NO_CANDIDATE,
            ("no_validation_champion",),
            None,
            None,
            float(baseline["profit_usd"]),
            float(baseline["max_drawdown_pct"]),
            max_drawdown_pct,
            robustness,
            baseline_metrics_hash=baseline_hash,
        )
    candidate = _summary(candidate_metrics)
    candidate_profit = float(candidate["profit_usd"])
    candidate_drawdown = float(candidate["max_drawdown_pct"])
    baseline_profit = float(baseline["profit_usd"])
    baseline_drawdown = float(baseline["max_drawdown_pct"])
    candidate_hash = hash_payload(candidate_metrics)
    reasons: list[str] = []

    failures = robustness.failures()
    reasons.extend(failures)
    if bool(candidate["ruined"]):
        reasons.append("candidate_ruined_account")
    if int(candidate["liquidation_count"]) > 0:
        reasons.append("candidate_has_liquidation")
    if bool(candidate.get("near_ruin", False)):
        reasons.append("candidate_flagged_near_ruin")
    minimum_equity = candidate.get("minimum_equity_usd")
    starting_equity = candidate.get("starting_equity_usd", 200.0)
    if minimum_equity is not None and float(minimum_equity) <= float(starting_equity) * 0.2:
        reasons.append("candidate_equity_fell_below_20pct_of_start")
    if candidate_drawdown >= REJECTED_DRAWDOWN_PCT:
        reasons.append("candidate_reaches_rejected_46pct_drawdown")
    if max_drawdown_pct is not None:
        if not 0 < float(max_drawdown_pct) < REJECTED_DRAWDOWN_PCT:
            raise ValueError("max_drawdown_pct must be positive and below 46")
        if candidate_drawdown > float(max_drawdown_pct):
            reasons.append("candidate_exceeds_user_drawdown_cap")
    if candidate_profit <= baseline_profit:
        reasons.append("candidate_final_profit_does_not_beat_current_best")

    if reasons:
        verdict = GateVerdict.REJECTED
    elif candidate_drawdown > baseline_drawdown and max_drawdown_pct is None:
        verdict = GateVerdict.NEEDS_RISK_DECISION
        reasons.append("higher_profit_requires_higher_drawdown_and_no_user_cap_is_set")
    else:
        verdict = GateVerdict.APPROVED
        if candidate_drawdown <= baseline_drawdown:
            reasons.append("strict_final_pareto_improvement")
        else:
            reasons.append("higher_profit_within_reviewed_user_drawdown_cap")

    return GateDecision(
        verdict=verdict,
        reasons=tuple(reasons),
        candidate_profit_usd=candidate_profit,
        candidate_drawdown_pct=candidate_drawdown,
        baseline_profit_usd=baseline_profit,
        baseline_drawdown_pct=baseline_drawdown,
        max_drawdown_pct=float(max_drawdown_pct) if max_drawdown_pct is not None else None,
        robustness=robustness,
        candidate_metrics_hash=candidate_hash,
        baseline_metrics_hash=baseline_hash,
    )


def build_accepted_handoff(
    spec: ExperimentSpec,
    decision: GateDecision,
    validation_artifact_hashes: Mapping[str, str],
    final_artifact_hashes: Mapping[str, str],
    approved_leverage: float,
) -> dict[str, Any]:
    """Bind an approved exact rule set to reviewed evidence for FEAT-003."""

    if not decision.approved:
        raise ValueError("an accepted handoff may only be built for APPROVED")
    if not 1 <= approved_leverage <= 10:
        raise ValueError("approved leverage must be between 1x and 10x")
    payload = {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "experiment_id": spec.experiment_id,
        "strategy_id": spec.strategy_id,
        "timeframe": spec.timeframe,
        "universe": list(spec.universe),
        "parameters": dict(spec.parameters),
        "feature_sources": {key: value.value for key, value in spec.feature_sources.items()},
        "spec_hash": spec.spec_hash,
        "approved_leverage": float(approved_leverage),
        "gate": decision.to_dict(),
        "validation_artifact_hashes": dict(validation_artifact_hashes),
        "final_artifact_hashes": dict(final_artifact_hashes),
        "real_mode_default": "OFF",
    }
    payload["handoff_hash"] = hash_payload(payload)
    ensure_finite(payload)
    return payload


def pareto_rows(
    candidates: Sequence[tuple[str, Mapping[str, Any]]],
    baseline_id: str,
) -> list[dict[str, Any]]:
    """Return a transparent profit/drawdown table and non-dominated labels."""

    raw: list[dict[str, Any]] = []
    for candidate_id, metrics in candidates:
        summary = _summary(metrics)
        raw.append(
            {
                "candidate_id": candidate_id,
                "profit_usd": float(summary["profit_usd"]),
                "max_drawdown_pct": float(summary["max_drawdown_pct"]),
                "ruined": bool(summary["ruined"]),
                "liquidation_count": int(summary["liquidation_count"]),
                "is_baseline": candidate_id == baseline_id,
            }
        )
    for row in raw:
        row["pareto_efficient"] = not any(
            other["profit_usd"] >= row["profit_usd"]
            and other["max_drawdown_pct"] <= row["max_drawdown_pct"]
            and (
                other["profit_usd"] > row["profit_usd"]
                or other["max_drawdown_pct"] < row["max_drawdown_pct"]
            )
            for other in raw
            if not other["ruined"] and other["liquidation_count"] == 0
        )
    return raw
