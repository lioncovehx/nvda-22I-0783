import hashlib
import json
from datetime import date, timedelta

import numpy as np
import pytest
from mlflow import MlflowClient

from src.data import snapshot_hash
from src.model import InsufficientData, features, predict, publish, train


def alternating_history(n):
    start = date(2020, 1, 1)
    return [dict(date=(start + timedelta(days=i)).isoformat(), open=100, low=99, high=103,
                 close=100 + 2 * (i % 2), volume=100 + 20 * (i % 2)) for i in range(n)]


def test_past_only_features():
    bars = alternating_history(80)
    np.testing.assert_array_equal(features(bars[:47]), features(bars)[:42])
    with pytest.raises(InsufficientData):
        features(bars[:5])


def test_train_publish_reject_and_reload(tmp_path):
    bars = alternating_history(150)
    first, gate = train(bars[:100], tmp_path, "initial")
    assert gate["passed"] and gate["metrics"]["brier"] < gate["metrics"]["baseline_brier"]
    assert first["trained_through"] < gate["first_origin"] < gate["last_target"]
    publish(tmp_path, first)
    active = tmp_path / "active.json"
    assert predict(bars, tmp_path, json.loads(active.read_text())) == predict(bars, tmp_path, first)
    second, gate = train(bars, tmp_path, "extended", first)
    assert gate["passed"] and second["model_sha256"] != first["model_sha256"]
    publish(tmp_path, second)
    with pytest.raises(InsufficientData):
        train(bars, tmp_path, "identical", second)
    original_input = (tmp_path / second["data_path"]).read_bytes()
    shifted = alternating_history(190)
    shifted[80]["close"] = 101
    for i, bar in enumerate(shifted[154:]):
        bar.update(open=102 + i, low=101 + i, high=103 + i, close=102 + i, volume=100 * 2 ** i)
    repeated, gate = train(shifted, tmp_path, "shift", second)
    assert not gate["passed"]
    assert repeated["data_sha256"] != second["data_sha256"]
    client = MlflowClient(tracking_uri=f"sqlite:///{tmp_path / 'mlflow.db'}")
    for candidate, input_bars, decision in ((second, bars, "passed"), (repeated, shifted, "rejected")):
        run_id = candidate["mlflow_run_id"]
        manifest_path = tmp_path / "runs" / f"{run_id}.json"
        assert json.loads(manifest_path.read_text()) == candidate
        assert candidate["data_path"] == f"training-data/{snapshot_hash(input_bars)}.json"
        archived = (tmp_path / candidate["data_path"]).read_bytes()
        assert json.loads(archived) == input_bars
        assert hashlib.sha256(archived).hexdigest() == candidate["data_sha256"]
        model_bytes = (tmp_path / candidate["model_path"]).read_bytes()
        assert hashlib.sha256(model_bytes).hexdigest() == candidate["model_sha256"]
        run = client.get_run(run_id)
        assert run.data.tags["quality_decision"] == decision
        assert run.data.params["data_sha256"] == candidate["data_sha256"]
        assert run.data.params["data_path"] == candidate["data_path"]
        assert run.data.params["trained_through"] == candidate["trained_through"]
        assert run.data.params["selection_cutoff"] == candidate["gate"]["last_target"]
    assert (tmp_path / second["data_path"]).read_bytes() == original_input
    with pytest.raises(ValueError, match="rejected"):
        publish(tmp_path, repeated)
    assert json.loads(active.read_text()) == second
    with pytest.raises(ValueError, match="cutoff"):
        predict(bars[:20], tmp_path, second)
    (tmp_path / second["model_path"]).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        predict(bars, tmp_path, second)


def test_train_reuses_identical_input(tmp_path):
    bars = alternating_history(80)
    first, _ = train(bars, tmp_path, "initial")
    archive = tmp_path / first["data_path"]
    original = archive.stat()
    repeated, _ = train(bars, tmp_path, "repeat")
    assert repeated["data_path"] == first["data_path"]
    assert archive.stat().st_ino == original.st_ino
    archive.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="Training data checksum"):
        train(bars, tmp_path, "corrupt")


def test_block_without_safe_labels(tmp_path):
    with pytest.raises(InsufficientData):
        train(alternating_history(30), tmp_path, "too-short")
