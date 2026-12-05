import json

import pytest
import requests

from src import delivery


class Reply:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self.body = body
        self.headers = headers or {}

    def json(self):
        return self.body


def service(root):
    return delivery.Delivery(root, "001", "s1", "https://mock.invalid", "test-secret")


def payload(event="e1"):
    return dict(event_id=event, roll_no="001", session_id="s1", status="PREDICTED", probability_up=0.38)


def accepted(status=201):
    return Reply(status, {"receipt_id": "r1", "accepted_at": "2020-01-01T12:00:00Z", "status": "ACCEPTED"})


def test_restart_recovers_timeout_and_immutable_payload(monkeypatch, tmp_path):
    clock = [10.]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    received = []

    def post(url, **kw):
        assert kw["headers"]["Authorization"] == "Bearer test-secret"
        assert url.endswith("/v1/predictions")
        received.append(kw["data"])
        if len(received) == 1:
            raise requests.Timeout("reply lost")
        return accepted(200)

    monkeypatch.setattr(delivery.requests, "post", post)
    client = service(tmp_path)
    assert client.latest() is None
    client.queue_prediction(payload(), 11)
    assert client.flush_predictions() == 0
    assert client.last_receipt_id() is None
    restarted = service(tmp_path)
    assert restarted.prediction("e1") == payload()
    with pytest.raises(ValueError):
        restarted.queue_prediction(dict(payload(), probability_up=0.8), 11)
    clock[0] = 12.
    assert restarted.flush_predictions() == 0
    assert restarted.flush_predictions("e1", recover=True) == 1
    assert restarted.flush_predictions("e1", recover=True) == 0
    assert received[0] == received[1]
    assert restarted.last_receipt_id() == "r1"
    assert restarted.accepted_predictions() == [payload()]
    assert restarted.metrics() == {"predictions": {"PREDICTED": 1, "ABSTAINED": 0}, "submission_failures": 1}
    attempts = list(map(json.loads, (tmp_path / "predictions.jsonl").read_text().splitlines()))
    assert [a["attempt_no"] for a in attempts] == [1, 2]
    assert attempts[0]["http_status"] is None and attempts[0]["error"] == "Timeout"
    assert attempts[1]["receipt"]["receipt_id"] == "r1"
    assert "test-secret" not in str(attempts)


def test_evidence_rate_limit_deadline_and_dedup(monkeypatch, tmp_path):
    clock = [10.]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    responses = iter([Reply(429, headers={"Retry-After": "5"}), accepted()])
    seen = []

    def post(url, **kw):
        seen.append(kw["data"])
        assert url.endswith("/v1/agent-events")
        return next(responses)

    monkeypatch.setattr(delivery.requests, "post", post)
    client = service(tmp_path)
    args = ("e1", "DRIFT_CHECK", "CLEAR", "v1", {"score": .02}, "e1-drift")
    client.trace(*args)
    client.trace(*args)
    assert client.flush_evidence(20) == 0
    clock[0] += 4
    assert client.flush_evidence(20) == 0
    clock[0] += 1
    assert client.flush_evidence(14) == 0
    assert client.flush_evidence(20) == 1
    assert seen[0] == seen[1]
    assert len((tmp_path / "agent_events.jsonl").read_text().splitlines()) == 1
    assert len((tmp_path / "agent_receipts.jsonl").read_text().splitlines()) == 2


def test_offline_and_permanent_failure(monkeypatch, tmp_path):
    calls = []
    def post(url, **kw):
        calls.append(url)
        return Reply(422)

    monkeypatch.setattr(delivery.requests, "post", post)
    local = delivery.Delivery(tmp_path, "001", "")
    local.trace(None, "TRAIN", "COMPLETE", "v1", {})
    assert local.flush_evidence() == 0 and calls == []
    client = service(tmp_path)
    client.queue_prediction(payload(), delivery.time.time() + 60)
    assert client.flush_predictions() == 0
    assert client.flush_predictions() == 0
    assert len(calls) == 1


def test_crash_mid_request_preserves_audit_trail(monkeypatch, tmp_path):
    clock = [10.]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    client = service(tmp_path)
    client.queue_prediction(payload(), 100)
    monkeypatch.setattr(delivery.requests, "post", crash)
    with pytest.raises(KeyboardInterrupt):
        client.flush_predictions()
    clock[0] += 8
    monkeypatch.setattr(delivery.requests, "post", lambda *args, **kw: accepted(200))
    assert service(tmp_path).flush_predictions() == 1
    rows = list(map(json.loads, (tmp_path / "predictions.jsonl").read_text().splitlines()))
    assert rows[0]["error"] == "outcome unknown after interruption"
    assert rows[1]["receipt"]["receipt_id"] == "r1"


@pytest.mark.parametrize("status", [401, 403, 409, 422])
def test_terminal_prediction_responses_do_not_retry(monkeypatch, tmp_path, status):
    clock = [10.]
    calls = []
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])

    def post(*args, **kwargs):
        calls.append(kwargs["data"])
        return Reply(status)

    monkeypatch.setattr(delivery.requests, "post", post)
    client = service(tmp_path)
    client.queue_prediction(payload(), 12)
    assert client.flush_predictions("e1") == 0
    clock[0] = 13.
    assert service(tmp_path).flush_predictions(recover=True) == 0
    assert len(calls) == 1


def test_recovery_respects_cutoff_and_skips_never_attempted(monkeypatch, tmp_path):
    clock = [10.]
    calls = []
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])

    def post(*args, **kwargs):
        calls.append(kwargs["data"])
        return Reply(429, headers={"Retry-After": "5"}) if len(calls) == 1 else accepted(200)

    monkeypatch.setattr(delivery.requests, "post", post)
    client = service(tmp_path)
    client.queue_prediction(payload("unattempted"), 11)
    client.queue_prediction(payload(), 11)
    assert client.flush_predictions("e1") == 0
    restarted = service(tmp_path)
    clock[0] = 14.
    assert restarted.next_prediction_retry(20) == 15
    assert restarted.flush_predictions(recover=True, deadline_utc=20) == 0
    clock[0] = 15.
    assert restarted.next_prediction_retry(14) is None
    assert restarted.next_prediction_retry(15) is None
    assert restarted.flush_predictions(recover=True, deadline_utc=15) == 0
    assert restarted.flush_predictions(recover=True, deadline_utc=20) == 1
    assert restarted.flush_predictions(recover=True, deadline_utc=20) == 0
    assert calls == [calls[0], calls[0]]
