"""Durable per-student outboxes for predictions and operational evidence."""
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import time
import uuid

import requests


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _epoch(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("a UTC deadline must include its timezone")
    return timestamp.timestamp()


class Delivery:
    def __init__(self, root: Path, roll_no: str, session_id: str, base_url="", token="", *, http=requests):
        self.http = http
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.roll_no = roll_no
        self.session_id = session_id or ""
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.scope = (self.roll_no, self.session_id)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS outbox(
                    roll TEXT, session TEXT, kind TEXT, id TEXT, body TEXT NOT NULL,
                    deadline REAL, state TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
                    next_try REAL DEFAULT 0, receipt TEXT,
                    PRIMARY KEY (roll, session, kind, id)
                );
                CREATE TABLE IF NOT EXISTS inflight(
                    message INTEGER PRIMARY KEY, attempt INTEGER NOT NULL, started TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS prediction_activity(
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, message INTEGER NOT NULL,
                    kind TEXT NOT NULL, seconds REAL, UNIQUE(message, kind)
                );
                CREATE TABLE IF NOT EXISTS log_offsets(name TEXT PRIMARY KEY, size INTEGER NOT NULL);
            """)

    @contextmanager
    def _db(self):
        connection = sqlite3.connect(self.root / "delivery.sqlite", timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _append(self, db, filename, obj):
        # The transaction owns the log tail. Roll back bytes from interrupted writes.
        row = db.execute("SELECT size FROM log_offsets WHERE name=?", (filename,)).fetchone()
        path = self.root / filename
        with path.open("a+b") as log:
            size = row[0] if row else 0
            if log.tell() < size:
                raise IOError(f"truncated evidence file: {filename}")
            log.truncate(size)
            log.write((_json(obj) + "\n").encode())
            log.flush()
            os.fsync(log.fileno())
            db.execute("INSERT OR REPLACE INTO log_offsets VALUES (?,?)", (filename, log.tell()))

    def queue_prediction(self, payload, deadline_utc, *, processing_started=None):
        if (payload["roll_no"], payload["session_id"]) != self.scope:
            raise ValueError("prediction identity differs from delivery scope")
        body = _json(payload)
        with self._db() as db:
            queued = db.execute("""INSERT OR IGNORE INTO outbox(roll,session,kind,id,body,deadline)
                                    VALUES (?,?,'prediction',?,?,?)""",
                                (*self.scope, payload["event_id"], body, _epoch(deadline_utc)))
            if queued.rowcount and processing_started is not None:
                db.execute("INSERT INTO prediction_activity(message,kind,seconds) VALUES (?,'prepared',?)",
                           (queued.lastrowid, time.monotonic() - processing_started))
            saved = db.execute("""SELECT body FROM outbox WHERE roll=? AND session=?
                                  AND kind='prediction' AND id=?""", (*self.scope, payload["event_id"])).fetchone()
            if saved[0] != body:
                raise ValueError("event already has an immutable prediction")
        return payload

    def trace(self, event_id, action, outcome, model_version, details, evidence_id=None):
        evidence_id = evidence_id or uuid.uuid4().hex
        with self._db() as db:
            self._trace(db, evidence_id, event_id, action, outcome, model_version, details)
        return evidence_id

    def _trace(self, db, evidence_id, event_id, action, outcome, model_version, details):
        payload = dict(schema_version="1.0", session_id=self.session_id, roll_no=self.roll_no,
                       evidence_id=evidence_id, timestamp_utc=_utc(), event_id=event_id,
                       action=action, outcome=outcome, model_version=model_version, details=details)
        body = _json(payload)
        if len(body.encode()) > 65536 or len(evidence_id) > 128:
            raise ValueError("operational evidence exceeds contract size")
        inserted = db.execute("""INSERT OR IGNORE INTO outbox(roll,session,kind,id,body,state)
                                 VALUES (?,?,'evidence',?,?,?)""",
                              (*self.scope, evidence_id, body, "pending" if self.base_url else "local"))
        if inserted.rowcount:
            self._append(db, "agent_events.jsonl", payload)
        else:
            old = json.loads(db.execute("SELECT body FROM outbox WHERE roll=? AND session=? AND kind='evidence' AND id=?",
                                        (*self.scope, evidence_id)).fetchone()[0])
            if any(old[key] != val for key, val in payload.items() if key != "timestamp_utc"):
                raise ValueError("evidence ID already identifies different content")

    def prediction(self, event_id):
        with self._db() as db:
            row = db.execute("SELECT body FROM outbox WHERE roll=? AND session=? AND kind='prediction' AND id=?",
                             (*self.scope, event_id)).fetchone()
        return json.loads(row[0]) if row else None

    def latest(self):
        with self._db() as db:
            row = db.execute("""SELECT body FROM outbox AS o LEFT JOIN prediction_activity AS a
                                ON a.message=o.rowid AND a.kind='attempt'
                                WHERE roll=? AND session=? AND o.kind='prediction' AND attempts>0
                                ORDER BY a.sequence DESC, o.rowid DESC LIMIT 1""", self.scope).fetchone()
        return json.loads(row[0]) if row else None

    def last_receipt_id(self):
        with self._db() as db:
            row = db.execute("""SELECT receipt FROM outbox AS o LEFT JOIN prediction_activity AS a
                                ON a.message=o.rowid AND a.kind='receipt'
                                WHERE roll=? AND session=? AND o.kind='prediction' AND state='accepted'
                                ORDER BY a.sequence DESC, o.rowid DESC LIMIT 1""", self.scope).fetchone()
        return json.loads(row[0])["receipt_id"] if row else None

    def accepted_predictions(self):
        with self._db() as db:
            rows = db.execute("""SELECT body FROM outbox WHERE roll=? AND session=? AND kind='prediction'
                                 AND state='accepted' ORDER BY rowid""", self.scope)
            return [json.loads(row[0]) for row in rows]

    def accepted_event_ids(self):
        with self._db() as db:
            rows = db.execute("""SELECT id FROM outbox WHERE roll=? AND session=? AND kind='prediction'
                                 AND state='accepted' ORDER BY rowid""", self.scope)
            return [row["id"] for row in rows]

    def metrics(self):
        with self._db() as db:
            rows = db.execute("""SELECT state, json_extract(body,'$.status') AS status, count(*) AS n,
                                 sum(failures) AS failures FROM outbox WHERE roll=? AND session=?
                                 AND kind='prediction' GROUP BY state, status""", self.scope).fetchall()
        counts = {"PREDICTED": 0, "ABSTAINED": 0}
        for row in rows:
            if row["state"] == "accepted":
                counts[row["status"]] = row["n"]
        return {"predictions": counts, "submission_failures": sum(row["failures"] for row in rows)}

    def prediction_latencies(self):
        with self._db() as db:
            return [row[0] for row in db.execute("""SELECT seconds FROM prediction_activity AS a
                                                    JOIN outbox AS o ON a.message=o.rowid
                                                    WHERE o.roll=? AND o.session=? AND a.kind='latency'""",
                                                 self.scope)]

    def next_prediction_retry(self, deadline_utc):
        cutoff = _epoch(deadline_utc)
        if cutoff is not None and time.time() >= cutoff:
            return None
        with self._db() as db:
            return db.execute("""SELECT min(next_try) FROM outbox WHERE roll=? AND session=? AND kind='prediction'
                                 AND state='pending' AND attempts>0 AND (? IS NULL OR next_try<?)""",
                              (*self.scope, cutoff, cutoff)).fetchone()[0]

    def flush_predictions(self, event_id=None, recover=False, *, deadline_utc=None, exclude_event_id=None,
                          processing_started=None):
        return self._flush("prediction", event_id=event_id, cutoff=_epoch(deadline_utc),
                           recover=recover, exclude_event_id=exclude_event_id, processing_started=processing_started)

    def flush_evidence(self, deadline_utc=None):
        return self._flush("evidence", cutoff=_epoch(deadline_utc))

    def _flush(self, kind, *, event_id=None, cutoff=None, recover=False, exclude_event_id=None,
               processing_started=None):
        if not self.base_url:
            return 0
        now = time.time()
        if cutoff is not None and now >= cutoff:
            return 0
        with self._db() as db:
            rows = db.execute("""SELECT rowid FROM outbox WHERE roll=? AND session=? AND kind=?
                                 AND state='pending' AND next_try<=? AND (? IS NULL OR id=?)
                                 AND (? IS NULL OR id!=?) AND (NOT ? OR attempts>0)
                                 ORDER BY CASE WHEN ? THEN deadline<=? END,
                                          CASE WHEN ? THEN next_try END, rowid LIMIT ?""",
                              (*self.scope, kind, now, event_id, event_id, exclude_event_id,
                               exclude_event_id, recover, recover, now, recover, 1 if recover else -1)).fetchall()
        accepted = 0
        for row in rows:
            accepted += self._send(row[0], cutoff, recover, processing_started)
        return accepted

    def _send(self, key, cutoff, recover, processing_started):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = db.execute("SELECT * FROM outbox WHERE rowid=?", (key,)).fetchone()
            if row["state"] != "pending" or row["next_try"] > now:
                return False
            prediction = row["kind"] == "prediction"
            remaining = cutoff - now if cutoff is not None else 10
            if prediction:
                if recover:
                    remaining = min(remaining, 2)
                if row["deadline"] is not None and (not recover or row["deadline"] > now):
                    remaining = min(remaining, row["deadline"] - now)
            if remaining <= 0:
                return False
            interrupted = db.execute("SELECT attempt, started FROM inflight WHERE message=?", (key,)).fetchone()
            if interrupted:
                record = self._attempt_record(row, interrupted["attempt"], None, None, "outcome unknown after interruption")
                record["timestamp_utc"] = interrupted["started"]
                self._append(db, self._log_name(row), record)
                db.execute("UPDATE outbox SET failures=failures+1 WHERE rowid=?", (key,))
            attempt = row["attempts"] + 1
            db.execute("INSERT OR REPLACE INTO inflight VALUES (?,?,?)", (key, attempt, _utc()))
            if prediction:
                db.execute("INSERT OR REPLACE INTO prediction_activity(message,kind) VALUES (?,'attempt')", (key,))
            timeout = min(3, remaining)
            db.execute("UPDATE outbox SET attempts=?,next_try=? WHERE rowid=?", (attempt, now + 2 * timeout + 1, key))

        endpoint = "/v1/predictions" if prediction else "/v1/agent-events"
        http_status = receipt = error = None
        retry = True
        delay = 1
        post_started = time.monotonic()
        try:
            response = self.http.post(self.base_url + endpoint, data=row["body"].encode(), allow_redirects=False,
                                     headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
                                     timeout=timeout)
            http_status = response.status_code
            if http_status in (200, 201):
                result = response.json()
                if (isinstance(result, dict) and result.get("status") == "ACCEPTED"
                        and isinstance(result.get("receipt_id"), str) and result["receipt_id"]
                        and isinstance(result.get("accepted_at"), str) and result["accepted_at"]):
                    receipt = {k: result[k] for k in ("receipt_id", "accepted_at", "status")}
                else:
                    error = "invalid acceptance receipt"
            else:
                error = f"HTTP {http_status}"
                retry = http_status in (408, 429, 500, 502, 503, 504)
                after = response.headers.get("Retry-After")
                if retry and after:
                    try:
                        wait = float(after)
                    except ValueError:
                        wait = parsedate_to_datetime(after).timestamp() - time.time()
                    if math.isfinite(wait):
                        delay = max(0, wait)
        except (requests.RequestException, ValueError, TypeError, OverflowError) as exc:
            error = type(exc).__name__
        finished = time.monotonic()
        finished_at = time.time()

        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            claimed = db.execute("DELETE FROM inflight WHERE message=? AND attempt=?", (key, attempt))
            if claimed.rowcount:
                self._append(db, self._log_name(row), self._attempt_record(row, attempt, http_status, receipt, error))
            if prediction and attempt == 1:
                db.execute("""UPDATE prediction_activity SET kind='latency', seconds=coalesce(?,seconds+?)
                              WHERE message=? AND kind='prepared'""",
                           (None if processing_started is None else finished - processing_started,
                            finished - post_started, key))
            state = "accepted" if receipt else ("pending" if retry else "rejected")
            # A slow older attempt cannot overwrite the response from a newer retry.
            updated = db.execute("""UPDATE outbox SET state=?, receipt=?, failures=failures+?, next_try=?
                                    WHERE rowid=? AND state!='accepted' AND (attempts=? OR ?=1)""",
                                 (state, _json(receipt) if receipt else None, int(receipt is None),
                                  finished_at + delay, key, attempt, int(receipt is not None)))
            if receipt and updated.rowcount and prediction:
                db.execute("INSERT INTO prediction_activity(message,kind) VALUES (?,'receipt')", (key,))
                payload = json.loads(row["body"])
                event_id = row["id"]
                evidence_id = hashlib.sha256(_json([*self.scope, "SUBMIT", event_id]).encode()).hexdigest()
                self._trace(db, evidence_id, event_id, "SUBMIT", "ACCEPTED", payload.get("model_version"),
                            {"receipt_id": receipt["receipt_id"]})
        return receipt is not None and bool(updated.rowcount)

    @staticmethod
    def _log_name(row):
        return "predictions.jsonl" if row["kind"] == "prediction" else "agent_receipts.jsonl"

    def _attempt_record(self, row, attempt, http_status, receipt, error):
        log = dict(timestamp_utc=_utc(), payload=json.loads(row["body"]), http_status=http_status,
                   receipt=receipt, error=error)
        if row["kind"] == "prediction":
            log.update(roll_no=self.roll_no, session_id=self.session_id, event_id=row["id"], attempt_no=attempt)
        return log
