"""Replay listener with independent prediction retries, training and evidence delivery."""
import hashlib
import json
import math
import os
from datetime import date, datetime, timezone
from pathlib import Path
import shutil
import tempfile
import threading
import time

import requests

from src import model
from src.data import read_csv, snapshot_hash, validate
from src.delivery import Delivery


def save(path, obj):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        json.dump(obj, file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(file.name, path)


def load(path, default=None):
    return json.loads(path.read_bytes()) if path.is_file() else default


def discover_session(url, token, http=requests):
    """Read the instructor's authoritative session ID before creating replay state."""
    try:
        response = http.get(url + "/v1/session", headers={"Authorization": "Bearer " + token},
                            timeout=4, allow_redirects=False)
        response.raise_for_status()
        details = response.json()
    except (OSError, ValueError, requests.RequestException):
        raise ValueError("Could not verify the API URL and token") from None
    if not isinstance(details, dict) or response.status_code != 200:
        raise ValueError("The API did not return a replay session")
    session = details.get("session_id")
    phase = details.get("phase")
    if (not isinstance(session, str) or not session.strip() or any(ord(char) < 32 for char in session)
            or (details.get("symbol"), details.get("mode")) != ("NVDA", "REPLAY")
            or phase not in ("WAITING", "OPEN", "CLOSED", "FINISHED")):
        raise ValueError("The API did not confirm a valid NVDA replay session")
    return session, phase


class Agent:
    @classmethod
    def from_env(cls):
        return cls(os.environ)

    def __init__(self, env, *, http=requests):
        from src.adapt import Adapter, DriftPolicy, FROZEN_DRIFT_POLICY

        self.http = http
        self.roll = env.get("ROLL_NO", "")
        self.mode = env.get("DATA_MODE", "offline")
        self.session = env.get("SESSION_ID", "") if self.mode == "replay" else ""
        self.url = env.get("MARKET_API_URL", "").rstrip("/") if self.mode == "replay" else ""
        self.token = env.get("MARKET_API_TOKEN", "") if self.mode == "replay" else ""
        if not self.roll or self.mode not in ("offline", "replay"):
            raise ValueError("ROLL_NO and a valid DATA_MODE are required")
        if self.mode == "replay" and not (self.url and self.token):
            raise ValueError("Replay requires MARKET_API_URL and MARKET_API_TOKEN")
        drift_policy = FROZEN_DRIFT_POLICY if self.mode == "replay" else DriftPolicy.from_env(env)
        self.limit = int(env.get("BARS_LIMIT", "750"))
        self.interval = float(env.get("POLL_SECONDS", "5"))
        if not 1 <= self.limit <= 1500 or not math.isfinite(self.interval) or self.interval <= 0:
            raise ValueError("Invalid poll interval or bars limit")
        if self.mode == "replay" and not self.session:
            self.session, _ = discover_session(self.url, self.token, http)
        self.base = Path(env.get("EVIDENCE_PATH", "runtime"))
        key = hashlib.sha256(json.dumps([self.roll,self.mode,self.session]).encode()).hexdigest()[:24]
        self.root = self.base / "sessions" / key
        self.root.mkdir(parents=True, exist_ok=True)
        self.dataset = Path(env.get("DATASET_PATH","data/nvda.csv"))
        self.seed = Path(__file__).resolve().parents[1] / "evidence/seed"
        self.active = self.root / "active.json"
        if not self.active.exists():
            original = load(self.seed / "active.json")
            if original:
                shutil.copytree(self.seed / "models",self.root / "models",dirs_exist_ok=True)
                model.publish(self.root,original)
        self.delivery = Delivery(self.base,self.roll,self.session,self.url,self.token,http=http)
        self.adapter = Adapter(self.root, self.delivery, drift_policy)
        self.saved = load(self.root / "listener.json", {})
        self.halt = threading.Event()
        self.retry_wake = None
        self.threads = []

    def status(self):
        m = load(self.active, {})
        return dict(roll_no=self.roll, last_event_id=self.saved.get("event"),
                    state=self.saved.get("phase", self.mode.upper()), last_action=self.saved.get("action"),
                    model_version=m.get("model_version"), drift_detected=self.saved.get("drift",False),
                    last_receipt_id=self.delivery.last_receipt_id())

    def ready(self):
        try:
            m = load(self.active)
            if not m or not self.dataset.is_file():
                return False
            blob = (self.root / m["model_path"]).read_bytes()
            self.delivery.metrics()
            return hashlib.sha256(blob).hexdigest() == m["model_sha256"]
        except (OSError, ValueError, KeyError):
            return False

    def _get(self, path, *, timeout=3):
        response = self.http.get(self.url + path, headers={"Authorization":"Bearer " + self.token},
                                timeout=timeout, allow_redirects=False)
        if response.status_code in (401,403):
            raise PermissionError("Instructor rejected credentials or identity")
        if response.status_code in (429,503):
            from email.utils import parsedate_to_datetime
            wait = response.headers.get("Retry-After", "1")
            try:
                delay = float(wait)
            except ValueError:
                try:
                    delay = parsedate_to_datetime(wait).timestamp() - time.time()
                except (ValueError, TypeError, OverflowError):
                    delay = 1
            self.resume_get = time.time() + (max(0, delay) if math.isfinite(delay) else 1)
        response.raise_for_status()
        return response.json()

    def _snapshot(self, session, *, deadline=None):
        while not self.halt.is_set():
            now = time.time()
            remaining = deadline - now if deadline is not None else 3
            if remaining <= 0:
                return None
            try:
                reply = self._get(f"/v1/bars?limit={self.limit}", timeout=min(3, remaining))
                break
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as exc:
                status = exc.response.status_code if isinstance(exc, requests.HTTPError) else None
                if deadline is None or status not in (None, 408, 429, 500, 502, 503, 504):
                    raise
                now = time.time()
                retry_at = self.resume_get if status in (429, 503) else now + 1
                if retry_at >= deadline or now >= deadline:
                    raise
                self.halt.wait(max(0, retry_at - now))
        else:
            return None
        if any(reply.get(k) != session.get(k) for k in ("session_id","event_id","as_of")):
            return None
        archive = self.root / "snapshots"
        archive.mkdir(exist_ok=True)
        digest = hashlib.sha256(json.dumps(reply,ensure_ascii=False).encode()).hexdigest()
        path = archive / (digest + ".json")
        if not path.exists():
            save(path,reply)
        return reply, path.relative_to(self.root).as_posix()

    def visible_history(self):
        state = load(self.root / "visible.json", {})
        # Legacy lists can contain joins made without continuity evidence.
        return state if isinstance(state, dict) else {}

    def _history(self, bars, *, next_session=None):
        state = self.visible_history()
        old = state.get("bars") or read_csv(self.dataset)
        first = bars[0]["date"]
        overlaps = any(bar["date"] == first for bar in old)
        follows = old[-1]["date"] < first and state.get("next_session") == first
        prefix = [bar for bar in old if bar["date"] < first] if overlaps or follows else []
        combined = prefix + bars
        save(self.root / "visible.json", {"bars": combined, "next_session": next_session})
        return combined

    def _settle(self,bars):
        by_day = {b["date"]:b["close"] for b in bars}
        settled = {}
        for p in self.delivery.accepted_predictions():
            a,b = p["as_of"],p["target_date"]
            if p["status"]=="PREDICTED" and a in by_day and b in by_day:
                truth = int(by_day[b]>by_day[a])
                settled[p["event_id"]] = dict(event_id=p["event_id"], target_date=b, truth=truth,
                                              model_sha256=p.get("model_sha256"),
                                              brier=(p["probability_up"]-truth)**2)
        save(self.root / "outcomes.json",settled)
        return settled

    def _settle_released(self, event_id, bars, *, final=False):
        outcomes = self._settle(bars)
        if final:
            event_id = next((value["event_id"] for value in outcomes.values()
                             if value["target_date"] == bars[-1]["date"]), event_id)
        elif event_id not in outcomes:
            return
        if event_id:
            self.saved["drift"] = self.adapter.observe(
                event_id, bars, outcomes, load(self.active),
                settlement="FINISHED" if final else "RECOVERED_RECEIPT")
        else:
            self.adapter.refresh_history(bars)

    def _decide(self,s,reply,ref,processing_started):
        eid=s["event_id"]
        bars=reply.get("bars")
        m=load(self.active,{})
        version=m.get("model_version")
        trace=self.delivery.trace
        trace(eid,"FETCH","RECEIVED",version,{"snapshot":ref})
        drift=False
        prob=None
        try:
            digest=snapshot_hash(bars)
        except (TypeError,ValueError,OverflowError):
            digest=None
        try:
            validate(bars)
            if bars[-1]["date"] != s["as_of"]:
                raise ValueError("Latest bar date differs from as_of")
        except (ValueError,TypeError,OverflowError) as exc:
            reason="INVALID_DATA"
            trace(eid,"VALIDATE","INVALID",version,{"reason":str(exc),"snapshot":ref})
            trace(eid,"DRIFT_CHECK","SKIPPED",version,{"reason":reason})
        else:
            trace(eid,"VALIDATE","VALID",version,{"rows":len(bars),"snapshot":ref})
            visible=self._history(bars, next_session=s["next_session"])
            outcomes=self._settle(visible)
            drift=self.adapter.observe(eid,visible,outcomes,m)
            try:
                if not m:
                    raise FileNotFoundError()
                prob=model.predict(visible,self.root,m)
                reason="OK"
            except model.InsufficientData:
                reason="INSUFFICIENT_DATA"
            except (OSError,ValueError,KeyError):
                reason="MODEL_UNAVAILABLE"
                version=None
        status="PREDICTED" if prob is not None else "ABSTAINED"
        payload=dict(schema_version="1.0",roll_no=self.roll,session_id=self.session,event_id=eid,
                     symbol="NVDA",as_of=s["as_of"],target_date=s["next_session"],status=status,
                     direction=None if prob is None else ("UP" if prob>0.5 else "DOWN"),
                     probability_up=prob,model_version=version,model_sha256=m.get("model_sha256") if version else None,
                     trained_through=m.get("trained_through") if version else None,data_sha256=digest,
                     drift_detected=bool(drift),reason_code=reason)
        self.delivery.queue_prediction(payload,s["deadline_utc"],processing_started=processing_started)
        action="PREDICT" if prob is not None else "ABSTAIN"
        trace(eid,action,reason,version,{"snapshot":ref})
        self.saved.update(action=action,event=eid,drift=bool(drift))

    def tick(self):
        if self.mode=="offline":
            return
        if self.saved.get("phase")=="FINISHED":
            self._ensure_finished_cutoff()
            if self._recover():
                save(self.root / "listener.json",self.saved)
            return
        if time.time()<getattr(self,"resume_get",0):
            if self._recover():
                save(self.root / "listener.json",self.saved)
            return
        s=self._get("/v1/session")
        if (s.get("session_id"),s.get("symbol"),s.get("mode"))!=(self.session,"NVDA","REPLAY"):
            raise ValueError("Unexpected instructor session identity")
        phase=s["phase"]
        processing_started = time.monotonic()
        if phase not in ("OPEN","WAITING","CLOSED","FINISHED"):
            raise ValueError("Unknown session phase")
        if s.get("poll_seconds") is not None:
            interval=float(s["poll_seconds"])
            if math.isfinite(interval) and interval>0:
                self.interval=interval
        cutoff = s.get("evidence_deadline_utc")
        if cutoff and cutoff != self.saved.get("cutoff"):
            self.saved["cutoff"]=cutoff
            if self.retry_wake is not None:
                self.retry_wake.set()
            save(self.root / "listener.json",self.saved)
        current = None
        if phase=="OPEN":
            eid=s["event_id"]
            if not eid or date.fromisoformat(s["next_session"])<=date.fromisoformat(s["as_of"]):
                raise ValueError("Invalid event identity or target date")
            deadline = datetime.fromisoformat(s["deadline_utc"]).timestamp()
            if deadline>time.time():
                current = eid
                started = None
                if not self.delivery.prediction(eid):
                    packet=self._snapshot(s, deadline=deadline)
                    if packet is None or time.time() >= deadline:
                        if self._recover(exclude_event=current):
                            save(self.root / "listener.json",self.saved)
                        return
                    self._decide(s,*packet,processing_started)
                    started = processing_started
                if self.delivery.flush_predictions(eid, deadline_utc=self.saved.get("cutoff"),
                                                   processing_started=started):
                    self.saved["action"]="SUBMIT"
                    self.saved.setdefault("handled_receipts", []).append(eid)
                if self.retry_wake is not None:
                    self.retry_wake.set()
        elif phase=="FINISHED":
            self._ensure_finished_cutoff()
            packet=self._snapshot(s)
            if packet is None:
                if self._recover():
                    save(self.root / "listener.json",self.saved)
                return
            bars=packet[0].get("bars")
            try:
                validate(bars)
                if bars[-1]["date"]!=s["as_of"]:
                    raise ValueError("Final snapshot date mismatch")
            except (ValueError,TypeError,OverflowError) as exc:
                self.delivery.trace(None,"VALIDATE","INVALID",None,{"reason":str(exc),"snapshot":packet[1]})
            else:
                visible = self._history(bars)
                self._settle_released(self.saved.get("event"), visible, final=True)
        self.saved["phase"]=phase
        if phase=="FINISHED":
            save(self.root / "listener.json",self.saved)
        if self._recover(exclude_event=current) or phase!="FINISHED":
            save(self.root / "listener.json",self.saved)

    def _ensure_finished_cutoff(self):
        if not self.saved.get("cutoff"):
            self.saved["cutoff"] = datetime.fromtimestamp(time.time() + 600, timezone.utc).isoformat()
            save(self.root / "listener.json",self.saved)
            if self.retry_wake is not None:
                self.retry_wake.set()

    def _recover(self, *, exclude_event=None):
        if self.retry_wake is None:
            self.delivery.flush_predictions(recover=True, deadline_utc=self.saved.get("cutoff"),
                                             exclude_event_id=exclude_event)
        # A restart can occur after a receipt is committed and before outcomes are refreshed.
        handled = self.saved.setdefault("handled_receipts", [])
        handled_ids = set(handled)
        unhandled = [eid for eid in self.delivery.accepted_event_ids() if eid not in handled_ids]
        if not unhandled:
            return False
        visible = self.visible_history().get("bars")
        if not visible:
            return False
        for eid in unhandled:
            self._settle_released(eid, visible)
            if eid == self.saved.get("event"):
                self.saved["action"] = "SUBMIT"
            handled.append(eid)
        return True

    def _retry_predictions(self):
        while True:
            self.retry_wake.clear()
            if self.halt.is_set():
                return
            try:
                cutoff = self.saved.get("cutoff")
                due = self.delivery.next_prediction_retry(cutoff)
                delay = None if due is None else due - time.time()
                if delay is not None and delay <= 0:
                    self.delivery.flush_predictions(recover=True, deadline_utc=cutoff)
                    continue
            except Exception as exc:
                self.delivery.trace(None,"ERROR","FAILED",None,{"error_type":type(exc).__name__})
                delay = 1
            self.retry_wake.wait(None if delay is None else min(delay, threading.TIMEOUT_MAX))

    def work(self):
        if self.mode=="replay":
            self._adapt()
            self.delivery.flush_evidence(self.saved.get("cutoff"))

    def _adapt(self):
        cutoff = self.saved.get("cutoff")
        if cutoff is None or time.time() < datetime.fromisoformat(cutoff).timestamp():
            self.adapter.work(current_history_version=self._current_history_version)

    def _current_history_version(self):
        bars = self.visible_history().get("bars")
        return snapshot_hash(bars) if bars else None

    def _loop(self,fn,interval):
        while not self.halt.is_set():
            try:
                fn()
            except PermissionError as exc:
                self.delivery.trace(None,"ERROR","AUTH",None,{"reason":str(exc)})
                return
            except Exception as exc:
                self.delivery.trace(None,"ERROR","FAILED",None,{"error_type":type(exc).__name__})
            self.halt.wait(interval())

    def start(self):
        if self.mode=="replay":
            if self.saved.get("phase") == "FINISHED":
                self._ensure_finished_cutoff()
            self.retry_wake = threading.Event()
            retry = threading.Thread(target=self._retry_predictions, daemon=True)
            retry.start()
            self.threads.append(retry)
            for fn,delay in [(self.tick,lambda:self.interval),
                             (self._adapt,lambda:1),
                             (lambda:self.delivery.flush_evidence(self.saved.get("cutoff")),lambda:1)]:
                t=threading.Thread(target=self._loop,args=(fn,delay),daemon=True)
                t.start()
                self.threads.append(t)

    def stop(self):
        self.halt.set()
        if self.retry_wake is not None:
            self.retry_wake.set()
        for thread in self.threads:
            thread.join(timeout=4)
