import pytest

from src.agent import Agent, load, save
from src.data import read_csv
from test_replay import market


def test_history_replaces_overlap_and_keeps_verified_weekend_link(market):
    agent = Agent.from_env()
    development = read_csv(agent.dataset)
    repaired = development[-2] | {"volume": 0}
    thursday = development[-1] | {"date": "2018-02-08"}
    friday = thursday | {"date": "2018-02-09"}
    monday = friday | {"date": "2018-02-12"}
    window = [repaired, development[-1], thursday, friday]
    expected = development[:-2] + window
    assert agent._history(window, next_session=monday["date"]) == expected

    restarted = Agent.from_env()
    assert restarted._history([monday]) == expected + [monday]


def test_history_abstains_after_missing_a_release(market):
    state, advance = market
    advance()
    agent = Agent.from_env()
    agent.limit = 2
    agent.tick()
    assert state.predictions["evt-1"][0]["status"] == "PREDICTED"

    advance()  # CLOSED
    advance()  # This release is missed.
    current = advance()
    agent = Agent.from_env()
    agent.limit = 1
    agent.tick()
    assert state.predictions["evt-3"][0]["reason_code"] == "INSUFFICIENT_DATA"
    assert [bar["date"] for bar in agent.visible_history()["bars"]] == [current["as_of"]]

    final = advance()
    agent = Agent.from_env()
    agent.limit = 1
    agent.tick()
    assert [bar["date"] for bar in agent.visible_history()["bars"]] == [current["as_of"], final["as_of"]]


def test_legacy_history_rebuilds_from_authoritative_overlap(market, monkeypatch):
    agent = Agent.from_env()
    development = read_csv(agent.dataset)
    legacy = [development[0], development[-1]]
    save(agent.root / "visible.json", legacy)
    monkeypatch.setattr("src.adapt.drift_stats", lambda *_: {"alerts": ["returns"]})
    assert agent.adapter.observe("legacy", legacy, {}, load(agent.active))
    assert agent.visible_history() == {}
    monkeypatch.setattr("src.model.train", lambda *_: pytest.fail("Legacy history reached training"))
    agent._adapt()

    corrected = development[-1] | {"volume": 0}
    assert agent._history([corrected]) == development[:-1] + [corrected]
