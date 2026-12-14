# Known limitations retained by the short-tail course correction

The course correction intentionally fixes only the three profit-affecting review findings. These other review findings remain visible:

- **Artifact-root reuse:** root `risk-gate.json` and `accepted-candidate.json` mirrors are create-once. Reusing the original artifact root for a second terminal run can fail after partial writes. `run-002` therefore uses the fresh nested artifact root `workflow-run-002`; immutable authority remains under `workflow-run-002/runs/run-002/`. No earlier run or mirror is deleted or relabelled.
- **Human valid-run reporting:** the renderer does not yet produce a complete validation-only frontier for every reviewed experiment or a separate full-detail final-candidate Markdown report. Immutable experiment/final `metrics.json` and ledger CSV files remain the complete machine authority. Generated Markdown must not be read as hiding or replacing those files.
- **Integration delivery:** rebase, fast-forward of the user's main checkout, push, and remote-SHA verification belong to the unchanged integration step. This implementation/research step does not push or force-update any branch.

Model limitations also remain:

- Historical order-book walls and force-liquidation events are unavailable and are not reconstructed. Liquidity, MSS, and volume-profile signals based on candles remain labelled OHLCV proxies.
- Aggregated bars do not reveal the true intrabar path. The simulator uses conservative stop-first collisions, mark-price liquidation checks, modeled slippage, and deterministic outage/failed-stop stresses.
- Public archive results are historical estimates, not a profit promise. Exchange incidents, latency, and future market behavior can differ from the model.
- The acceptable maximum drawdown is still an open user decision. A higher-return/higher-drawdown result is not silently approved.
