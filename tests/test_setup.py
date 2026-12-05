import asyncio
import os
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest
import requests

from src.agent import Agent
from src.api import create_app
from src.hosted_http import PublicHTTPSAdapter


def test_hosted_setup_validates_replay_and_accepts_a_later_session(tmp_path, monkeypatch):
    asyncio.run(check_hosted_setup(tmp_path, monkeypatch))


async def check_hosted_setup(tmp_path, monkeypatch):
    env = {"ROLL_NO": "test", "DATA_MODE": "offline", "EVIDENCE_PATH": str(tmp_path)}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    url = "https://instructor.example"
    monkeypatch.setenv("HOSTED_SETUP_ENABLED", "true")
    started = []
    monkeypatch.setattr(Agent, "start", lambda agent: started.append(agent.mode))
    payload = {"api_url": url, "token": "private-test-token"}
    server_session = "demo"

    def verify(_client, endpoint, *, headers, timeout, allow_redirects):
        response = requests.Response()
        response.status_code = 200 if headers["Authorization"] == "Bearer private-test-token" else 401
        assert endpoint == url + "/v1/session" and not allow_redirects
        return SimpleNamespace(status_code=response.status_code, raise_for_status=response.raise_for_status,
                               json=lambda: {"session_id": server_session, "symbol": "NVDA",
                                             "mode": "REPLAY", "phase": "WAITING"})

    monkeypatch.setattr("src.setup.HostedHTTP.get", verify)
    path = tmp_path / "hosted-replay.json"

    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://setup.example") as client:
            page = await client.get("/setup")
            assert page.status_code == 200 and 'name="api_url"' in page.text and 'session_id' not in page.text and 'setup_code' not in page.text
            assert (await client.get("/setup/status")).json() == {
                "configured": False, "can_activate": True, "state": "OFFLINE"}
            assert (await client.post("/setup", json=payload | {"token": "wrong"})).status_code == 400
            assert (await client.post("/setup", json=payload | {"api_url": "http://instructor.example"})).status_code == 400
            invalid = await client.post("/setup", json=payload | {"api_url": "x" * 513})
            assert invalid.status_code == 422 and payload["token"] not in invalid.text
            assert not path.exists()
            assert (await client.post("/setup", json=payload)).json() == {"configured": True}
            assert (await client.post("/setup", json=payload)).status_code == 409
            assert (await client.get("/setup/status")).json() == {
                "configured": True, "can_activate": False, "state": "REPLAY"}
            assert os.stat(path).st_mode & 0o777 == 0o600
            app.state.agent.saved.update(phase="FINISHED", cutoff="2099-01-01T00:00:00Z")
            assert (await client.post("/setup", json=payload)).status_code == 409
            app.state.agent.saved["cutoff"] = "2000-01-01T00:00:00Z"
            assert (await client.get("/setup/status")).json()["can_activate"]
            server_session = "second-session"
            assert (await client.post("/setup", json=payload)).status_code == 200

    restarted = create_app()
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.agent.status()["state"] == "REPLAY"
        assert restarted.state.agent.ready()
        assert restarted.state.agent.url == url
        assert restarted.state.agent.delivery.base_url == url
        assert restarted.state.agent.session == "second-session"
    assert started == ["offline", "replay", "replay", "replay"]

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
