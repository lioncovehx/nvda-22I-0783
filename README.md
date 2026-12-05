# NVDA Market Intelligence

This service estimates the probability that NVDA closes higher on the next trading session. The [instructor brief](ASSIGNMENT.md) defines the lab requirements and replay protocol.

**Instructor access:** [Open the live replay setup page](https://guess.theworkpc.com/setup). Enter the market API base URL and token. The app reads the session ID automatically.

## Operator quickstart

### Offline deployment

Run from the repository root with Git, Docker Engine, Docker Compose v2, Make and curl. The first build downloads the base and monitoring images and Python dependencies. The image verifies and restores the NVDA CSV from the packaged DVC object.

```sh
[ -e .env ] || (umask 077 && cp .env.example .env)
# Edit .env to set your ROLL_NO and DATA_MODE=offline.
docker compose up --build -d
docker compose ps
curl -fsS http://127.0.0.1:8000/ready
make test
make train
curl -fsSG --data-urlencode 'query=up{job="nvda"}' http://127.0.0.1:9090/api/v1/query
```

Compose reads the private, ignored `.env` directly. Keep real tokens and any Slack webhook in that file with mode `600`. Wait for the app to become healthy before checking readiness. Offline training reproduces the two chronological runs and publishes the passing model. Grafana's **NVDA replay operations** dashboard is at [localhost:3000](http://127.0.0.1:3000).

### Replay deployment

At the instructor's replay window, edit the private `.env` to set `DATA_MODE=replay`, `ROLL_NO`, `MARKET_API_URL` (the base URL) and `MARKET_API_TOKEN` to the issued settings. Leave `SESSION_ID` empty to discover it from the authenticated session endpoint. Start the built app with the updated configuration.

```sh
docker compose up -d --force-recreate app
curl -fsS http://127.0.0.1:8000/agent/status
```

The app runs one market poller and separate background workers for training and delivery. Missing or malformed bars can prevent a prediction, and distribution shifts can degrade probability quality. This research service estimates direction with uncertainty and provides no guarantee of returns.

The latency histogram measures from observing OPEN through completion of the first submission attempt. It includes fetching and validating the bars. Polling time, subsequent prediction retries and restart downtime are excluded.

The app polls automatically. `WAITING` awaits an OPEN release. `OPEN` validates the event data and submits a prediction or an abstention. When available, the original receipt is recorded in `last_receipt_id`. `CLOSED` and `FINISHED` allow pending receipt and evidence processing. Run a single replay app instance for the session. The optional `make train` command in replay evaluates the visible snapshot. The background worker handles automatic retraining and promotion.

| Local endpoint | Expected response and action |
| --- | --- |
| `GET /health` | Liveness. If unavailable, check `docker compose ps` and app logs. |
| `GET /ready` | 200 with the model version, or 503 if readiness checks fail. Check the dataset, active model and runtime mount if 503 persists. |
| `GET /agent/status` | State is `OFFLINE` or `REPLAY` before the first observed phase, then `WAITING`, `OPEN`, `CLOSED` or `FINISHED`. Last action is null initially, then `PREDICT`, `ABSTAIN` or `SUBMIT`. Check the model version, drift flag and last receipt when investigating progress. |
| `GET /prediction/latest` | Most recent attempted prediction or abstention, or 404 before the first attempt. Check status for receipt confirmation. |
| `GET /metrics` | Prometheus exposition for validation, drift, submissions, latency and retraining. Check Prometheus and Grafana after generating activity. |

### Local mock and recovery

For host development use a Python 3.12 virtual environment and install `requirements.txt` there with `python -m pip install -r requirements.txt`. Use the DVC CLI to restore `data/nvda.csv` from the packaged store.

```sh
dvc pull
python -m pytest -q
# Terminal 1
ROLL_NO=demo SESSION_ID=mock-session MARKET_API_TOKEN=mock-token DATASET_PATH=data/nvda.csv \
  python -m uvicorn --app-dir tests mock_market:create_mock --factory --port 8001
# Terminal 2
ROLL_NO=demo DATA_MODE=replay SESSION_ID=mock-session MARKET_API_TOKEN=mock-token \
  MARKET_API_URL=http://127.0.0.1:8001 DATASET_PATH=data/nvda.csv EVIDENCE_PATH="$(mktemp -d)" \
  python -m uvicorn src.api:app --port 8002
# Terminal 3. Repeat after the app observes each phase.
curl -fsS -X POST -H 'Authorization: Bearer mock-token' http://127.0.0.1:8001/mock/advance
curl -fsS http://127.0.0.1:8002/agent/status
```

The third advance exposes an invalid bar. Inspect the abstention and validation metrics before advancing to the corrected snapshot. Mock receipts and selection metrics describe development checks. Live replay and Slack delivery have separate evidence.

Compose mounts `./runtime` for local SQLite outboxes, model artifacts and lineage. Keep the mount and the same roll number, mode and session ID across restarts. Each new candidate run manifest under `sessions/<id>/runs/` points to `data_path` relative to the session directory. Its bytes hash to `data_sha256` even after the visible history changes. The manifest also records the model digest, MLflow run ID and fitting and selection dates. See the [manual model recovery procedure](DECISIONS.md#model-recovery).

### Seven-day deployment

The [AWS runbook](deploy/README.md) covers the EC2 host, HTTPS setup page and deployment workflow.

Run the four Compose services on one always-on Linux host with persistent disk. The app polls the instructor's market API and submits predictions and evidence over outbound HTTPS. Alertmanager also needs outbound HTTPS to Slack. Prometheus and Grafana stay on the same host. The Compose ports are bound to loopback. Use SSH port forwarding for operator inspection if the host is remote. Confirm with the instructor which endpoint or access method they expect if they request remote verification.

Keep the private `.env`, the `./runtime` bind mount and the named monitoring volumes on that host. Start from the submitted Git revision with `docker compose up --build -d`. Use offline mode to verify readiness before you receive the instructor's connection settings. Enable Docker at boot. Compose sets `restart: unless-stopped` to restart the services after a reboot. Verify the Compose services and `/ready` after recovery. Live mode needs the instructor’s URL and token. The app reads the session ID from the instructor’s API. Enable it through configuration when the instructor opens your assigned session. Keep only one listener running for a roll number and session.

GitHub hosts the source revision and Actions runs. GHCR stores the tested image. Neither service runs the unattended Compose stack. Retain the runtime data for evidence collection, including after a container replacement.
