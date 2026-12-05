"""Local instructor replay. POST /mock/advance to move through deterministic releases."""
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse

from src.data import read_csv


def create_mock(scenario=None):
    token = os.environ.get("MARKET_API_TOKEN") or "mock-token"
    session = os.environ.get("SESSION_ID") or "mock-session"
    student = os.environ.get("ROLL_NO") or "demo"
    if scenario is None:
        dataset = Path(os.environ.get("DATASET_PATH", "data/nvda.csv"))
        rows = read_csv(dataset)
        phases = ["WAITING", "OPEN", "CLOSED", "OPEN", "OPEN", "FINISHED"]
        offsets = [0, 1, 1, 2, 3, 4]
        end = len(rows)
        day = date.fromisoformat(rows[-1]["date"])
        for increment in (1.0, -0.5, 0.25, 1.5):
            day += timedelta(days=1)
            while day.weekday() >= 5:
                day += timedelta(days=1)
            previous = rows[-1]
            close = previous["close"] + increment
            rows.append(dict(date=day.isoformat(), open=previous["close"], close=close,
                             low=min(close, previous["close"]) - 0.1,
                             high=max(close, previous["close"]) + 0.1, volume=previous["volume"]))
    else:
        rows, end, open_offsets = scenario
        phases = ["WAITING", *(["OPEN"] * len(open_offsets)), "FINISHED"]
        offsets = [0, *open_offsets, open_offsets[-1] + 1]

    app = FastAPI()
    state = app.state
    state.scenario = scenario
    state.index = 0
    state.deadline = None
    state.mismatch = False
    state.predictions = {}
    state.evidence = {}

    async def authorized(authorization: str = Header(default="")):
        if authorization != f"Bearer {token}":
            raise HTTPException(401, "invalid mock credentials")

    def release():
        phase = phases[state.index]
        count = end + offsets[state.index]
        active = phase in {"OPEN", "CLOSED"}
        return dict(session_id=session, symbol="NVDA", mode="REPLAY", phase=phase,
                    as_of=rows[count - 1]["date"] if phase != "WAITING" else None,
                    next_session=rows[count]["date"] if active else None,
                    event_id=f"evt-{offsets[state.index]}" if active else None,
                    deadline_utc=state.deadline if active else None, poll_seconds=1,
                    evidence_deadline_utc=state.evidence_cutoff if phase == "FINISHED" else None)

    @app.get("/v1/session", dependencies=[Depends(authorized)])
    async def get_session():
        return release()

    @app.get("/v1/bars", dependencies=[Depends(authorized)])
    async def get_bars(limit: int = Query(default=750, ge=1, le=1500)):
        current = release()
        count = end + offsets[state.index]
        visible = rows[max(0, count - limit):count]
        if scenario is None and state.index == 3:
            visible[-1] = visible[-1] | {"close": None}
        return dict(session_id=session, as_of=current["as_of"], bars=visible,
                    event_id="mismatched" if state.mismatch else current["event_id"])

    def accept(payload, evidence):
        if payload.get("roll_no") != student or payload.get("session_id") != session:
            raise HTTPException(403, "identity mismatch")
        key = payload.get("evidence_id" if evidence else "event_id")
        if not key or payload.get("schema_version") != "1.0":
            raise HTTPException(422, "invalid envelope")
        store = state.evidence if evidence else state.predictions
        if key in store:
            original, receipt = store[key]
            if original != payload:
                raise HTTPException(409, "conflicting duplicate")
            return JSONResponse(receipt)
        current = release()
        if evidence:
            released = {f"evt-{i}" for phase, i in zip(phases[:state.index+1], offsets)
                        if phase == "OPEN"}
            if payload["event_id"] is not None and payload["event_id"] not in released:
                raise HTTPException(422, "unknown triggering event")
        else:
            if (current["phase"] != "OPEN" or key != current["event_id"]
                    or datetime.now(timezone.utc) >= datetime.fromisoformat(state.deadline)):
                raise HTTPException(409, "event closed or stale")
            if (payload.get("as_of") != current["as_of"] or payload.get("target_date") != current["next_session"]
                    or payload.get("symbol") != "NVDA"):
                raise HTTPException(422, "invalid prediction dates or ticker")
        receipt = dict(receipt_id=f"mock-{key}", status="ACCEPTED", accepted_at=datetime.now(timezone.utc).isoformat())
        store[key] = payload, receipt
        return JSONResponse(receipt, status_code=201)

    @app.post("/v1/predictions", dependencies=[Depends(authorized)])
    async def predict(payload: dict):
        return accept(payload, evidence=False)

    @app.post("/v1/agent-events", dependencies=[Depends(authorized)])
    async def agent_event(payload: dict):
        return accept(payload, evidence=True)

    @app.post("/mock/advance", dependencies=[Depends(authorized)])
    async def advance():
        state.index = min(state.index + 1, len(phases) - 1)
        now = datetime.now(timezone.utc)
        state.deadline = (now + timedelta(seconds=90)).isoformat()
        state.evidence_cutoff = (now + timedelta(minutes=10)).isoformat()
        return release()

    return app
