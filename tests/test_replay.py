import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

import httpx
import pytest
import requests
from fastapi import Request

from mock_market import create_mock
from src.agent import Agent
from src.api import create_app


@pytest.fixture
def market(tmp_path, monkeypatch, request):
    dataset = Path("data/nvda.csv")
    if not dataset.exists():
        dataset = Path("/data/nvda.csv")
    for name, value in dict(ROLL_NO="demo", SESSION_ID="mock-session",
                            MARKET_API_TOKEN="mock-token", MARKET_API_URL="http://mock-market",
                            DATA_MODE="replay", DATASET_PATH=str(dataset), EVIDENCE_PATH=str(tmp_path)).items():
        monkeypatch.setenv(name, value)
    mock = create_mock(scenario=getattr(request, "param", None))
    transport = httpx.ASGITransport(app=mock)
    async def request(method, url, headers, body=None):
        async with httpx.AsyncClient(transport=transport, base_url="http://mock-market") as client:
            return await client.request(method, url, headers=headers, content=body)

    def send(_session, prepared, **_kwargs):
        assert urlsplit(prepared.url).netloc == "mock-market"
        result = asyncio.run(request(prepared.method, prepared.url, dict(prepared.headers), prepared.body))
        response = requests.Response()
        response.status_code = result.status_code
        response.headers.update(result.headers)
        response._content = result.content
        response.url = prepared.url
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    def advance():
        response = asyncio.run(request("POST", "/mock/advance", {"Authorization": "Bearer mock-token"}))
        response.raise_for_status()
        return response.json()
    return mock.state, advance


def test_replay_lifecycle_with_local_market(tmp_path, market):
    state, advance = market
    agent = Agent.from_env()
    assert agent.ready()
    agent.tick()
    assert not state.predictions
    advance()
    state.mismatch = True
    agent.tick()
    assert not state.predictions
    state.mismatch = False
    agent.tick()
    first = state.predictions["evt-1"][0]
    assert first["status"] == "PREDICTED"
    assert first["direction"] == ("UP" if first["probability_up"] > 0.5 else "DOWN")

    agent = Agent.from_env()
    agent.tick()
    agent.work()
    assert len(state.predictions) == 1
    assert agent.status()["last_receipt_id"] == "mock-evt-1"

    advance()  # CLOSED
    agent.tick()
    advance()  # invalid latest close
    agent.tick()
    assert state.predictions["evt-2"][0]["reason_code"] == "INVALID_DATA"
    advance()  # repaired snapshot
    agent.tick()
    assert state.predictions["evt-3"][0]["status"] == "PREDICTED"
    advance()  # final target becomes visible
    agent.tick()
    agent.work()

    settled = json.loads((agent.root / "outcomes.json").read_text())
    assert {x["event_id"]:x["truth"] for x in settled.values()} == {"evt-1":0, "evt-3":1}
    raw = [json.loads(p.read_text()) for p in (agent.root / "snapshots").glob("*.json")]
    assert any(item["bars"][-1]["close"] is None for item in raw)
    assert agent.status()["state"] == "FINISHED"
    actions = [body for body, _ in state.evidence.values()]
    assert {x["event_id"] for x in actions if x["action"] == "DRIFT_CHECK"} == {"evt-1", "evt-2", "evt-3"}
    attempts = [json.loads(line) for line in (tmp_path / "predictions.jsonl").read_text().splitlines()]
    assert [item["receipt"]["receipt_id"] for item in attempts] == ["mock-evt-1", "mock-evt-2", "mock-evt-3"]
    assert (tmp_path / "agent_receipts.jsonl").is_file()


@pytest.mark.parametrize("retry_after_finished", [False, True])
def test_replay_recovers_lost_receipt_across_event_rollover(
    tmp_path, market, monkeypatch, retry_after_finished,
):
    state, advance = market
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    send = requests.Session.send
    received = []
    session_polls = []

    def lose_first_receipt(client, request, **kwargs):
        response = send(client, request, **kwargs)
        if request.path_url == "/v1/session":
            session_polls.append(state.index)
        if request.path_url == "/v1/predictions":
            received.append((json.loads(request.body)["event_id"], request.body, response.status_code))
            if len(received) == 1:
                assert response.status_code == 201
                raise requests.Timeout("receipt lost")
        return response

    monkeypatch.setattr(requests.Session, "send", lose_first_receipt)
    first_release = advance()
    agent = Agent.from_env()
    agent.tick()
    assert set(state.predictions) == {"evt-1"}
    assert agent.delivery.last_receipt_id() is None

    advance()  # Skip the CLOSED poll for event 1.
    advance()
    if not retry_after_finished:
        clock[0] += 2
    agent = Agent.from_env()
    agent.tick()
    assert received[1][::2] == ("evt-2", 201)
    if retry_after_finished:
        assert len(received) == 2
    else:
        assert received[2] == ("evt-1", received[0][1], 200)

    advance()
    advance()
    if retry_after_finished:
        state.evidence_cutoff = None
    agent.tick()
    assert agent.status()["state"] == "FINISHED"
    cutoff = agent.saved["cutoff"]
    if retry_after_finished:
        assert len(received) == 2
        assert datetime.fromisoformat(cutoff).timestamp() == pytest.approx(clock[0] + 600)
        clock[0] = datetime.fromisoformat(first_release["deadline_utc"]).timestamp() + 1
    polls = session_polls[:]
    agent = Agent.from_env()
    if retry_after_finished:
        def interrupt_settlement(*args, **kwargs):
            raise RuntimeError("interrupted after saving receipt")

        monkeypatch.setattr(agent, "_settle_released", interrupt_settlement)
        with pytest.raises(RuntimeError, match="after saving receipt"):
            agent.tick()
        agent = Agent.from_env()
    agent.tick()
    agent.tick()
    agent.work()

    assert agent.saved["cutoff"] == cutoff
    assert received[2] == ("evt-1", received[0][1], 200)
    assert len(received) == 3
    assert session_polls == polls
    assert set(state.predictions) == {"evt-1", "evt-2"}
    submit = [body for body, _ in state.evidence.values() if body["action"] == "SUBMIT"]
    assert [(body["event_id"], body["details"]["receipt_id"]) for body in submit] == [
        ("evt-2", "mock-evt-2"), ("evt-1", "mock-evt-1")
    ]
    attempts = [json.loads(line) for line in (tmp_path / "predictions.jsonl").read_text().splitlines()]
    assert [a["receipt"]["receipt_id"] for a in attempts if a["receipt"]] == ["mock-evt-2", "mock-evt-1"]
    settled = json.loads((agent.root / "outcomes.json").read_text())
    assert {o["event_id"]: o["truth"] for o in settled.values()} == {"evt-1": 0}
    app = create_app()
    app.state.agent = Agent.from_env()
    request = Request({"type": "http", "app": app})
    routes = {route.path: route.endpoint for route in app.routes}
    assert routes["/prediction/latest"](request)["event_id"] == "evt-1"
    assert routes["/agent/status"](request)["last_receipt_id"] == "mock-evt-1"


def test_retry_before_next_poll_and_first_attempt_latency(market, monkeypatch):
    state, advance = market
    advance()
    wall_start = time.time()
    elapsed = [0.0]
    monkeypatch.setattr(time, "time", lambda: wall_start + elapsed[0])
    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])
    state.deadline = datetime.fromtimestamp(wall_start + 6, timezone.utc).isoformat()
    send = requests.Session.send
    polls = []
    posts = []

    def delayed_send(client, request, **kwargs):
        if request.path_url == "/v1/session":
            polls.append(elapsed[0])
            elapsed[0] += 2
        elif request.path_url.startswith("/v1/bars?"):
            elapsed[0] += .5
        elif request.path_url == "/v1/predictions":
            posts.append((elapsed[0], request.body, kwargs["timeout"]))
            if len(posts) == 1:
                elapsed[0] += 1.25
                response = requests.Response()
                response.status_code = 503
                response.headers["Retry-After"] = "1"
                return response
        response = send(client, request, **kwargs)
        if request.path_url == "/v1/session":
            response._content = json.dumps(dict(response.json(), poll_seconds=5)).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", delayed_send)
    agent = Agent.from_env()
    agent.tick()
    assert state.predictions == {}
    assert agent.interval == 5

    class RetryWake:
        def clear(self):
            pass

        def wait(self, delay):
            if delay is None:
                agent.halt.set()
            else:
                elapsed[0] += delay

    agent.retry_wake = RetryWake()
    agent._retry_predictions()
    assert polls == [0.0]
    assert [p[0] for p in posts] == [2.5, 4.75]
    assert posts[1][1] == posts[0][1]
    assert posts[1][2] == pytest.approx(1.25)
    assert state.predictions["evt-1"][1]["status"] == "ACCEPTED"

    app = create_app()
    app.state.agent = Agent.from_env()
    request = Request({"type": "http", "app": app})
    metrics = next(route.endpoint for route in app.routes if route.path == "/metrics")(request).body.decode()
    assert "nvda_prediction_latency_seconds_count 1\n" in metrics
    assert "nvda_prediction_latency_seconds_sum 1.75\n" in metrics


@pytest.mark.parametrize("retry_after", [1, 5])
def test_transient_snapshot_retry_respects_event_deadline(market, monkeypatch, retry_after):
    state, advance = market
    advance()
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    state.deadline = datetime.fromtimestamp(now[0] + 3, timezone.utc).isoformat()
    send = requests.Session.send
    timeouts = []

    def rate_limit_snapshot(client, request, **kwargs):
        if request.path_url.startswith("/v1/bars?"):
            timeouts.append(kwargs["timeout"])
            if len(timeouts) == 1:
                response = requests.Response()
                response.status_code = 429
                response.headers["Retry-After"] = str(retry_after)
                return response
        return send(client, request, **kwargs)

    monkeypatch.setattr(requests.Session, "send", rate_limit_snapshot)
    agent = Agent.from_env()

    def wait(delay):
        now[0] += delay

    monkeypatch.setattr(agent.halt, "wait", wait)
    if retry_after == 1:
        agent.tick()
        assert timeouts == pytest.approx([3, 2])
        assert set(state.predictions) == {"evt-1"}
    else:
        with pytest.raises(requests.HTTPError):
            agent.tick()
        assert timeouts == pytest.approx([3])
        assert state.predictions == {}


def test_replay_app_startup_polls_automatically(market):
    state, advance = market
    advance()
    app = create_app()
    async def observe():
        async with app.router.lifespan_context(app):
            for _ in range(100):
                if app.state.agent.status()["last_receipt_id"]:
                    break
                await asyncio.sleep(0.05)
            assert app.state.agent.status()["last_receipt_id"] == "mock-evt-1"
            assert state.predictions["evt-1"][0]["status"] == "PREDICTED"
    asyncio.run(observe())


def test_offline_app_makes_no_requests(market, monkeypatch):
    monkeypatch.setenv("DATA_MODE", "offline")
    calls = []
    monkeypatch.setattr(requests.Session, "send", lambda *args, **kwargs: calls.append(args))
    app = create_app()
    async def observe():
        async with app.router.lifespan_context(app):
            agent = app.state.agent
            assert agent.ready()
            assert not agent.threads
            agent.tick()
            agent.work()
    asyncio.run(observe())
    assert not calls


def test_env_replay_discovers_session_from_instructor(market, monkeypatch):
    state, advance = market
    monkeypatch.delenv("SESSION_ID")
    agent = Agent.from_env()
    assert agent.session == "mock-session"
    assert agent.delivery.session_id == agent.session

    advance()
    agent.tick()
    payload, receipt = state.predictions["evt-1"]
    assert payload["session_id"] == agent.session
    assert receipt["status"] == "ACCEPTED"
    assert Agent.from_env().root == agent.root
