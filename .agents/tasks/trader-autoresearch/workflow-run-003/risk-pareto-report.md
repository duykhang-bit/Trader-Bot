<!-- generated-by: autoresearch.reporting; do-not-edit-numbers -->
# Final Risk and Pareto Decision

Gate payload SHA-256: `74ac258bef5d8efb4da25b2e7e99ac758799b6e5afa634b8d188bae2b04b0fa5`

Verdict: **NO_CANDIDATE**

The user's acceptable maximum drawdown remains unset unless the gate records a cap. A higher-return/higher-drawdown point is therefore a risk decision, not an approval.

## Gate reasons

- no_validation_champion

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
| statistical_test_passed | yes |
| leave_one_symbol_out_passed | yes |
| data_coverage_passed | yes |

## Profit/drawdown Pareto table

| Candidate | Profit USD | Max DD % | Efficient | Ruin | Liquidations |
| --- | --- | --- | --- | --- | --- |
| current-best | 16.59 | 15.96 | yes | no | 0 |
| buy-and-hold | -48.77 | 43.49 | no | no | 0 |

## Leverage sensitivity

| Leverage | Profit USD | Max DD % | Ruin | Liquidations | Scenario |
| --- | --- | --- | --- | --- | --- |
| 1.00 | 16.59 | 15.96 | no | 0 | base-1x |
| 2.00 | 25.91 | 29.26 | no | 0 | base-2x |
| 3.00 | 28.55 | 40.38 | no | 0 | base-3x |
| 4.00 | 25.33 | 49.71 | no | 0 | base-4x |
| 5.00 | 17.24 | 57.55 | no | 0 | base-5x |
| 6.00 | 5.29 | 64.16 | no | 0 | base-6x |
| 7.00 | -7.43 | 69.73 | no | 1 | base-7x |
| 8.00 | -19.98 | 74.44 | no | 1 | base-8x |
| 9.00 | -35.80 | 78.42 | no | 2 | base-9x |
| 10.00 | -48.81 | 81.79 | no | 2 | base-10x |

No row is a profit promise. Liquidation, delayed-stop, cost, and outage failures block approval.
