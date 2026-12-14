"""Deterministic Markdown renderers that consume only machine artifacts."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .artifacts import hash_payload, load_json, sha256_file


REPORT_MARKER = "<!-- generated-by: autoresearch.reporting; do-not-edit-numbers -->"


def _fmt(value: Any, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return str(value)


def _markdown_table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    output = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    output.extend("| " + " | ".join(_fmt(value) for value in row) + " |" for row in rows)
    return output


def render_metrics_markdown(metrics: Mapping[str, Any], title: str = "Research Metrics") -> str:
    """Render all numbers from a supplied metrics artifact, never literals."""

    summary = metrics["summary"]
    lines = [
        REPORT_MARKER,
        f"# {title}",
        "",
        f"Artifact payload SHA-256: `{hash_payload(metrics)}`",
        "",
        "Past results are not a profit guarantee. Values below come from the event ledger.",
        "",
        "## Summary",
        "",
    ]
    summary_rows = [
        ("Starting equity (USD)", summary["starting_equity_usd"]),
        ("Ending equity (USD)", summary["ending_equity_usd"]),
        ("Minimum equity (USD)", summary.get("minimum_equity_usd")),
        ("Net profit (USD)", summary["profit_usd"]),
        ("Return (%)", summary["return_pct"]),
        ("Gross PnL (USD)", summary["gross_pnl_usd"]),
        ("Fees (USD)", summary["fees_usd"]),
        ("Slippage (USD)", summary["slippage_usd"]),
        ("Funding PnL (USD)", summary["funding_pnl_usd"]),
        ("Liquidation PnL (USD)", summary["liquidation_pnl_usd"]),
        ("Maximum drawdown (%)", summary["max_drawdown_pct"]),
        ("Maximum drawdown (USD)", summary["max_drawdown_usd"]),
        ("Drawdown duration (days)", summary["max_drawdown_duration_days"]),
        ("Average exposure (%)", summary["average_exposure_pct"]),
        ("Trades", summary["trade_count"]),
        ("Wins", summary["wins"]),
        ("Losses", summary["losses"]),
        ("Win rate (%)", summary["win_rate_pct"]),
        ("Profit factor", summary["profit_factor"]),
        ("Sharpe", summary["sharpe"]),
        ("Calmar", summary["calmar"]),
        ("Ruined", summary["ruined"]),
        ("Near ruin", summary.get("near_ruin", False)),
        ("Liquidations", summary["liquidation_count"]),
    ]
    lines.extend(_markdown_table(("Metric", "Value"), summary_rows))

    for key, heading in (("daily", "Daily PnL"), ("monthly", "Monthly PnL"), ("yearly", "Yearly PnL")):
        lines.extend(["", f"## {heading}", ""])
        rows = metrics.get(key, [])
        lines.extend(
            _markdown_table(
                ("Period", "Gross USD", "Fees USD", "Slippage USD", "Funding USD", "Net USD", "Return %"),
                (
                    (
                        row["period"], row["gross_pnl_usd"], row["fees_usd"],
                        row["slippage_usd"], row["funding_pnl_usd"], row["net_pnl_usd"],
                        row["return_pct"],
                    )
                    for row in rows
                ),
            )
        )

    lines.extend(["", "## Per-symbol attribution", ""])
    lines.extend(
        _markdown_table(
            ("Symbol", "Gross USD", "Fees USD", "Funding USD", "Net USD", "Trades", "Wins", "Losses", "PF"),
            (
                (
                    row["symbol"], row["gross_pnl_usd"], row["fees_usd"], row["funding_pnl_usd"],
                    row["net_pnl_usd"], row["trade_count"], row["wins"], row["losses"],
                    row["profit_factor"],
                )
                for row in metrics.get("per_symbol", [])
            ),
        )
    )
    lines.extend(["", "## Per-strategy attribution", ""])
    lines.extend(
        _markdown_table(
            ("Strategy", "Gross USD", "Fees USD", "Funding USD", "Net USD", "Trades", "PF"),
            (
                (
                    row["strategy"], row["gross_pnl_usd"], row["fees_usd"],
                    row["funding_pnl_usd"], row["net_pnl_usd"], row["trade_count"],
                    row["profit_factor"],
                )
                for row in metrics.get("per_strategy", [])
            ),
        )
    )
    lines.extend(["", "## Multiple start dates", ""])
    lines.extend(
        _markdown_table(
            ("Start", "End", "Profit USD", "Return %", "Max DD %", "Min equity USD", "Ruin", "Liquidations"),
            (
                (
                    row["start_date"], row["end_date"], row["profit_usd"],
                    row["return_pct"], row["max_drawdown_pct"],
                    row.get("minimum_equity_usd"), row.get("ruined"),
                    row.get("liquidation_count"),
                )
                for row in metrics.get("start_date_cohorts", [])
            ),
        )
    )
    lines.extend(["", "## Losing months and causes", ""])
    lines.extend(
        _markdown_table(
            ("Month", "Net USD", "Gross USD", "Fees USD", "Funding USD", "Primary cause"),
            (
                (
                    row["month"], row["net_pnl_usd"], row["gross_pnl_usd"], row["fees_usd"],
                    row["funding_pnl_usd"], row["primary_cause"],
                )
                for row in metrics.get("losing_months", [])
            ),
        )
    )
    lines.extend(["", "## Model limitations", ""])
    lines.extend(f"- {note}" for note in metrics.get("model_limitations", []))
    lines.append("")
    return "\n".join(lines)


def _write_atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as temporary:
            temporary.write(text)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _metrics_payload(path: str | Path) -> Mapping[str, Any]:
    payload = load_json(path)
    if "summary" not in payload and "validation" in payload:
        payload = payload["validation"]
    return payload


def render_metrics_file(metrics_path: str | Path, output_path: str | Path, title: str = "Research Metrics") -> Path:
    metrics = _metrics_payload(metrics_path)
    destination = Path(output_path)
    _write_atomic_text(destination, render_metrics_markdown(metrics, title=title))
    return destination


def verify_metrics_report(metrics_path: str | Path, report_path: str | Path, title: str = "Research Metrics") -> None:
    expected = render_metrics_markdown(_metrics_payload(metrics_path), title=title)
    actual = Path(report_path).read_text(encoding="utf-8")
    if actual != expected:
        raise ValueError(f"generated report differs from machine artifact: {report_path}")


def render_provenance(
    manifest: Mapping[str, Any], provenance: Mapping[str, Any] | None = None
) -> str:
    provenance = provenance or {}
    lines = [
        REPORT_MARKER,
        "# Data Provenance",
        "",
        f"Manifest payload SHA-256: `{hash_payload(manifest)}`",
        "",
        f"Locked cutoff: `{manifest['data_cutoff']}`",
        f"Common rows: `{manifest['common_rows']}`",
        f"Symbols: `{', '.join(manifest['symbols'])}`",
        f"Requested start: `{manifest.get('coverage_boundaries', {}).get('requested_start', 'n/a')}`",
        f"Requested last bar: `{manifest.get('coverage_boundaries', {}).get('requested_last_open', 'n/a')}`",
        f"Observed locked start: `{manifest.get('coverage_boundaries', {}).get('locked_common_start', 'n/a')}`",
        f"Observed locked end: `{manifest.get('coverage_boundaries', {}).get('locked_common_end', 'n/a')}`",
        "",
        "## Chronological split",
        "",
    ]
    split = manifest["split"]
    lines.extend(
        _markdown_table(
            ("Split", "Start inclusive", "End exclusive"),
            (
                ("train", split["coverage_start"], split["train_end"]),
                ("validation", split["train_end"], split["validation_end"]),
                ("final test", split["validation_end"], split["coverage_end"]),
            ),
        )
    )
    lines.extend(["", "## Historical inputs", ""])
    lines.extend(
        _markdown_table(
            ("Input", "Class", "Provider", "Limitation"),
            (
                (source["name"], source["kind"], source["provider"], source.get("limitation", ""))
                for source in manifest["sources"]
            ),
        )
    )
    patches = provenance.get("mark_price_patches", [])
    lines.extend(["", "## Checksum-verified daily mark-price repairs", ""])
    lines.extend(
        _markdown_table(
            (
                "Symbol", "UTC coverage", "Archive", "SHA-256", "Inserted rows", "Source URL"
            ),
            (
                (
                    row["symbol"],
                    f"{row['utc_coverage_start']} to {row['utc_coverage_end']}",
                    row["archive_filename"],
                    row["archive_sha256"],
                    row["merge_provenance"]["inserted_rows"],
                    row["url"],
                )
                for row in patches
            ),
        )
    )
    lines.extend(["", "## Funding settlement coverage", ""])
    lines.extend(
        _markdown_table(
            ("Symbol", "Start", "End", "Interval hours", "Missing", "Status"),
            (
                (
                    row["symbol"], row["coverage_start"], row["coverage_end"],
                    ",".join(_fmt(value) for value in row.get("interval_hours", [])),
                    row["missing_count"], row["status"],
                )
                for row in provenance.get("funding_coverage", [])
            ),
        )
    )
    lines.extend(
        [
            "",
            "Daily repairs insert missing mark-price rows only and never overwrite monthly rows. "
            "Funding gaps fail closed instead of becoming zero cash flow.",
            "Historical order-book and force-liquidation data are never reconstructed from candles.",
            "OHLCV volume-profile/liquidity/MSS values remain labelled as proxies.",
            "",
        ]
    )
    return "\n".join(lines)


def render_invalid_provenance(
    manifest: Mapping[str, Any], integrity: Mapping[str, Any]
) -> str:
    lines = [
        REPORT_MARKER,
        "# Data Provenance",
        "",
        f"Manifest payload SHA-256: `{hash_payload(manifest)}`",
        f"Data-integrity payload SHA-256: `{hash_payload(integrity)}`",
        "",
        "Status: **INVALID_DATA**",
        "",
        f"Requested start: `{manifest['requested_start_date']}`",
        f"Requested cutoff: `{manifest['data_cutoff']}`",
        f"Verified archive files: `{integrity['archive_file_count']}`",
        f"Verified archive bytes: `{integrity['archive_bytes']}`",
        "",
        f"Fail-closed reason: {integrity['reason']}",
        "",
        "No chronological split was sealed and no final-test row was read.",
        "",
        "## Historical inputs",
        "",
    ]
    lines.extend(
        _markdown_table(
            ("Input", "Class", "Provider", "Limitation"),
            (
                (source["name"], source["kind"], source["provider"], source.get("limitation", ""))
                for source in manifest["sources"]
            ),
        )
    )
    lines.extend(["", "## Bar coverage audit", ""])
    lines.extend(
        _markdown_table(
            ("Dataset", "Symbol", "Rows", "Missing bars", "First missing", "Last missing"),
            (
                (
                    row["dataset"],
                    row["symbol"],
                    row["rows"],
                    row["missing_count"],
                    row["missing_timestamps"][0] if row["missing_timestamps"] else "",
                    row["missing_timestamps"][-1] if row["missing_timestamps"] else "",
                )
                for row in integrity.get("bar_quality", [])
            ),
        )
    )
    lines.extend(
        [
            "",
            "Historical order-book and force-liquidation data were not invented.",
            "Recorded trade/taker fields and recorded mark-price archives remain distinct from OHLCV proxies.",
            "",
        ]
    )
    return "\n".join(lines)


def render_invalid_stage_report(
    title: str,
    manifest: Mapping[str, Any],
    integrity: Mapping[str, Any],
    state: Mapping[str, Any],
) -> str:
    return "\n".join(
        [
            REPORT_MARKER,
            f"# {title}",
            "",
            f"Manifest payload SHA-256: `{hash_payload(manifest)}`",
            f"Data-integrity payload SHA-256: `{hash_payload(integrity)}`",
            "",
            "Status: **NOT RUN - INVALID DATA**",
            "",
            f"Fail-closed reason: {integrity['reason']}",
            "",
            f"Experiments completed: `{state.get('experiments_completed', 0)}`",
            f"Registered experiment budget: `{state.get('experiment_budget')}`",
            "",
            "No benchmark, validation performance metric, losing-month attribution, or profit claim exists for this run.",
            "The workflow did not omit the recorded data gap, substitute trade prices for missing mark prices, or consume the final split.",
            "Past results would not guarantee profit even if a later complete-data run produced a candidate.",
            "",
        ]
    )


def render_gate_report(
    gate: Mapping[str, Any],
    pareto: Sequence[Mapping[str, Any]],
    leverage: Sequence[Mapping[str, Any]],
) -> str:
    lines = [
        REPORT_MARKER,
        "# Final Risk and Pareto Decision",
        "",
        f"Gate payload SHA-256: `{hash_payload(gate)}`",
        "",
        f"Verdict: **{gate['verdict']}**",
        "",
        "The user's acceptable maximum drawdown remains unset unless the gate records a cap. "
        "A higher-return/higher-drawdown point is therefore a risk decision, not an approval.",
        "",
        "## Gate reasons",
        "",
    ]
    lines.extend(f"- {reason}" for reason in gate.get("reasons", []))
    lines.extend(["", "## Robustness checks", ""])
    robustness = gate.get("robustness", {})
    check_names = (
        "no_lookahead", "chronological_split", "cost_stress_passed",
        "delayed_stop_stress_passed", "outage_stress_passed",
        "parameter_neighborhood_passed", "multiple_start_dates_passed",
        "statistical_test_passed", "leave_one_symbol_out_passed", "data_coverage_passed",
    )
    lines.extend(
        _markdown_table(
            ("Check", "Passed"),
            ((name, robustness.get(name)) for name in check_names),
        )
    )
    lines.extend(["", "## Profit/drawdown Pareto table", ""])
    lines.extend(
        _markdown_table(
            ("Candidate", "Profit USD", "Max DD %", "Efficient", "Ruin", "Liquidations"),
            (
                (
                    row["candidate_id"], row["profit_usd"], row["max_drawdown_pct"],
                    row["pareto_efficient"], row["ruined"], row["liquidation_count"],
                )
                for row in pareto
            ),
        )
    )
    lines.extend(["", "## Leverage sensitivity", ""])
    lines.extend(
        _markdown_table(
            ("Leverage", "Profit USD", "Max DD %", "Ruin", "Liquidations", "Scenario"),
            (
                (
                    row["leverage"], row["profit_usd"], row["max_drawdown_pct"], row["ruined"],
                    row["liquidation_count"], row.get("scenario", "base"),
                )
                for row in leverage
            ),
        )
    )
    lines.extend(
        [
            "",
            "No row is a profit promise. Liquidation, delayed-stop, cost, and outage failures block approval.",
            "",
        ]
    )
    return "\n".join(lines)


def render_bundle(artifact_root: str | Path, run_id: str) -> dict[str, Path]:
    """Render the human reports that have sufficient machine artifacts."""

    root = Path(artifact_root)
    run = root / "runs" / run_id
    outputs: dict[str, Path] = {}
    manifest_path = run / "manifest.json"
    if manifest_path.exists():
        manifest_payload = load_json(manifest_path)
        if manifest_payload.get("status") == "INVALID_DATA":
            integrity = load_json(run / "data-integrity.json")
            state = load_json(root / "research-state.json")
            provenance = root / "data-provenance.md"
            benchmark = root / "benchmark-report.md"
            validation = root / "validation-report.md"
            _write_atomic_text(provenance, render_invalid_provenance(manifest_payload, integrity))
            _write_atomic_text(
                benchmark,
                render_invalid_stage_report("Current-best Benchmark", manifest_payload, integrity, state),
            )
            _write_atomic_text(
                validation,
                render_invalid_stage_report("Validation Campaign", manifest_payload, integrity, state),
            )
            outputs.update(
                {"provenance": provenance, "benchmark": benchmark, "validation": validation}
            )
            gate_path = root / "risk-gate.json"
            pareto_path = run / "final" / "pareto.json"
            leverage_path = run / "final" / "leverage-sensitivity.json"
            if gate_path.exists() and pareto_path.exists() and leverage_path.exists():
                risk = root / "risk-pareto-report.md"
                _write_atomic_text(
                    risk,
                    render_gate_report(
                        load_json(gate_path), load_json(pareto_path), load_json(leverage_path)
                    ),
                )
                outputs["risk"] = risk
            report_manifest = {
                name: {"path": str(path.relative_to(root)), "sha256": sha256_file(path)}
                for name, path in outputs.items()
            }
            _write_atomic_text(
                root / "report-manifest.json",
                json.dumps(report_manifest, indent=2, sort_keys=True) + "\n",
            )
            return outputs
        destination = root / "data-provenance.md"
        provenance_path = run / str(
            manifest_payload.get("data_provenance_path", "data-provenance.json")
        )
        provenance_payload = load_json(provenance_path) if provenance_path.is_file() else {}
        _write_atomic_text(
            destination, render_provenance(manifest_payload, provenance_payload)
        )
        outputs["provenance"] = destination
    benchmark_metrics = run / "benchmark" / "current-best" / "validation" / "metrics.json"
    if benchmark_metrics.exists():
        destination = root / "benchmark-report.md"
        render_metrics_file(benchmark_metrics, destination, "Current-best Benchmark")
        outputs["benchmark"] = destination
    champion_path = run / "validation-champion.json"
    if champion_path.exists():
        champion = load_json(champion_path)
        metrics_path = run / champion["metrics_path"]
        destination = root / "validation-report.md"
        render_metrics_file(metrics_path, destination, "Validation Champion")
        outputs["validation"] = destination
    gate_path = root / "risk-gate.json"
    pareto_path = run / "final" / "pareto.json"
    leverage_path = run / "final" / "leverage-sensitivity.json"
    if gate_path.exists() and pareto_path.exists() and leverage_path.exists():
        destination = root / "risk-pareto-report.md"
        _write_atomic_text(
            destination,
            render_gate_report(load_json(gate_path), load_json(pareto_path), load_json(leverage_path)),
        )
        outputs["risk"] = destination
    manifest = {
        name: {"path": str(path.relative_to(root)), "sha256": sha256_file(path)}
        for name, path in outputs.items()
    }
    if outputs:
        _write_atomic_text(root / "report-manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return outputs


def verify_bundle(artifact_root: str | Path, run_id: str) -> None:
    root = Path(artifact_root)
    run = root / "runs" / run_id
    manifest = load_json(run / "manifest.json")
    if manifest.get("status") == "INVALID_DATA":
        integrity = load_json(run / "data-integrity.json")
        state = load_json(root / "research-state.json")
        expected = {
            root / "data-provenance.md": render_invalid_provenance(manifest, integrity),
            root / "benchmark-report.md": render_invalid_stage_report(
                "Current-best Benchmark", manifest, integrity, state
            ),
            root / "validation-report.md": render_invalid_stage_report(
                "Validation Campaign", manifest, integrity, state
            ),
            root / "risk-pareto-report.md": render_gate_report(
                load_json(root / "risk-gate.json"),
                load_json(run / "final" / "pareto.json"),
                load_json(run / "final" / "leverage-sensitivity.json"),
            ),
        }
        for path, content in expected.items():
            if not path.is_file() or path.read_text(encoding="utf-8") != content:
                raise ValueError(f"generated invalid-data report differs from machine artifacts: {path}")
        report_manifest = load_json(root / "report-manifest.json")
        for row in report_manifest.values():
            path = root / row["path"]
            if not path.is_file() or sha256_file(path) != row["sha256"]:
                raise ValueError(f"report manifest hash mismatch: {path}")
        return
    if (root / "data-provenance.md").exists():
        provenance_path = run / str(
            manifest.get("data_provenance_path", "data-provenance.json")
        )
        provenance = load_json(provenance_path) if provenance_path.is_file() else {}
        expected = render_provenance(manifest, provenance)
        if (root / "data-provenance.md").read_text(encoding="utf-8") != expected:
            raise ValueError("data-provenance.md is not reproducible")
    benchmark_metrics = run / "benchmark" / "current-best" / "validation" / "metrics.json"
    if (root / "benchmark-report.md").exists():
        verify_metrics_report(benchmark_metrics, root / "benchmark-report.md", "Current-best Benchmark")
    if (root / "validation-report.md").exists():
        champion = load_json(run / "validation-champion.json")
        verify_metrics_report(run / champion["metrics_path"], root / "validation-report.md", "Validation Champion")
    if (root / "risk-pareto-report.md").exists():
        expected = render_gate_report(
            load_json(root / "risk-gate.json"),
            load_json(run / "final" / "pareto.json"),
            load_json(run / "final" / "leverage-sensitivity.json"),
        )
        if (root / "risk-pareto-report.md").read_text(encoding="utf-8") != expected:
            raise ValueError("risk-pareto-report.md is not reproducible")
