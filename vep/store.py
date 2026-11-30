"""SQLite persistence for tasks, plans, approvals, agent traces, settings and audit.

Tasks persist across approval waits, restarts and failures.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from .audit import GENESIS, event_hash, redact
from .models import ApprovalRecord, AuditEvent, Plan, Task, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plans (
    task_id TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL, hash TEXT NOT NULL,
    created_at TEXT NOT NULL, PRIMARY KEY (task_id, version));
CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY, at TEXT NOT NULL, task_id TEXT, actor TEXT NOT NULL, kind TEXT NOT NULL,
    detail TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_update BEFORE UPDATE ON approvals
    BEGIN SELECT RAISE(ABORT, 'approval records are append-only'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_delete BEFORE DELETE ON approvals
    BEGIN SELECT RAISE(ABORT, 'approval records are append-only'); END;
"""


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.clock = utcnow  # Platform may inject its clock
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL" if self.path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self._db.executescript(SCHEMA)

    # ---- tasks
    def save_task(self, task: Task) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO tasks(id, body) VALUES(?, ?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                (task.id, task.model_dump_json()),
            )

    def get_task(self, task_id: str) -> Task | None:
        row = self._db.execute("SELECT body FROM tasks WHERE id=?", (task_id,)).fetchone()
        return Task.model_validate_json(row[0]) if row else None

    def list_tasks(self) -> list[Task]:
        rows = self._db.execute("SELECT body FROM tasks").fetchall()
        tasks = [Task.model_validate_json(r[0]) for r in rows]
        return sorted(tasks, key=lambda t: t.created_at, reverse=True)

    def next_task_number(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] + 1

    # ---- plans (versioned, never overwritten)
    def save_plan(self, plan: Plan) -> tuple[int, str]:
        with self._lock:
            version = (
                self._db.execute("SELECT COALESCE(MAX(version), 0) FROM plans WHERE task_id=?", (plan.task_id,)).fetchone()[0]
                + 1
            )
            h = plan.plan_hash()
            self._db.execute(
                "INSERT INTO plans(task_id, version, body, hash, created_at) VALUES(?,?,?,?,?)",
                (plan.task_id, version, plan.canonical_json(), h, utcnow().isoformat()),
            )
            return version, h

    def latest_plan(self, task_id: str) -> tuple[Plan, int, str] | None:
        row = self._db.execute(
            "SELECT body, version, hash FROM plans WHERE task_id=? ORDER BY version DESC LIMIT 1", (task_id,)
        ).fetchone()
        if not row:
            return None
        return Plan.model_validate_json(row[0]), row[1], row[2]

    # ---- approvals (append-only)
    def insert_approval(self, record: ApprovalRecord) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO approvals(id, task_id, body) VALUES(?,?,?)", (record.id, record.task_id, record.model_dump_json())
            )

    def approvals_for(self, task_id: str) -> list[ApprovalRecord]:
        rows = self._db.execute("SELECT body FROM approvals WHERE task_id=? ORDER BY rowid", (task_id,)).fetchall()
        return [ApprovalRecord.model_validate_json(r[0]) for r in rows]

    # ---- agent traces (what the agent saw and did, for review)
    def add_trace(self, task_id: str, kind: str, body: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO traces(task_id, at, kind, body) VALUES(?,?,?,?)",
                (task_id, utcnow().isoformat(), kind, json.dumps(redact(body), default=str)),
            )

    def traces_for(self, task_id: str) -> list[dict[str, Any]]:
        rows = self._db.execute("SELECT at, kind, body FROM traces WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        return [{"at": r[0], "kind": r[1], "body": json.loads(r[2])} for r in rows]

    # ---- settings
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
            )

    # ---- audit (hash chained, append-only)
    def audit(self, actor: str, kind: str, detail: dict[str, Any], task_id: str | None = None) -> AuditEvent:
        with self._lock:
            row = self._db.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = (row[0] + 1, row[1]) if row else (1, GENESIS)
            at = utcnow().isoformat()
            clean = json.loads(json.dumps(redact(detail), default=str))
            h = event_hash(prev, seq, at, task_id, actor, kind, clean)
            self._db.execute(
                "INSERT INTO audit(seq, at, task_id, actor, kind, detail, prev_hash, hash) VALUES(?,?,?,?,?,?,?,?)",
                (seq, at, task_id, actor, kind, json.dumps(clean, sort_keys=True), prev, h),
            )
            return AuditEvent(
                seq=seq, at=datetime.fromisoformat(at), task_id=task_id, actor=actor, kind=kind, detail=clean, prev_hash=prev, hash=h
            )

    def audit_events(self, task_id: str | None = None) -> list[AuditEvent]:
        if task_id:
            rows = self._db.execute("SELECT * FROM audit WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
        else:
            rows = self._db.execute("SELECT * FROM audit ORDER BY seq").fetchall()
        return [
            AuditEvent(seq=r[0], at=datetime.fromisoformat(r[1]), task_id=r[2], actor=r[3], kind=r[4],
                       detail=json.loads(r[5]), prev_hash=r[6], hash=r[7])
            for r in rows
        ]

    def verify_audit_chain(self) -> tuple[bool, str]:
        prev = GENESIS
        for e in self.audit_events():
            if e.prev_hash != prev:
                return False, f"chain broken before event {e.seq}"
            expected = event_hash(prev, e.seq, e.at.isoformat(), e.task_id, e.actor, e.kind, e.detail)
            if expected != e.hash:
                return False, f"event {e.seq} was modified"
            prev = e.hash
        return True, "audit chain intact"
