import hashlib
import json

import pytest
import requests

from src import model
from src.agent import Agent, load, save
from src.data import snapshot_hash
from test_model import alternating_history
from test_replay import market


def adaptation_scenario(passes):
    bars = alternating_history(114)
    for index, bar in enumerate(bars[100:]):
        bar["volume"] *= 100
        if not passes:
            close = 102 + index
            bar.update(open=close, high=close + 1, low=close - 1, close=close)
    return bars, 100, [1, 11, 12, 13]


@pytest.fixture
def seeded_agent(market):
    state, _ = market
    agent = Agent.from_env()
    bars, end, _ = state.scenario
    initial = bars[:end]
    incumbent, gate = model.train(initial, agent.root, snapshot_hash(initial))
    assert gate["passed"]
    model.publish(agent.root, incumbent)
    save(agent.root / "visible.json", initial)
    return agent, incumbent


@pytest.mark.parametrize("market, passes", [(adaptation_scenario(True), True),
                                            (adaptation_scenario(False), False)],
                         indirect=["market"], ids=["promotes", "rejects"])
def test_real_retraining_and_next_accepted_prediction(market, passes, seeded_agent):
    state, advance = market
    agent, incumbent = seeded_agent
    first = advance()
    agent.tick()
    agent.work()
    assert any(row["action"] == "TRAIN" and row["outcome"] == "BLOCKED"
               for row, _ in state.evidence.values())
    assert state.predictions[first["event_id"]][0]["drift_detected"]
    agent = Agent.from_env()
    for _ in range(3):
        later = advance()
        agent.tick()
        agent.work()

    observed = [row for row, _ in state.evidence.values() if row["event_id"] == first["event_id"]]
    drift = next(row for row in observed if row["action"] == "DRIFT_CHECK")
    assert "volume" in drift["details"]["new_alerts"]
    gate = next(row for row in observed if row["action"] == "QUALITY_CHECK")
    assert gate["details"]["trigger_evidence_id"] == drift["evidence_id"]
    assert gate["details"]["gate"]["passed"] == passes
    metrics = gate["details"]["gate"]["metrics"]
    assert metrics["validation_examples"] == 12
    candidate = load(agent.root / "runs" / (gate["details"]["mlflow_run_id"] + ".json"))
    assert candidate["data_sha256"] == gate["details"]["data_sha256"]
    assert hashlib.sha256((agent.root / candidate["data_path"]).read_bytes()).hexdigest() == candidate["data_sha256"]
    result = next(row for row in observed if row["action"] == ("PROMOTE" if passes else "REJECT"))
    assert result["details"]["candidate_sha256"] == candidate["model_sha256"]
    serving = candidate if passes else incumbent
    assert result["details"]["serving_sha256"] == serving["model_sha256"]
    payload, receipt = state.predictions[later["event_id"]]
    assert payload["status"] == "PREDICTED" and receipt["status"] == "ACCEPTED"
    assert payload["model_sha256"] == load(agent.active)["model_sha256"] == serving["model_sha256"]


FINAL_SCENARIO = (alternating_history(113), 100, list(range(1, 13)))


@pytest.mark.parametrize("market, lose_receipt", [(FINAL_SCENARIO, False), (FINAL_SCENARIO, True)],
                         indirect=["market"], ids=["final-settlement", "late-receipt"])
def test_final_matured_loss_has_released_event_and_disposition(market, lose_receipt, seeded_agent, monkeypatch):
    state, advance = market
    agent, incumbent = seeded_agent
    monkeypatch.setattr(model, "predict", lambda bars, *_: float(bars[-1]["close"] > 100))
    original_send = requests.Session.send

    def send(session, prepared, **kwargs):
        response = original_send(session, prepared, **kwargs)
        if lose_receipt and prepared.url.endswith("/v1/predictions") and response.status_code == 201:
            if json.loads(prepared.body)["event_id"] == "evt-12":
                raise requests.ConnectionError("mock lost acceptance response")
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    for _ in range(12):
        last = advance()
        agent.tick()
    assert last["event_id"] == "evt-12"
    assert not agent.status()["drift_detected"]
    advance()
    agent.tick()
    if lose_receipt:
        with agent.delivery._db() as db:
            db.execute("UPDATE outbox SET next_try=0 WHERE kind='prediction' AND id='evt-12'")
        agent.tick()
    agent.work()
    assert agent.status()["state"] == "FINISHED"
    assert len(state.predictions) == 12
    last_outcome = load(agent.root / "outcomes.json")["evt-12"]
    assert last_outcome["model_sha256"] == incumbent["model_sha256"] and last_outcome["brier"] == 1.0
    observed = [row for row, _ in state.evidence.values()]
    drift = [row for row in observed if "performance" in row["details"].get("new_alerts", [])
             and row["action"] == "DRIFT_CHECK"]
    assert len(drift) == 1 and drift[0]["event_id"] == "evt-12"
    stats = drift[0]["details"]
    assert stats["settlement"] == ("RECOVERED_RECEIPT" if lose_receipt else "FINISHED")
    assert stats["matured_losses"] == 12 and stats["recent_brier"] == 1.0
    assert stats["model_sha256"] == incumbent["model_sha256"]
    linked = [row for row in observed if row["details"].get("trigger_evidence_id") == drift[0]["evidence_id"]]
    assert all(row["event_id"] == "evt-12" for row in linked)
    assert any(row["action"] in ("PROMOTE", "REJECT") for row in linked)
