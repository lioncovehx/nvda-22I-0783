import asyncio
import os

from httpx import ASGITransport, AsyncClient
import pytest
import requests

from src.agent import Agent
from src.api import create_app
from src.hosted_http import PublicHTTPSAdapter


def test_hosted_setup_activates_once_and_restores_after_restart(tmp_path, monkeypatch):
    asyncio.run(check_hosted_setup(tmp_path, monkeypatch))


async def check_hosted_setup(tmp_path, monkeypatch):
    env = {"ROLL_NO": "test", "DATA_MODE": "offline", "EVIDENCE_PATH": str(tmp_path)}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    code = "one-time-code-for-test-only"
    url = "https://instructor.example"
    monkeypatch.setenv("HOSTED_SETUP_CODE", code)
    address = ("93.184.216.34", 443)
    monkeypatch.setattr("src.hosted_http.socket.getaddrinfo",
                        lambda host, *args, **kwargs: [(None, None, None, "", address)]
                        if host == "instructor.example" else [(None, None, None, "", ("127.0.0.1", 443))])
    started = []
    monkeypatch.setattr(Agent, "start", lambda agent: started.append(agent.mode))
    payload = {"api_url": url, "token": "private-test-token", "session_id": "demo", "setup_code": code}
    path = tmp_path / "hosted-replay.json"

    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://setup.example") as client:
            page = await client.get("/setup")
            assert page.status_code == 200 and 'name="api_url"' in page.text
            assert (await client.get("/setup/status")).json() == {"configured": False, "state": "OFFLINE"}
            assert (await client.post("/setup", json=payload | {"setup_code": "wrong"})).status_code == 403
            assert (await client.post("/setup", json=payload | {"api_url": "https://another.example"})).status_code == 400
            invalid = await client.post("/setup", json=payload | {"session_id": "x" * 129})
            assert invalid.status_code == 422 and payload["token"] not in invalid.text
            assert not path.exists()
            assert (await client.post("/setup", json=payload)).json() == {"configured": True}
            assert (await client.post("/setup", json=payload)).status_code == 409
            assert (await client.get("/setup/status")).json() == {"configured": True, "state": "REPLAY"}
            assert os.stat(path).st_mode & 0o777 == 0o600
            assert code not in path.read_text()

    restarted = create_app()
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.agent.status()["state"] == "REPLAY"
        assert restarted.state.agent.ready()
        assert restarted.state.agent.url == url
        assert restarted.state.agent.delivery.base_url == url
    assert started == ["offline", "replay", "replay"]

def test_hosted_transport_rechecks_dns_and_preserves_tls_identity(monkeypatch):
    address = ["93.184.216.34"]
    monkeypatch.setattr("src.hosted_http.socket.getaddrinfo",
                        lambda *args, **kwargs: [(None, None, None, "", (address[0], 443))])
    adapter = PublicHTTPSAdapter()
    pools = []
    monkeypatch.setattr(adapter.poolmanager, "connection_from_host", lambda **kwargs: pools.append(kwargs))
    request = requests.Request("GET", "https://instructor.example/v1/bars?limit=750").prepare()
    adapter.get_connection_with_tls_context(request, True)
    assert pools[0]["host"] == "93.184.216.34"
    assert pools[0]["pool_kwargs"]["server_hostname"] == "instructor.example"
    assert pools[0]["pool_kwargs"]["assert_hostname"] == "instructor.example"
    assert request.headers["Host"] == "instructor.example"
    address[0] = "169.254.169.254"
    with pytest.raises(requests.exceptions.ConnectionError):
        adapter.get_connection_with_tls_context(request, True)
    assert len(pools) == 1
