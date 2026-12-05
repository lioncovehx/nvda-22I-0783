import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
import requests

from mock_market import create_mock
from src.agent import Agent
from src.api import create_app


@pytest.fixture
def market(tmp_path, monkeypatch):
    dataset = Path("data/nvda.csv")
    if not dataset.exists():
        dataset = Path("/data/nvda.csv")
    for name, value in dict(ROLL_NO="demo", SESSION_ID="mock-session",
                            MARKET_API_TOKEN="mock-token", MARKET_API_URL="http://mock-market",
                            DATA_MODE="replay", DATASET_PATH=str(dataset), EVIDENCE_PATH=str(tmp_path)).items():
        monkeypatch.setenv(name, value)
    mock = create_mock()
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
