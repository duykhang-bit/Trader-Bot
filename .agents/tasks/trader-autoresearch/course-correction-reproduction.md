# Course-correction run reproduction

Run from:

```text
C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\trading-bot
```

This run uses a fresh artifact root because the current root report mirrors are create-once. Do not delete, overwrite, or relabel `run-001`. Python and `urllib` must use the configured corporate TLS trust chain. Never disable certificate verification, call `fapi.binance.com`, or substitute another price series.

```powershell
$root = "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002"

py -3 -m autoresearch.cli prepare --artifact-root $root --run-id run-002 --data-cutoff 2026-11-30 --experiment-budget 5 --max-drawdown-pct unset
py -3 -m autoresearch.cli benchmark --artifact-root $root --run-id run-002

1..5 | ForEach-Object {
  py -3 -m autoresearch.cli experiment --artifact-root $root --run-id run-002
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  py -3 -m autoresearch.cli review --artifact-root $root --run-id run-002
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

# Sole command allowed to read the final-test split.
py -3 -m autoresearch.cli finalize --artifact-root $root --run-id run-002
py -3 -m autoresearch.cli render --artifact-root $root --run-id run-002
py -3 -m autoresearch.cli verify --artifact-root $root --run-id run-002
py -3 -m autoresearch.cli replay --artifact-root $root --run-id run-002 --offline
```

`prepare` downloads only the checksum-verified daily USD-M `markPriceKlines` archives for the two authorized repair dates, 2023-02-24 and 2026-06-29, for the ten frozen symbols. It merges missing timestamps only. It also audits the recorded funding cadence and fails closed on any missing settlement. The immutable provenance is `workflow-run-002\runs\run-002\data-provenance.json`.

All benchmark, experiment, final, Pareto, leverage, and report values come from JSON/CSV artifacts written by these commands. `verify` and `replay --offline` do not reopen final-test cache files.
