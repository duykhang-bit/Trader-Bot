<!-- generated-by: autoresearch.reporting; do-not-edit-numbers -->
# Final Risk and Pareto Decision

Gate payload SHA-256: `bb3745e765a953e17cf5738c19f267f6579a99c5c4d1d22d8beafec3ff581418`

Verdict: **NO_CANDIDATE**

The user's acceptable maximum drawdown remains unset unless the gate records a cap. A higher-return/higher-drawdown point is therefore a risk decision, not an approval.

## Gate reasons

- invalid_recorded_market_data
- missing 48 1h bars; first: 2023-02-24 00:00:00+00:00, 2023-02-24 01:00:00+00:00, 2023-02-24 02:00:00+00:00
- final_test_not_accessed

## Robustness checks

| Check | Passed |
| --- | --- |
| no_lookahead | yes |
| chronological_split | no |
| cost_stress_passed | no |
| delayed_stop_stress_passed | no |
| outage_stress_passed | no |
| parameter_neighborhood_passed | no |
| multiple_start_dates_passed | no |
| statistical_test_passed | no |
| leave_one_symbol_out_passed | no |
| data_coverage_passed | no |

## Profit/drawdown Pareto table

| Candidate | Profit USD | Max DD % | Efficient | Ruin | Liquidations |
| --- | --- | --- | --- | --- | --- |

## Leverage sensitivity

| Leverage | Profit USD | Max DD % | Ruin | Liquidations | Scenario |
| --- | --- | --- | --- | --- | --- |

No row is a profit promise. Liquidation, delayed-stop, cost, and outage failures block approval.
