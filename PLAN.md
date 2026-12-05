# NVDA implementation plan
1. Preserve the instructor brief and commit this plan first. Use the roll number from the supplied configuration.
2. Move the supplied stock CSV under data/raw, verify its checksum, filter NVDA, and restore two chronological snapshots with DVC.
3. Benchmark CPU logistic regression, compare chronological held-out probabilities to the causal 60-session baseline, and archive two real MLflow runs.
4. Start Compose in offline mode and prove that the replay client recovers one accepted mock prediction after a restart.
5. Measure input and delayed-outcome drift, retrain asynchronously, compare candidates, and send operational evidence before cutoff.
6. Validate metrics, dashboard, alert delivery, CI publication, and evidence. Freeze the commit and supply its SHA separately.

Use the existing Python environment locally. The container installs its own dependencies. Keep the original instructor prices and compute labels after filtering by ticker. Commit each verified milestone and record changes to this plan as they arise.

## December 5 integration checkpoint

After verifying both DVC restores and both offline MLflow runs, prioritize replay reliability. The host built the initial image, reported four running services, and served /ready and /metrics with HTTP 200. This observation predates the changes below.

- Record each new candidate's recoverable training input. Verify that a subsequent market correction preserves the original artifact.
- Recover lost receipts across event rollover, restart and FINISHED. Verify the unchanged payload, original receipt and late outcome settlement.
- Attribute performance drift to the issuing model. Exercise real training after a blocked request and verify the later accepted forecast carries the promoted or retained hash.

These checks passed in the combined 34-test suite at 4d11f7e. Synthetic operational examples are in evidence/mock-adaptation.json and evidence/mock-receipt-recovery.json. Next verify that source revision inside a rebuilt container, query the Prometheus target and inspect Grafana. Review with the student before publishing. The Slack delivery, individualized exercise and final submission still require external evidence.
