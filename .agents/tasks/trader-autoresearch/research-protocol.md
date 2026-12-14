# Trader AutoResearch Protocol

## Scope and safety

This platform researches one frozen systematic experiment at a time. It does not import or start `bot.py`, read `config.py`, use API keys, place an order, or enable REAL mode. Past results do not guarantee profit. A run may honestly end with `NO_CANDIDATE`, `REJECTED`, or `NEEDS_RISK_DECISION`.

The immutable run is under `.agents/tasks/trader-autoresearch/runs/<run-id>/`. Raw and normalized Binance archives remain in ignored `trading-bot/data/autoresearch/`. `research-state.json` is mutable orchestration state; experiment specs, results, final artifacts, and checksums are create-once evidence.

## Historical inputs

The downloader uses official Binance USD-M monthly public archives and verifies every ZIP against its adjacent `.CHECKSUM` SHA-256 file before parsing it. The two documented monthly mark-price holes are repaired only from the checksum-verified daily `markPriceKlines` archives for every registered symbol on 2023-02-24 and 2026-06-29. The merge inserts missing timestamps only and records URL, archive/member identity, archive and checksum hashes, UTC coverage, and inserted timestamps in the immutable run provenance. It never substitutes REST, trade klines, index-price klines, or synthetic bars.

| Input | Historical class | Use |
| --- | --- | --- |
| USD-M trade klines, including `taker_buy_base` | recorded aggregate trades | fills, OHLCV, recorded taker-flow features |
| USD-M mark-price klines | recorded | stop and isolated-liquidation triggers |
| Funding-rate settlements | recorded | position funding cash flows |
| Archived metrics/OI, when complete | recorded input | estimates that remain labelled estimated |
| Candle volume profile | OHLCV proxy | causal value-area approximation, never depth |
| Candle liquidity sweep and MSS | OHLCV proxy | prior-extrema/structure signals, never resting liquidity |
| OI liquidation zones | estimated | scenario estimate, never recorded liquidation events |
| Historical order book and force-liquidation stream | unavailable unless separately recorded live | prohibited from backfilling or invention |

Every symbol must cover every hourly timestamp from the exact requested start through the interval-aligned last bar of the complete cutoff. The manifest records requested and observed boundaries so synchronized leading or trailing omissions cannot disappear inside a shorter common overlap. A checksum error, duplicate, missing bar, non-finite price, or mismatched trade/mark universe fails closed. Archived `funding_interval_hours` metadata is preserved; every symbol's start, end, cadence, and missing settlements are audited before a benchmark can run. A missing settlement fails closed and is never converted to a zero funding cash flow. The common cutoff and 60/20/20 chronological train/validation/final-test boundaries are frozen in `manifest.json`. Separate cache files are written per split so experiment commands never open a file containing final-test rows.

## Reproduction commands

Run all commands from:

```text
C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\trading-bot
```

Use `py -3` on Windows. The root report mirrors remain create-once, so each valid launch currently requires a fresh empty artifact root; immutable run authority remains under that root's `runs/<run-id>/`. Reusing an artifact root is a recorded known limitation, not permission to delete or overwrite an earlier run. Example run setup:

```powershell
py -3 -m autoresearch.cli prepare `
  --artifact-root "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002" `
  --run-id run-002 `
  --data-cutoff 2026-11-30 `
  --experiment-budget 5 `
  --max-drawdown-pct unset

py -3 -m autoresearch.cli benchmark `
  --artifact-root "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002" `
  --run-id run-002
```

The saved workflow then repeats these commands sequentially. Each `experiment` must finish before its independent `review` begins:

```powershell
py -3 -m autoresearch.cli experiment --artifact-root "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002" --run-id run-002
py -3 -m autoresearch.cli review --artifact-root "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002" --run-id run-002
```

The queue and budget are fixed before results. The budget is clamped to one through five. `experiment` takes only the first pending frozen spec, registers and hashes it before simulation, and reads train/validation split files only. `review` preserves rejected experiments and promotes only a genuine validation Pareto improvement over the current champion. The loop stops normally for budget exhaustion or queue exhaustion. A malformed state, unmatched pending review, or five-iteration fail-safe pauses for review.

Only the independent final reviewer may run:

```powershell
py -3 -m autoresearch.cli finalize --artifact-root "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002" --run-id run-002
```

`finalize` reconstructs every ordered independent review from the frozen queue, registered specs, result hashes, and recomputed validation decisions. It rejects any disagreement with mutable `research-state.json`, writes `validation-champion-lock.json`, and binds that lock before creating the final-read receipt. It then creates `final/final-read-receipt.json` before consuming the final split. A second call fails because both the final directory and receipt are immutable. It evaluates the locked champion, current-best baseline, and equal-weight buy-and-hold over identical final rows. It writes the canonical gate and optional accepted handoff under the sealed run, records their hashes in `terminal-manifest.json`, and writes root copies only as report mirrors.

Render and verify without network access:

```powershell
py -3 -m autoresearch.cli render --artifact-root "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002" --run-id run-002
py -3 -m autoresearch.cli verify --artifact-root "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002" --run-id run-002
py -3 -m autoresearch.cli replay --artifact-root "C:\Users\khangld10\Documents\APP\Trader-Bot\.worktrees\trader-autoresearch\.agents\tasks\trader-autoresearch\workflow-run-002" --run-id run-002 --offline
```

`verify` checks cached-source hashes, preregistration/result hashes, immutable run checksums, ledger-derived summaries, the recomputed final gate, every spec/validation/final-evidence binding, one-time final access, report regeneration, and the accepted-candidate invariant. `replay --offline` recomputes train/validation evaluations and verifies sealed final ledgers, summaries, terminal hashes, and reports without reopening final-test cache rows or contacting Binance.

## Causal execution model

- A signal uses a fully closed bar and executes no earlier than the next trade-bar open.
- Trade-price bars provide executable prices. Mark-price highs/lows trigger stops and liquidation.
- If a stop and target are both touched in one bar, the stop wins. A gap through a stop fills at the adverse opening price. Delayed stops add preregistered bars and adverse basis points. A liquidation that protection cannot precede wins.
- Each isolated position uses the configured maintenance margin and liquidation fee. Leverage sensitivity always includes 1x through 10x from $200 starting equity.
- Entry/exit fees, modeled slippage, archived funding, liquidation charges, and forced end-of-test closure are separate ledger components. A carried position funds before an exit at the same settlement timestamp; a settlement later inside an aggregate bar is conservatively booked before an unknown-time intrabar exit.
- Outages and failed stops are deterministic adverse scenarios selected only on a bar with carried candidate exposure. The ledger must contain a `failed_stop_outage` flatten or the check fails. They cannot reproduce every exchange incident, and reports retain that limitation.
- The three frozen start dates each run a separate flat $200 account. Pre-start rows may warm indicators, but positions, costs, equity, and execution state never carry into a cohort.
- The identity `starting equity + gross PnL - fees - slippage + funding PnL + liquidation PnL = ending equity` must reconcile for every scenario.

## Metrics and reports

All report values come from JSON/CSV artifacts. Required output includes daily, monthly, yearly, per-symbol, and per-strategy PnL; gross PnL; fees; slippage; funding; liquidation; drawdown amount and duration; exposure; trade count; win/loss distribution; profit factor; Sharpe; Calmar; multiple start dates; losing-month causes; current-best and buy-and-hold comparisons; Pareto points; and 1x-10x leverage sensitivity. Losing periods and symbols remain visible.

## Validation and final gate

Validation promotion is not final approval. It requires higher validation profit, no worse validation drawdown, no ruin/liquidation, drawdown below 46%, immutable preregistration, and passing registered stress checks.

The final gate fails closed for any of the following:

- lookahead, future leakage, non-chronological tuning, repeated final-test access, cherry-picked start, or an omitted losing period;
- malformed/unbound artifacts or ledger reconciliation error;
- ruin, any liquidation, near-ruin equity, or maximum drawdown at or above the user-rejected 46%;
- failed doubled-cost, delayed-stop, outage/failed-stop, parameter-neighborhood, multiple-start, deterministic paired 7-day block-bootstrap (fixed seed and one-sided 95% threshold), or leave-one-symbol-out check; every blocking stress rejects drawdown at or above 46%, minimum equity at or below 20% of start, ruin, or liquidation;
- final-test profit that does not exceed the exact current-best baseline.

When `max_drawdown_pct` is unset, `APPROVED` additionally requires candidate drawdown no worse than current-best. Higher profit with higher drawdown is `NEEDS_RISK_DECISION`, not approval. If the user later reviews a cap below 46%, a robust higher-profit candidate may be approved only when it remains within that cap. `accepted-candidate.json` exists if and only if the verdict is `APPROVED`, and it binds the exact strategy spec, leverage, and evidence hashes.

No runtime AutoPilot implementation is allowed from this protocol alone. FEAT-003 may implement the exact rules only after independently verifying an `APPROVED` handoff. REAL remains off by default and is never enabled during research.
