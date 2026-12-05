"""CPU direction classifier and chronological deployment gate for validated bars."""
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path
from time import perf_counter

import joblib
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, balanced_accuracy_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


LOOKBACK = 5
MIN_TRAIN = 40
MIN_HOLDOUT = 12
BASELINE_TOLERANCE = 0.01


class InsufficientData(ValueError):
    """Training or inference needs more safe observations."""


def features(bars):
    """Row zero corresponds to bars[LOOKBACK], the first complete feature window."""
    if len(bars) <= LOOKBACK:
        raise InsufficientData(f"Need at least {LOOKBACK + 1} chronological bars")
    close = np.array([float(bar["close"]) for bar in bars])
    volume = np.array([float(bar["volume"]) for bar in bars])
    returns = np.diff(np.log(close))
    windows = np.lib.stride_tricks.sliding_window_view(returns, LOOKBACK)
    return np.column_stack((
        returns[LOOKBACK - 1:],
        windows.sum(axis=1),
        windows.std(axis=1),
        np.diff(np.log1p(volume))[LOOKBACK - 1:],
    ))


def _read_model(root, manifest):
    blob = (Path(root) / manifest["model_path"]).read_bytes()
    if hashlib.sha256(blob).hexdigest() != manifest["model_sha256"]:
        raise ValueError("Serving model checksum mismatch")
    return joblib.load(io.BytesIO(blob))


def predict(bars, root, manifest):
    if not bars:
        raise InsufficientData("Empty snapshot")
    if bars[-1]["date"] < manifest["gate"]["last_target"]:
        raise ValueError("Model selection cutoff exceeds prediction date")
    return float(_read_model(root, manifest).predict_proba(features(bars)[-1:])[0, 1])


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            os.unlink(f.name)
            raise
    os.replace(f.name, path)


def publish(root, manifest):
    if not manifest["gate"]["passed"]:
        raise ValueError("Cannot publish rejected model")
    _read_model(root, manifest)
    _atomic_write(Path(root) / "active.json", json.dumps(manifest, indent=2).encode())


def train(bars, root, data_version, incumbent=None):
    """Return an immutable model manifest and its deployment decision without serving it."""
    from mlflow import MlflowClient

    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    dates = [bar["date"] for bar in bars]
    if dates != sorted(set(dates)):
        raise ValueError("Expected unique ascending trading dates")
    if incumbent and dates and dates[-1] < incumbent["trained_through"]:
        raise InsufficientData("Snapshot predates serving model")
    X = features(bars)[:-1]
    all_labels = (np.diff([float(bar["close"]) for bar in bars]) > 0).astype(int)
    y = all_labels[LOOKBACK:]
    split = len(y) - min(64, max(MIN_HOLDOUT, len(y) // 5))
    if incumbent:
        # Score both models only on origins with labels unseen during incumbent fitting and selection.
        first_unseen = sum(day < incumbent["gate"]["last_target"] for day in dates[LOOKBACK:-1])
        split = max(split, first_unseen)
    if split - 1 < MIN_TRAIN or len(y) - split < MIN_HOLDOUT:
        raise InsufficientData("Need 40 training examples and 12 unseen validation labels")
    # Remove the transition whose outcome falls on the first validation origin.
    X_fit, y_fit = X[:split - 1], y[:split - 1]
    if len(np.unique(y_fit)) < 2:
        raise InsufficientData("Fitting window needs both target classes")
    candidate = make_pipeline(StandardScaler(), LogisticRegression(C=0.03, max_iter=300))
    start = perf_counter()
    candidate.fit(X_fit, y_fit)
    fit_seconds = perf_counter() - start
    actual = y[split:]
    probabilities = candidate.predict_proba(X[split:])[:, 1]
    baseline = [
        np.clip(all_labels[max(0, i - 60):i].mean(), 0.05, 0.95)
        for i in range(LOOKBACK + split, len(all_labels))
    ]
    directions = probabilities > 0.5
    metrics = dict(
        accuracy=float(accuracy_score(actual, directions)),
        brier=float(np.mean((probabilities - actual) ** 2)),
        baseline_brier=float(np.mean((baseline - actual) ** 2)),
        coverage=1.0, train_examples=len(y_fit), validation_examples=len(actual),
        fit_seconds=fit_seconds,
    )
    if len(np.unique(actual)) == 2:
        metrics["balanced_accuracy"] = float(balanced_accuracy_score(actual, directions))
    baseline_ok = metrics["brier"] <= metrics["baseline_brier"] + BASELINE_TOLERANCE
    incumbent_ok = True
    if incumbent:
        incumbent_prob = _read_model(root, incumbent).predict_proba(X[split:])[:, 1]
        metrics["incumbent_brier"] = float(np.mean((incumbent_prob - actual) ** 2))
        incumbent_ok = metrics["brier"] < metrics["incumbent_brier"]
    gate = dict(passed=baseline_ok and incumbent_ok, baseline_tolerance=BASELINE_TOLERANCE,
                criterion="Brier <= causal baseline + tolerance and strictly below incumbent if present",
                first_origin=dates[LOOKBACK + split], last_target=dates[-1], metrics=metrics)
    output = io.BytesIO()
    joblib.dump(candidate, output)
    blob = output.getvalue()
    digest = hashlib.sha256(blob).hexdigest()
    model_path = Path("models") / (digest + ".joblib")
    data = json.dumps(bars, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode()
    data_hash = hashlib.sha256(data).hexdigest()
    data_path = Path("training-data") / (data_hash + ".json")
    try:
        archived_data = (root / data_path).read_bytes()
    except FileNotFoundError:
        _atomic_write(root / data_path, data)
    else:
        if archived_data != data:
            raise ValueError("Training data checksum mismatch")
    _atomic_write(root / model_path, blob)
    client = MlflowClient(tracking_uri=f"sqlite:///{root / 'mlflow.db'}")
    experiment = client.get_experiment_by_name("NVDA")
    experiment_id = experiment.experiment_id if experiment else client.create_experiment(
        "NVDA", artifact_location=(root / "mlflow-artifacts").as_uri())
    run_id = client.create_run(experiment_id).info.run_id
    manifest = dict(model_version=f"nvda-{digest[:16]}", model_sha256=digest,
                    model_path=model_path.as_posix(), data_sha256=data_hash, data_path=data_path.as_posix(),
                    data_version=data_version, trained_through=dates[LOOKBACK + split - 1],
                    mlflow_run_id=run_id, metrics=metrics, gate=gate)
    try:
        for key, value in dict(model="scaled-logistic", C=0.03, lookback=LOOKBACK,
                               data_version=data_version, data_sha256=data_hash, data_path=manifest["data_path"],
                               trained_through=manifest["trained_through"], selection_cutoff=gate["last_target"]).items():
            client.log_param(run_id, key, value)
        for key, value in metrics.items():
            client.log_metric(run_id, key, value)
        client.log_artifact(run_id, str(root / model_path))
        manifest_path = root / "runs" / f"{run_id}.json"
        _atomic_write(manifest_path, json.dumps(manifest, indent=2).encode())
        client.log_artifact(run_id, str(manifest_path))
        client.set_tag(run_id, "quality_decision", "passed" if gate["passed"] else "rejected")
        client.set_terminated(run_id)
    except Exception:
        client.set_terminated(run_id, status="FAILED")
        raise
    return manifest, gate
