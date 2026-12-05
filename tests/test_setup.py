import asyncio
import os

from httpx import ASGITransport, AsyncClient

from src.agent import Agent
from src.api import create_app


def test_hosted_setup_activates_once_and_restores_after_restart(tmp_path, monkeypatch):
    asyncio.run(check_hosted_setup(tmp_path, monkeypatch))


async def check_hosted_setup(tmp_path, monkeypatch):
    env = {"ROLL_NO": "test", "DATA_MODE": "offline", "EVIDENCE_PATH": str(tmp_path)}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    code = "one-time-code-for-test-only"
    url = "https://instructor.example"
    monkeypatch.setenv("HOSTED_SETUP_CODE", code)
    monkeypatch.setenv("HOSTED_MARKET_API_URL", url)
    started = []
    monkeypatch.setattr(Agent, "start", lambda agent: started.append(agent.mode))
    payload = {"api_url": url, "token": "private-test-token", "session_id": "demo", "setup_code": code}
    path = tmp_path / "hosted-replay.json"

    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://setup.example") as client:
            assert (await client.get("/setup")).status_code == 200
            assert (await client.post("/setup", json=payload | {"setup_code": "wrong"})).status_code == 403
            assert (await client.post("/setup", json=payload | {"api_url": "https://another.example"})).status_code == 400
            invalid = await client.post("/setup", json=payload | {"session_id": "x" * 129})
            assert invalid.status_code == 422 and payload["token"] not in invalid.text
            assert not path.exists()
            assert (await client.post("/setup", json=payload)).json() == {"configured": True}
            assert (await client.post("/setup", json=payload)).status_code == 409
            assert (await client.get("/setup/status")).json() == {"configured": True, "can_activate": True, "state": "REPLAY"}
            assert os.stat(path).st_mode & 0o777 == 0o600
            assert code not in path.read_text()

    restarted = create_app()
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.agent.status()["state"] == "REPLAY"
        assert restarted.state.agent.ready()
    assert started == ["offline", "replay", "replay"]

def test_setup_page_can_wait_for_instructor_url(tmp_path, monkeypatch):
    async def check():
        app = create_app()
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="https://setup.example") as client:
                assert (await client.get("/setup")).status_code == 200
                state = (await client.get("/setup/status")).json()
                assert state == {"configured": False, "can_activate": False, "state": "OFFLINE"}
                response = await client.post("/setup", json={
                    "setup_code": "one-time-code-for-test-only", "api_url": "https://market.example",
                    "token": "dummy", "session_id": "test",
                })
                assert response.status_code == 503
    monkeypatch.setenv("ROLL_NO", "test")
    monkeypatch.setenv("DATA_MODE", "offline")
    monkeypatch.setenv("EVIDENCE_PATH", str(tmp_path))
    monkeypatch.setenv("HOSTED_SETUP_CODE", "one-time-code-for-test-only")
    monkeypatch.setenv("HOSTED_MARKET_API_URL", "")
    asyncio.run(check())
