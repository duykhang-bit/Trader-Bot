<!-- generated-by: autoresearch.reporting; do-not-edit-numbers -->
# Final Risk and Pareto Decision

Gate payload SHA-256: `0d02021976182bd83578ccabf17091d3b7fc4b461963017aff8b71567ec07f8a`

Verdict: **REJECTED**

The user's acceptable maximum drawdown remains unset unless the gate records a cap. A higher-return/higher-drawdown point is therefore a risk decision, not an approval.

## Gate reasons

- statistical_test_failed
- candidate_final_profit_does_not_beat_current_best

## Robustness checks

| Check | Passed |
| --- | --- |
| no_lookahead | yes |
| chronological_split | yes |
| cost_stress_passed | yes |
| delayed_stop_stress_passed | yes |
| outage_stress_passed | yes |
| parameter_neighborhood_passed | yes |
| multiple_start_dates_passed | yes |
| statistical_test_passed | no |
| leave_one_symbol_out_passed | yes |
| data_coverage_passed | yes |

## Profit/drawdown Pareto table

| Candidate | Profit USD | Max DD % | Efficient | Ruin | Liquidations |
| --- | --- | --- | --- | --- | --- |
| current-best | 16.59 | 15.96 | yes | no | 0 |
| buy-and-hold | -48.77 | 43.49 | no | no | 0 |
| EXP-203 | 7.97 | 11.09 | yes | no | 0 |

## Leverage sensitivity

| Leverage | Profit USD | Max DD % | Ruin | Liquidations | Scenario |
| --- | --- | --- | --- | --- | --- |
| 1.00 | 7.97 | 11.09 | no | 0 | base-1x |
| 2.00 | 11.40 | 21.33 | no | 0 | base-2x |
| 3.00 | 10.65 | 30.72 | no | 0 | base-3x |
| 4.00 | 6.21 | 39.25 | no | 0 | base-4x |
| 5.00 | -1.36 | 46.97 | no | 0 | base-5x |
| 6.00 | -11.45 | 53.89 | no | 0 | base-6x |
| 7.00 | -23.45 | 60.08 | no | 0 | base-7x |
| 8.00 | -36.80 | 65.57 | no | 0 | base-8x |
| 9.00 | -50.94 | 70.43 | no | 0 | base-9x |
| 10.00 | -65.27 | 74.67 | no | 18 | base-10x |

No row is a profit promise. Liquidation, delayed-stop, cost, and outage failures block approval.
