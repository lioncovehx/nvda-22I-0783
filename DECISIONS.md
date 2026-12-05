# Engineering decisions

## Data and models

The instructor supplied a multi-stock CSV. Filter Name == NVDA before computing any windows or labels. Preserve the original prices and use adjacent trading sessions including ties as DOWN. The raw file is local; evidence/source.sha256 identifies it. The packaged DVC remote contains only NVDA. Revisions 3724a5c and 477f588 restore 1,000 and 1,259 sessions respectively.

Use CPU logistic regression with standardization fitted on the training partition. Inputs are one-session log return, five-session log return, five-session volatility and log-volume change. Regularization (C=0.03) limits unstable coefficients on a small noisy sample. A five-session lookback keeps the service usable with short histories. The 60-transition causal baseline estimates UP frequency before each forecast and clips extreme probabilities. A single chronological holdout is fast and interpretable but represents one market regime. Report uncertainty through probabilities and live delayed-label scores. This research service provides no guarantee of returns.

Use an untouched tail of up to 64 sessions. Purge the transition touching the first validation origin. Require at least 40 training cases, both classes, and 12 unseen validation labels. The fitted artifact must clear baseline Brier + 0.01 (allowing modest sampling noise); every replacement must also improve strictly on the incumbent on identical unseen dates. The manifest separates the fit cutoff from the later selection cutoff. Serving after selection uses the exact artifact evaluated. A rejected candidate leaves the incumbent and both immutable artifacts available.

The trainer archives the validated merged bars as canonical JSON under `training-data/<data_sha256>.json`. A candidate's `data_path` is relative to its session directory and appears in both its manifest and MLflow run parameters. The run also records the data hash, fit cutoff and selection cutoff. Identical inputs share the archive, and later corrections produce a new archive. Rejected runs retain their input and model artifacts. The received snapshot keeps its own event hash. Older seed manifests use the original DVC revisions for input recovery.

## Drift and operations

Compare recent 20-session means with the preceding 60 for returns, absolute returns and log volume. One reference standard deviation triggers an alert. Floors of 0.001 for return measures and 0.1 for log volume prevent tiny denominators. Twelve matured predictions with mean Brier at least 0.08 above the serving model’s validation Brier trigger a performance alert. These are engineering thresholds with limited power on short replays. A newly active alert type queues work. A model replacement resets the performance alert comparison. Persist blocked attempts until new data arrives. Replay always uses the policy frozen in `src/adapt.py`, and the promotion gate is fixed in `src/model.py`.

For offline experiments, `.env.example` lists the five optional `DRIFT_*` settings and their defaults. The recent and performance windows require positive integers. The reference window needs at least two observations. The shift threshold must be finite and positive, and the Brier margin must be between zero and one inclusive. Unset or empty values use the policy defaults. Run `docker compose run --rm --no-deps app python -m src.adapt` in offline mode to inspect input drift on the configured CSV. The diagnostic prints its policy, scores and alerts. Performance drift requires matured forecasts, which the CSV diagnostic lacks.

Use a single polling process, independent training/evidence workers, SQLite outboxes, and append-only operational records. The event identity, server-supplied target, immutable payload and receipt govern retries. Market snapshots can be corrected; archive originals before replacing their covered history. Data validation has its own evidence and abstention path. FINISHED settles outstanding outcomes on the final valid snapshot. Replay and offline have separate model state to prevent a prior session contaminating a new one.

## Debugging and verification

The global interpreter missed packages that were already available in the student's shared environment. Direct import checks avoided reinstalling them. The first DVC initialization attempted a read-only system cache. Pointing DVC_SITE_CACHE_DIR at a writable temp directory resolved it; a fresh clone then fetched both revisions. A benchmark measured roughly 2–5 ms per CPU fit. Earlier GPU discussion was a hypothesis until that check.

Use the portable run export in evidence/mlflow-runs.json together with the actual joblib files, manifests and Git revisions. The local MLflow SQLite DB and artifact tree are retained under runtime/offline. Dashboard provisioning and alert routing are defined in monitoring. Slack delivery evidence must come from the actual receiver. Add the exercise response and observed results only when the instructor issues it.

The student's baseline Docker build produced local app image `sha256:fa7446c03366cfbfe6ae23e748f63410b42ef464dedc1038c5e507602cb2b251`. The student observed four running services. The first curl reset while app health was starting. The app subsequently became healthy, `/ready` returned 200 and repeated `/metrics` requests returned 200. These observations apply to the baseline image before the later fixes.

## Model recovery

For manual recovery, keep the session's runtime mount and configuration. Stop the app and back up `./runtime`. Choose a previously verified passing run from the same session whose selection cutoff is at or before the next prediction origin. Replace the example run ID below with the selected manifest's MLflow run ID. The recovery command checks the archived input if present, then uses the normal publication function to verify the model and atomically replace `active.json`.

```sh
docker compose stop app
docker compose run --rm --no-deps -T app python - <<'PY'
import hashlib
import json

from src.agent import Agent
from src.model import publish

root = Agent.from_env().root
run_id = "replace-with-verified-run-id"
manifest = json.loads((root / "runs" / f"{run_id}.json").read_text())
if "data_path" in manifest:
    data = (root / manifest["data_path"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != manifest["data_sha256"]:
        raise SystemExit("Training data checksum mismatch")
publish(root, manifest)
print(manifest["model_version"])
PY
```

After recovery succeeds, start the app and check readiness once it is healthy. Confirm the returned model version matches the chosen manifest.

```sh
docker compose start app
curl -fsS http://127.0.0.1:8000/ready
```
