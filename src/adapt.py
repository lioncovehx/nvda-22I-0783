"""Persistent drift decisions and an asynchronous, restartable model worker."""
import fcntl
import hashlib
import json
import math
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from . import model
from .data import read_csv, snapshot_hash


@dataclass(frozen=True)
class DriftPolicy:
    recent_window: int = 20
    reference_window: int = 60
    shift_threshold: float = 1.0
    performance_window: int = 12
    brier_margin: float = 0.08

    @classmethod
    def from_env(cls, env):
        settings = asdict(FROZEN_DRIFT_POLICY)
        for name, default in settings.items():
            key = f"DRIFT_{name.upper()}"
            raw = env.get(key)
            if raw:
                try:
                    settings[name] = type(default)(raw)
                except ValueError as exc:
                    raise ValueError(f"Invalid {key}: expected {type(default).__name__}") from exc
        return cls(**settings)

    def __post_init__(self):
        for name, minimum in (("recent_window", 1), ("reference_window", 2),
                              ("performance_window", 1)):
            value = getattr(self, name)
            if type(value) is not int or value < minimum:
                raise ValueError(f"DRIFT_{name.upper()} must be an integer of at least {minimum}")
        if not math.isfinite(self.shift_threshold) or self.shift_threshold <= 0:
            raise ValueError("DRIFT_SHIFT_THRESHOLD must be finite and positive")
        if not 0 <= self.brier_margin <= 1:
            raise ValueError("DRIFT_BRIER_MARGIN must be between 0 and 1")


FROZEN_DRIFT_POLICY = DriftPolicy()


def drift_stats(bars, losses, incumbent, policy=FROZEN_DRIFT_POLICY):
    """Compare recent and reference means and score matured forecasts."""
    stats = dict(asdict(policy), scores={}, alerts=[])
    required_bars = policy.recent_window + policy.reference_window + 1
    if len(bars) >= required_bars:
        recent = bars[-required_bars:]
        returns = np.diff(np.log([b["close"] for b in recent]))
        volume = np.log1p([float(b["volume"]) for b in recent[1:]])
        for name, values, floor in (("returns", returns, 0.001),
                                    ("volatility", np.abs(returns), 0.001),
                                    ("volume", volume, 0.1)):
            reference = values[:policy.reference_window]
            shift = values[-policy.recent_window:].mean() - reference.mean()
            score = abs(shift) / max(reference.std(), floor)
            stats["scores"][name] = float(score)
            if score >= policy.shift_threshold:
                stats["alerts"].append(name)
    if len(losses) >= policy.performance_window and incumbent:
        reference = incumbent["metrics"]["brier"]
        latest = float(np.mean(losses[-policy.performance_window:]))
        stats.update(reference_brier=reference, recent_brier=latest)
        if latest >= reference + policy.brier_margin:
            stats["alerts"].append("performance")
    stats.update(visible_bars=len(bars), matured_losses=len(losses))
    return stats


class Adapter:
    def __init__(self, root, delivery, policy=FROZEN_DRIFT_POLICY):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.delivery = delivery
        self.policy = policy
        with closing(self._db()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, version TEXT, bars TEXT);
                CREATE TABLE IF NOT EXISTS checks(
                    event TEXT PRIMARY KEY, details TEXT, version TEXT, sent INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS jobs(
                    event TEXT PRIMARY KEY, state TEXT DEFAULT 'pending', attempted TEXT,
                    trial TEXT, old TEXT);
            """)

    def _db(self):
        db = sqlite3.connect(self.root / "adapt.sqlite", timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def _active(self):
        p = self.root / "active.json"
        return json.loads(p.read_text()) if p.exists() else None

    @staticmethod
    def _id(event, stage):
        return hashlib.sha256((event + ":" + stage).encode()).hexdigest()

    def _trace(self, event, action, outcome, version, details, stage, check_id):
        return self.delivery.trace(event, action, outcome, version, details, self._id(check_id, stage))

    def observe(self, event_id, bars, outcomes, incumbent, *, settlement=None):
        model_sha256 = incumbent["model_sha256"] if incumbent else None
        ordered = sorted(outcomes.values(), key=lambda value: (value["target_date"], value["event_id"]))
        matured = [value for value in ordered if model_sha256 and value["model_sha256"] == model_sha256]
        losses = [value["brier"] for value in matured]
        version = snapshot_hash(bars)
        check_id = event_id
        if settlement:
            signature = json.dumps([settlement, version, model_sha256, len(losses),
                                    matured[-self.policy.performance_window:]], sort_keys=True)
            check_id = "settlement:" + self._id(event_id, signature)
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT details FROM checks WHERE event=?", (check_id,)).fetchone()
            if existing:
                return bool(json.loads(existing[0])["alerts"])
            stats = drift_stats(bars, losses, incumbent, self.policy)
            previous = db.execute("SELECT details FROM checks ORDER BY rowid DESC LIMIT 1").fetchone()
            previous_details = json.loads(previous[0]) if previous else {}
            previous_alerts = set(previous_details.get("alerts", []))
            if previous_details.get("model_sha256") != model_sha256:
                previous_alerts.discard("performance")
            new_alerts = set(stats["alerts"]) - previous_alerts
            if settlement:
                new_alerts.intersection_update({"performance"})
                stats.update(settlement=settlement, triggering_event_id=event_id)
            stats.update(new_alerts=sorted(new_alerts), data_version=version,
                         label_cutoff=bars[-1]["date"], model_sha256=model_sha256)
            db.execute("INSERT OR REPLACE INTO history VALUES(1,?,?)", (version, json.dumps(bars)))
            db.execute("INSERT INTO checks(event,details,version) VALUES(?,?,?)",
                       (check_id, json.dumps(stats), incumbent["model_version"] if incumbent else None))
            if stats["new_alerts"]:
                db.execute("INSERT INTO jobs(event) VALUES(?)", (check_id,))
        self._send_checks()
        return bool(stats["alerts"])

    def refresh_history(self, bars):
        """Make valid FINISHED labels available to previously blocked OPEN jobs."""
        with closing(self._db()) as db, db:
            db.execute("INSERT OR REPLACE INTO history VALUES(1,?,?)",
                       (snapshot_hash(bars), json.dumps(bars)))

    def _send_checks(self):
        with closing(self._db()) as db, db:
            for row in db.execute("SELECT * FROM checks WHERE sent=0 ORDER BY rowid").fetchall():
                check_id, version = row["event"], row["version"]
                details = json.loads(row["details"])
                event = details.get("triggering_event_id", check_id)
                trigger = self._trace(event, "DRIFT_CHECK", "DETECTED" if details["alerts"] else "CLEAR",
                                      version, details, "drift", check_id)
                if details["new_alerts"]:
                    self._trace(event, "RETRAIN_REQUESTED", "QUEUED", version,
                                dict(trigger_evidence_id=trigger, new_alerts=details["new_alerts"],
                                     data_version=details["data_version"], label_cutoff=details["label_cutoff"]),
                                "request", check_id)
                db.execute("UPDATE checks SET sent=1 WHERE event=?", (check_id,))

    def work(self, *, current_history_version=None):
        """Advance one job. The OS releases the worker lock on termination."""
        with (self.root / "adapt.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            self._send_checks()
            with closing(self._db()) as db, db:
                job = db.execute("""SELECT jobs.*, history.version, history.bars, checks.details
                    FROM jobs JOIN checks USING (event) CROSS JOIN history
                    WHERE state='trained' OR (state IN ('pending','blocked') AND
                        (attempted IS NULL OR attempted != history.version))
                    ORDER BY (state='trained') DESC, jobs.rowid LIMIT 1""").fetchone()
            if not job:
                return False
            check_id = job["event"]
            observed = json.loads(job["details"])
            event = observed.get("triggering_event_id", check_id)
            if job["state"] == "trained":
                candidate, old = json.loads(job["trial"]), json.loads(job["old"])
            else:
                if current_history_version is not None and current_history_version() != job["version"]:
                    return False
                bars = json.loads(job["bars"])
                old = self._active()
                old_version = old["model_version"] if old else None
                version = job["version"]
                context = dict(trigger_evidence_id=self._id(check_id, "drift"),
                               data_version=version, label_cutoff=bars[-1]["date"])
                self._trace(event, "TRAIN", "STARTED", old_version, context, "start" + version, check_id)
                try:
                    candidate, _ = model.train(bars, self.root, version, old)
                except Exception as exc:
                    blocked = isinstance(exc, model.InsufficientData)
                    state = "blocked" if blocked else "failed"
                    self._trace(event, "TRAIN", state.upper(), old_version,
                                dict(context, reason=str(exc)[:500]), state + version, check_id)
                    with closing(self._db()) as db, db:
                        db.execute("UPDATE jobs SET state=?, attempted=? WHERE event=?", (state, version, check_id))
                    return True
                with closing(self._db()) as db, db:
                    db.execute("UPDATE jobs SET state='trained',trial=?,old=?,attempted=? WHERE event=?",
                               (json.dumps(candidate), json.dumps(old), version, check_id))
            gate = candidate["gate"]
            new = candidate["model_version"]
            details = dict(trigger_evidence_id=self._id(check_id, "drift"), data_version=candidate["data_version"],
                           label_cutoff=candidate["trained_through"], model_path=candidate["model_path"],
                           mlflow_run_id=candidate["mlflow_run_id"])
            if "model_sha256" in observed:
                details.update(data_sha256=candidate["data_sha256"], selection_cutoff=gate["last_target"])
            self._trace(event, "TRAIN", "COMPLETED", new, details, "trained", check_id)
            self._trace(event, "QUALITY_CHECK", "PASS" if gate["passed"] else "FAIL", new,
                        dict(details, gate=gate), "gate", check_id)
            if gate["passed"]:
                model.publish(self.root, candidate)
            serving = self._active()
            outcome = "promoted" if gate["passed"] else "rejected"
            self._trace(event, "PROMOTE" if gate["passed"] else "REJECT", outcome.upper(), new,
                        dict(details, old_model_version=old["model_version"] if old else None,
                             old_model_sha256=old["model_sha256"] if old else None,
                             candidate_sha256=candidate["model_sha256"],
                             serving_version=serving["model_version"] if serving else None,
                             serving_sha256=serving["model_sha256"] if serving else None), "result", check_id)
            with closing(self._db()) as db, db:
                db.execute("UPDATE jobs SET state=? WHERE event=?", (outcome, check_id))
            return True


if __name__ == "__main__":
    if os.environ.get("DATA_MODE", "offline") != "offline":
        raise SystemExit("CSV drift diagnostic requires DATA_MODE=offline")
    policy = DriftPolicy.from_env(os.environ)
    bars = read_csv(os.environ.get("DATASET_PATH", "data/nvda.csv"))
    print(json.dumps(drift_stats(bars, [], None, policy)))
