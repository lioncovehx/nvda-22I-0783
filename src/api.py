"""Local inspection API. Replay credentials stay inside the agent."""
from collections import Counter
from contextlib import asynccontextmanager
import json
import math

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response


def _metrics(agent):
    delivery = agent.delivery
    totals = delivery.metrics()
    retrains = Counter()
    validation_failures = 0
    bounds = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 90)
    latencies = delivery.prediction_latencies()
    path = delivery.root / "agent_events.jsonl"
    if path.exists():
        with path.open(encoding="utf-8") as traces:
            for line in traces:
                if not line.endswith("\n"):
                    break  # A writer can be appending the final record during a scrape.
                event = json.loads(line)
                if (event["roll_no"], event["session_id"]) != delivery.scope:
                    continue
                action, outcome = event["action"], event["outcome"]
                if action == "VALIDATE" and outcome == "INVALID":
                    validation_failures += 1
                elif action == "PROMOTE":
                    retrains["promoted"] += 1
                elif action == "REJECT":
                    retrains["rejected"] += 1
                elif action == "TRAIN" and outcome == "FAILED":
                    retrains["failed"] += 1
                if action in ("PREDICT", "ABSTAIN"):
                    # Keep samples from traces created before first-attempt timing was persisted in SQLite.
                    latency = event["details"].get("latency_seconds")
                    if isinstance(latency, (int, float)) and math.isfinite(latency) and latency >= 0:
                        latencies.append(latency)

    lines = ["# TYPE nvda_predictions_total counter"]
    for status in ("PREDICTED", "ABSTAINED"):
        lines.append(f'nvda_predictions_total{{status="{status}"}} {totals["predictions"][status]}')
    lines.extend([
        "# TYPE nvda_data_validation_failures_total counter",
        f"nvda_data_validation_failures_total {validation_failures}",
        "# TYPE nvda_drift_detected gauge",
        f'nvda_drift_detected {int(bool(agent.status()["drift_detected"]))}',
        "# TYPE nvda_submission_failures_total counter",
        f'nvda_submission_failures_total {totals["submission_failures"]}',
        "# TYPE nvda_model_retrains_total counter",
    ])
    for outcome in ("promoted", "rejected", "failed"):
        lines.append(f'nvda_model_retrains_total{{outcome="{outcome}"}} {retrains[outcome]}')
    lines.append("# TYPE nvda_prediction_latency_seconds histogram")
    for bound in bounds:
        count = sum(latency <= bound for latency in latencies)
        lines.append(f'nvda_prediction_latency_seconds_bucket{{le="{bound}"}} {count}')
    lines.extend([
        f'nvda_prediction_latency_seconds_bucket{{le="+Inf"}} {len(latencies)}',
        f"nvda_prediction_latency_seconds_count {len(latencies)}",
        f"nvda_prediction_latency_seconds_sum {sum(latencies, 0.0)}",
    ])
    return "\n".join(lines) + "\n"


def _from_env():
    from .agent import Agent
    return Agent.from_env()


def create_app(agent_factory=_from_env):
    @asynccontextmanager
    async def lifespan(app):
        agent = agent_factory()
        app.state.agent = agent
        agent.start()
        try:
            yield
        finally:
            agent.stop()

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    def health(request: Request):
        return {"status": "ok", "roll_no": request.app.state.agent.delivery.roll_no}

    @app.get("/ready")
    def ready(request: Request):
        agent = request.app.state.agent
        is_ready = agent.ready()
        return JSONResponse({"ready": is_ready, "model_version": agent.status()["model_version"]},
                            status_code=200 if is_ready else 503)

    @app.get("/prediction/latest")
    def latest(request: Request):
        payload = request.app.state.agent.delivery.latest()
        if payload is None:
            raise HTTPException(status_code=404, detail="No prediction attempted")
        return payload

    @app.get("/agent/status")
    def status(request: Request):
        return request.app.state.agent.status()

    @app.get("/metrics")
    def metrics(request: Request):
        return Response(_metrics(request.app.state.agent), media_type="text/plain; version=0.0.4; charset=utf-8")

    return app


app = create_app()
