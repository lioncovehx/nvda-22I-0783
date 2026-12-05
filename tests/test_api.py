import asyncio
from types import SimpleNamespace

from fastapi import HTTPException, Request
import pytest

from src.api import create_app
from src.delivery import Delivery


def test_inspection_and_metrics(tmp_path):
    asyncio.run(check_endpoints(tmp_path))


async def check_endpoints(tmp_path):
    store = Delivery(tmp_path, "007", "replay")
    previous = Delivery(tmp_path, "007", "previous")
    previous.trace("e", "VALIDATE", "INVALID", None, {})
    startup = []
    agent = SimpleNamespace(delivery=store, ready=lambda: False,
                            start=lambda: startup.append("start"), stop=lambda: startup.append("stop"),
                            status=lambda: {"roll_no": "007", "last_event_id": None, "state": "WAITING",
                                            "last_action": None, "model_version": None,
                                            "drift_detected": True, "last_receipt_id": None})

    app = create_app(lambda: agent)
    routes = {route.path: route.endpoint for route in app.routes if hasattr(route, "endpoint")}
    request = Request({"type": "http", "app": app})
    async with app.router.lifespan_context(app):
        assert startup == ["start"]
        assert routes["/health"](request) == {"status": "ok", "roll_no": "007"}
        assert routes["/agent/status"](request) == agent.status()
        assert routes["/ready"](request).status_code == 503
        agent.ready = lambda: True
        assert routes["/ready"](request).status_code == 200
        with pytest.raises(HTTPException) as error:
            routes["/prediction/latest"](request)
        assert error.value.status_code == 404
        assert "nvda_data_validation_failures_total 0\n" in routes["/metrics"](request).body.decode()
        for event_id, action, outcome, details in [
            ("e1", "VALIDATE", "INVALID", {}), ("e1", "ABSTAIN", "OK", {"latency_seconds": .5}),
            ("e2", "PREDICT", "OK", {"latency_seconds": 2}), ("e2", "PROMOTE", "OK", {}),
            ("e3", "REJECT", "FAILED", {}), ("e4", "TRAIN", "FAILED", {}),
        ]:
            store.trace(event_id, action, outcome, "v1", details)

        metrics = routes["/metrics"](request)
        assert "version=0.0.4" in metrics.headers["content-type"]
        for sample in (
            'nvda_predictions_total{status="ABSTAINED"} 0', "nvda_submission_failures_total 0",
            "nvda_data_validation_failures_total 1", "nvda_drift_detected 1",
            'nvda_model_retrains_total{outcome="promoted"} 1', 'nvda_model_retrains_total{outcome="failed"} 1',
            'nvda_model_retrains_total{outcome="rejected"} 1', 'nvda_prediction_latency_seconds_bucket{le="0.5"} 1',
            'nvda_prediction_latency_seconds_bucket{le="+Inf"} 2', "nvda_prediction_latency_seconds_count 2",
            "nvda_prediction_latency_seconds_sum 2.5",
        ):
            assert sample in metrics.body.decode().splitlines()
    assert startup == ["start", "stop"]
