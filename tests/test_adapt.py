from datetime import date, timedelta
import json

import pytest

from src import adapt
from src.agent import Agent
from src.delivery import Delivery
from src.model import InsufficientData


def history(n, high_volume_after):
    return [dict(date=(date(2020, 1, 1) + timedelta(days=i)).isoformat(),
                 open=100, high=101, low=99, close=100,
                 volume=100 if i < high_volume_after else 10000)
            for i in range(n)]


def manifest(version, passed=True):
    return dict(model_version=version, model_sha256=version, model_path=version,
                data_version="snapshot", data_sha256="snapshot", trained_through="2020-04-01",
                mlflow_run_id="run", gate={"passed": passed, "last_target": "2020-04-02"}, metrics={"brier": 0.2})


@pytest.mark.parametrize("passed", [True, False])
def test_block_resume_and_keep_single_decision(tmp_path, monkeypatch, passed):
    delivery = Delivery(tmp_path, "test", "replay")
    root = tmp_path / "models"
    a = adapt.Adapter(root, delivery)
    active = root / "active.json"
    incumbent = manifest("incumbent")
    active.write_text(json.dumps(incumbent))
    calls = []

    def train(bars, path, version, old):
        assert old["model_version"] == "incumbent"
        calls.append(len(bars))
        if len(calls) == 1:
            raise InsufficientData("12 labels required")
        candidate = manifest("candidate", passed)
        return candidate, candidate["gate"]

    monkeypatch.setattr(adapt.model, "train", train)
    monkeypatch.setattr(adapt.model, "publish", lambda _, m: active.write_text(json.dumps(m)))
    assert a.observe("one", history(81, 61), {}, incumbent)
    assert a.observe("one", history(81, 61), {}, incumbent)
    assert a.work() and not a.work()
    a = adapt.Adapter(root, delivery)
    assert not a.work()
    assert a.observe("two", history(82, 61), {}, incumbent)
    assert a.work() and not a.work()
    assert calls == [81, 82]
    assert json.loads(active.read_text())["model_version"] == ("candidate" if passed else "incumbent")
    logs = [json.loads(line) for line in (tmp_path / "agent_events.jsonl").read_text().splitlines()]
    assert sum(r["action"] == "DRIFT_CHECK" for r in logs) == 2
    assert sum(r["action"] == "RETRAIN_REQUESTED" for r in logs) == 1
    assert any(r["outcome"] == "BLOCKED" for r in logs)
    last = logs[-1]
    assert last["action"] == ("PROMOTE" if passed else "REJECT")
    assert last["event_id"] == "one"
    assert last["details"]["old_model_sha256"] == "incumbent"
    assert last["details"]["serving_sha256"] == ("candidate" if passed else "incumbent")


def test_performance_alert_requires_matured_sample():
    bars = history(90, 100)
    assert not adapt.drift_stats(bars, [1.0] * 11, manifest("old"))["alerts"]
    assert adapt.drift_stats(bars, [1.0] * 12, manifest("old"))["alerts"] == ["performance"]


def test_agent_uses_development_drift_settings_and_frozen_replay_policy(tmp_path):
    env = dict(ROLL_NO="test", EVIDENCE_PATH=str(tmp_path), DRIFT_RECENT_WINDOW="3",
               DRIFT_REFERENCE_WINDOW="4", DRIFT_SHIFT_THRESHOLD="20",
               DRIFT_PERFORMANCE_WINDOW="3", DRIFT_BRIER_MARGIN="0.5")
    bars = history(8, 5)
    incumbent = manifest("old")
    outcomes = {
        str(i): dict(event_id=str(i), target_date=bars[i]["date"], model_sha256="old", brier=loss)
        for i, loss in enumerate([0.1, 0.7, 0.8, 0.9])
    }

    offline = Agent(env)
    assert offline.adapter.observe("offline-check", bars, outcomes, incumbent)
    replay = Agent(dict(env, DATA_MODE="replay", MARKET_API_URL="http://mock.local",
                        MARKET_API_TOKEN="local-token", SESSION_ID="test-session"))
    assert not replay.adapter.observe("replay-check", bars, outcomes, incumbent)

    logs = [json.loads(line) for line in (tmp_path / "agent_events.jsonl").read_text().splitlines()]
    local, frozen = [row["details"] for row in logs if row["action"] == "DRIFT_CHECK"]
    assert local["alerts"] == ["volume", "performance"]
    assert local["recent_brier"] == pytest.approx(0.8)
    keys = ("recent_window", "reference_window", "shift_threshold", "performance_window", "brier_margin")
    assert [local[key] for key in keys] == [3, 4, 20.0, 3, 0.5]
    assert [frozen[key] for key in keys] == [20, 60, 1.0, 12, 0.08]


@pytest.mark.parametrize(("key", "value"), [
    ("DRIFT_RECENT_WINDOW", "2.5"),
    ("DRIFT_REFERENCE_WINDOW", "1"),
    ("DRIFT_SHIFT_THRESHOLD", "inf"),
    ("DRIFT_PERFORMANCE_WINDOW", "0"),
    ("DRIFT_BRIER_MARGIN", "1.1"),
])
def test_invalid_drift_settings_are_rejected_offline_and_ignored_in_replay(tmp_path, key, value):
    env = dict(ROLL_NO="test", EVIDENCE_PATH=str(tmp_path), **{key: value})
    with pytest.raises(ValueError, match=key):
        Agent(env)
    replay = Agent(dict(env, DATA_MODE="replay", MARKET_API_URL="http://mock.local",
                        MARKET_API_TOKEN="local-token", SESSION_ID="test-session"))
    assert replay.adapter.policy == adapt.FROZEN_DRIFT_POLICY


def test_performance_uses_only_latest_losses_for_the_serving_artifact(tmp_path):
    adapter = adapt.Adapter(tmp_path / "models", Delivery(tmp_path, "test", "replay"))
    bars = history(90, 100)
    outcomes = {}
    for index in reversed(range(26)):
        key = f"event-{index}"
        outcomes[key] = dict(event_id=key, target_date=bars[index]["date"],
                             model_sha256="current" if index % 2 == 0 else "old",
                             brier=0.0 if index > 0 and index % 2 == 0 else 1.0)
    assert adapter.observe("old-check", bars, outcomes, manifest("old"))
    assert not adapter.observe("current-check", bars, outcomes, manifest("current"))
    logs = [json.loads(line) for line in (tmp_path / "agent_events.jsonl").read_text().splitlines()]
    old, current = [row["details"] for row in logs if row["action"] == "DRIFT_CHECK"]
    assert old["matured_losses"] == current["matured_losses"] == 13
    assert old["recent_brier"] == 1.0
    assert current["recent_brier"] == 0.0
    assert current["model_sha256"] == "current"
