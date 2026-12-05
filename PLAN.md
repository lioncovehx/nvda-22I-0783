# NVDA implementation plan
1. Preserve the instructor brief and commit this plan first. Use the roll number from the supplied configuration.
2. Move the supplied stock CSV under data/raw, verify its checksum, filter NVDA, and restore two chronological snapshots with DVC.
3. Benchmark CPU logistic regression, compare chronological held-out probabilities to the causal 60-session baseline, and archive two real MLflow runs.
4. Start Compose in offline mode and prove that the replay client recovers one accepted mock prediction after a restart.
5. Measure input and delayed-outcome drift, retrain asynchronously, compare candidates, and send operational evidence before cutoff.
6. Validate metrics, dashboard, alert delivery, CI publication, and evidence. Freeze the commit and supply its SHA separately.

Use the existing Python environment locally. The container installs its own dependencies. Keep the original instructor prices and compute labels after filtering by ticker. Commit each verified milestone and record changes to this plan as they arise.
