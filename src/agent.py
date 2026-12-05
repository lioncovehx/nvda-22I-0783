"""Replay listener. A single poller owns decisions; training and evidence run separately."""
import hashlib
import json
import math
import os
from datetime import date, datetime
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


class Agent:
    @classmethod
    def from_env(cls):
        return cls(os.environ)

    def __init__(self, env):
        from src.adapt import Adapter

        self.roll = env.get("ROLL_NO", "")
        self.mode = env.get("DATA_MODE", "offline")
        self.session = env.get("SESSION_ID", "") if self.mode == "replay" else ""
        self.url = env.get("MARKET_API_URL", "").rstrip("/") if self.mode == "replay" else ""
        self.token = env.get("MARKET_API_TOKEN", "") if self.mode == "replay" else ""
        if not self.roll or self.mode not in ("offline", "replay"):
            raise ValueError("ROLL_NO and a valid DATA_MODE are required")
        if self.mode == "replay" and not all([self.url, self.token, self.session]):
            raise ValueError("Replay requires MARKET_API_URL, MARKET_API_TOKEN and SESSION_ID")
        self.limit = int(env.get("BARS_LIMIT", "750"))
        self.interval = float(env.get("POLL_SECONDS", "5"))
        if not 1 <= self.limit <= 1500 or not math.isfinite(self.interval) or self.interval <= 0:
            raise ValueError("Invalid poll interval or bars limit")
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
        self.delivery = Delivery(self.base,self.roll,self.session,self.url,self.token)
        self.adapter = Adapter(self.root,self.delivery)
        self.saved = load(self.root / "listener.json", {})
        self.halt = threading.Event()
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

    def _get(self, path):
        response = requests.get(self.url + path, headers={"Authorization":"Bearer " + self.token},
                                timeout=3, allow_redirects=False)
        if response.status_code in (401,403):
            raise PermissionError("Instructor rejected credentials or identity")
        if response.status_code in (429,503):
            from email.utils import parsedate_to_datetime
            wait = response.headers.get("Retry-After", "1")
            try:
                delay = float(wait)
            except ValueError:
                delay = parsedate_to_datetime(wait).timestamp() - time.time()
            self.resume_get = time.time() + max(0,delay)
        response.raise_for_status()
        return response.json()

    def _snapshot(self, session):
        reply = self._get(f"/v1/bars?limit={self.limit}")
        if any(reply.get(k) != session.get(k) for k in ("session_id","event_id","as_of")):
            return None
        archive = self.root / "snapshots"
        archive.mkdir(exist_ok=True)
        digest = hashlib.sha256(json.dumps(reply,ensure_ascii=False).encode()).hexdigest()
        path = archive / (digest + ".json")
        if not path.exists():
            save(path,reply)
        return reply, path.relative_to(self.root).as_posix()

    def _history(self,bars):
        old = load(self.root / "visible.json")
        if old is None:
            old = read_csv(self.dataset)
        combined = [b for b in old if b["date"] < bars[0]["date"]] + bars
        save(self.root / "visible.json",combined)
        return combined

    def _settle(self,bars):
        by_day = {b["date"]:b["close"] for b in bars}
        settled = {}
        for p in self.delivery.accepted_predictions():
            a,b = p["as_of"],p["target_date"]
            if p["status"]=="PREDICTED" and a in by_day and b in by_day:
                truth = int(by_day[b]>by_day[a])
                settled[b] = dict(event_id=p["event_id"],truth=truth,
                                  brier=(p["probability_up"]-truth)**2)
        save(self.root / "outcomes.json",settled)
        return [v["brier"] for k,v in sorted(settled.items())]

    def _decide(self,s,reply,ref):
        start = time.monotonic()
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
            visible=self._history(bars)
            losses=self._settle(visible)
            drift=self.adapter.observe(eid,visible,losses)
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
        self.delivery.queue_prediction(payload,s["deadline_utc"])
        action="PREDICT" if prob is not None else "ABSTAIN"
        trace(eid,action,reason,version,{"latency_seconds":time.monotonic()-start,"snapshot":ref})
        self.saved.update(action=action,event=eid,drift=bool(drift))

    def tick(self):
        if self.mode=="offline" or self.saved.get("phase")=="FINISHED" or time.time()<getattr(self,"resume_get",0):
            return
        s=self._get("/v1/session")
        if (s.get("session_id"),s.get("symbol"),s.get("mode"))!=(self.session,"NVDA","REPLAY"):
            raise ValueError("Unexpected instructor session identity")
        phase=s["phase"]
        if phase not in ("OPEN","WAITING","CLOSED","FINISHED"):
            raise ValueError("Unknown session phase")
        if s.get("poll_seconds") is not None:
            interval=float(s["poll_seconds"])
            if math.isfinite(interval) and interval>0:
                self.interval=interval
        if s.get("evidence_deadline_utc"):
            self.saved["cutoff"]=s["evidence_deadline_utc"]
        if phase=="OPEN":
            eid=s["event_id"]
            if not eid or date.fromisoformat(s["next_session"])<=date.fromisoformat(s["as_of"]):
                raise ValueError("Invalid event identity or target date")
            if not self.delivery.prediction(eid) and datetime.fromisoformat(s["deadline_utc"]).timestamp()>time.time():
                packet=self._snapshot(s)
                if packet is None:
                    return
                self._decide(s,*packet)
            self._submit(eid)
        elif phase=="CLOSED":
            self.delivery.flush_predictions(s.get("event_id"),recover=True)
        elif phase=="FINISHED":
            packet=self._snapshot(s)
            if packet is None:
                return
            self.delivery.flush_predictions(recover=True)
            bars=packet[0].get("bars")
            try:
                validate(bars)
                if bars[-1]["date"]!=s["as_of"]:
                    raise ValueError("Final snapshot date mismatch")
            except (ValueError,TypeError,OverflowError) as exc:
                self.delivery.trace(None,"VALIDATE","INVALID",None,{"reason":str(exc),"snapshot":packet[1]})
            else:
                visible = self._history(bars)
                self._settle(visible)
                self.adapter.refresh_history(visible)
        self.saved["phase"]=phase
        save(self.root / "listener.json",self.saved)

    def _submit(self,eid):
        if self.delivery.flush_predictions(eid):
            p=self.delivery.prediction(eid)
            self.delivery.trace(eid,"SUBMIT","ACCEPTED",p["model_version"],{"receipt_id":self.delivery.last_receipt_id()})
            self.saved["action"]="SUBMIT"

    def work(self):
        if self.mode=="replay":
            self.adapter.work()
            self.delivery.flush_evidence(self.saved.get("cutoff"))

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
            for fn,delay in [(self.tick,lambda:self.interval),
                             (self.adapter.work,lambda:1),
                             (lambda:self.delivery.flush_evidence(self.saved.get("cutoff")),lambda:1)]:
                t=threading.Thread(target=self._loop,args=(fn,delay),daemon=True)
                t.start()
                self.threads.append(t)

    def stop(self):
        self.halt.set()
        for thread in self.threads:
            thread.join(timeout=4)
