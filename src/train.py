"""Reproduce the offline progression or evaluate a candidate on visible replay history."""
import json

from src.agent import Agent, load
from src.setup import HostedSetup
from src.data import read_csv, snapshot_hash
from src.model import InsufficientData, train, publish


def main():
    agent = HostedSetup.from_env().restore() or Agent.from_env()
    if agent.mode == "replay":
        bars = agent.visible_history().get("bars")
        if not bars:
            raise SystemExit("Waiting for a validated replay snapshot")
        try:
            candidate, gate = train(bars, agent.root, snapshot_hash(bars), load(agent.active))
        except InsufficientData as exc:
            print("Blocked:", exc)
            return
        print(json.dumps({"evaluation_only": candidate["mlflow_run_id"], "gate": gate}))
        return

    bars = read_csv(agent.dataset)
    incumbent = None
    for snapshot in (bars[:1000], bars):
        digest = snapshot_hash(snapshot)
        manifests = (json.loads(p.read_text()) for p in (agent.seed / "runs").glob("*.json"))
        version = next((m["data_version"] for m in manifests if m["data_sha256"] == digest), digest)
        if incumbent and incumbent["data_sha256"] == digest:
            continue
        candidate, gate = train(snapshot, agent.root, version, incumbent)
        if gate["passed"]:
            incumbent = candidate
        print(json.dumps({"run": candidate["mlflow_run_id"], "gate": gate}))
    if incumbent:
        publish(agent.root, incumbent)


if __name__ == "__main__":
    main()
