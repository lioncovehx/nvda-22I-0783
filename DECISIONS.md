# Engineering decisions

## Data and models

The instructor supplied a multi-stock CSV. Filter Name == NVDA before computing any windows or labels. Preserve the original prices and use adjacent trading sessions including ties as DOWN. The raw file is local; evidence/source.sha256 identifies it. The packaged DVC remote contains only NVDA. Revisions 3724a5c and 477f588 restore 1,000 and 1,259 sessions respectively.

Use CPU logistic regression with standardization fitted on the training partition. Inputs are one-session log return, five-session log return, five-session volatility and log-volume change. Regularization (C=0.03) limits unstable coefficients on a small noisy sample. A five-session lookback keeps the service usable with short histories. The 60-transition causal baseline estimates UP frequency before each forecast and clips extreme probabilities. A single chronological holdout is fast and interpretable but represents one market regime. Report uncertainty through probabilities and live delayed-label scores. This research service provides no guarantee of returns.

Use an untouched tail of up to 64 sessions. Purge the transition touching the first validation origin. Require at least 40 training cases, both classes, and 12 unseen validation labels. The fitted artifact must clear baseline Brier + 0.01 (allowing modest sampling noise); every replacement must also improve strictly on the incumbent on identical unseen dates. The manifest separates the fit cutoff from the later selection cutoff. Serving after selection uses the exact artifact evaluated. A rejected candidate leaves the incumbent and both immutable artifacts available.

## Drift and operations

Compare recent 20-session means with the preceding 60 for returns, absolute returns and log volume. One reference standard deviation triggers an alert; floors 0.001 for return measures and 0.1 for log volume prevent tiny denominators. Twelve matured predictions with mean Brier at least 0.08 above the serving model’s validation Brier trigger a performance alert. These are engineering thresholds with limited power on short replays. A newly active alert type queues work; persistent drift does not launch the same job on every poll. Persist blocked attempts until new data arrives. Freeze thresholds in code.

Use a single polling process, independent training/evidence workers, SQLite outboxes, and append-only operational records. The event identity, server-supplied target, immutable payload and receipt govern retries. Market snapshots can be corrected; archive originals before replacing their covered history. Data validation has its own evidence and abstention path. FINISHED settles outstanding outcomes on the final valid snapshot. Replay and offline have separate model state to prevent a prior session contaminating a new one.

## Debugging and verification

The global interpreter missed packages that were already available in the student's shared environment. Direct import checks avoided reinstalling them. The first DVC initialization attempted a read-only system cache. Pointing DVC_SITE_CACHE_DIR at a writable temp directory resolved it; a fresh clone then fetched both revisions. A benchmark measured roughly 2–5 ms per CPU fit. Earlier GPU discussion was a hypothesis until that check.

Use the portable run export in evidence/mlflow-runs.json together with the actual joblib files, manifests and Git revisions. The local MLflow SQLite DB and artifact tree are retained under runtime/offline. Dashboard provisioning and alert routing are defined in monitoring. Slack delivery evidence must come from the actual receiver. Add the exercise response and observed results only when the instructor issues it.
