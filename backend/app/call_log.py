"""Call log: every call, every turn, tool trace and latency (SQLite)."""

import json
import sqlite3
import threading
from datetime import datetime

from app.config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    engine TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'in-progress',
    summary TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id TEXT NOT NULL REFERENCES calls(id),
    speaker TEXT NOT NULL,
    text TEXT NOT NULL,
    interrupted INTEGER NOT NULL DEFAULT 0,
    tools TEXT NOT NULL DEFAULT '[]',
    latency TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_call ON turns(call_id);
"""


def _now() -> str:
    return datetime.now(settings.timezone).isoformat(timespec="seconds")


class CallLog:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(settings.storage_dir / "calls.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def start(self, call_id: str, engine: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO calls (id, started_at, engine) VALUES (?, ?, ?)", (call_id, _now(), engine))
            self._db.commit()

    def add_turn(self, call_id: str, speaker: str, text: str, tools: list | None = None,
                 latency: dict | None = None) -> int:
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO turns (call_id, speaker, text, tools, latency, created_at) VALUES (?,?,?,?,?,?)",
                (call_id, speaker, text, json.dumps(tools or []), json.dumps(latency or {}), _now()))
            self._db.commit()
            return int(cursor.lastrowid)

    def mark_interrupted(self, call_id: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE turns SET interrupted=1 WHERE id=(SELECT MAX(id) FROM turns WHERE call_id=? AND speaker='agent')",
                (call_id,))
            self._db.commit()

    def finish(self, call_id: str, outcome: str, summary: dict) -> None:
        with self._lock:
            self._db.execute("UPDATE calls SET ended_at=?, outcome=?, summary=? WHERE id=? AND ended_at IS NULL",
                             (_now(), outcome, json.dumps(summary), call_id))
            self._db.commit()

    def list_calls(self, limit: int = 20) -> list[dict]:
        rows = self._db.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM turns t WHERE t.call_id=c.id) AS turns, "
            "(SELECT SUM(interrupted) FROM turns t WHERE t.call_id=c.id) AS interruptions "
            "FROM calls c ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "summary": json.loads(r["summary"])} for r in rows]

    def get_call(self, call_id: str) -> dict | None:
        call = self._db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        if call is None:
            return None
        turns = self._db.execute("SELECT * FROM turns WHERE call_id=? ORDER BY id", (call_id,)).fetchall()
        return {
            **dict(call),
            "summary": json.loads(call["summary"]),
            "turns": [{**dict(t), "tools": json.loads(t["tools"]), "latency": json.loads(t["latency"]),
                       "interrupted": bool(t["interrupted"])} for t in turns],
        }

    def stats(self) -> dict:
        rows = self._db.execute("SELECT outcome, COUNT(*) n FROM calls GROUP BY outcome").fetchall()
        latency = self._db.execute(
            "SELECT AVG(json_extract(latency,'$.total_ms')) FROM turns WHERE speaker='agent' "
            "AND json_extract(latency,'$.total_ms') IS NOT NULL").fetchone()[0]
        interruptions = self._db.execute("SELECT COUNT(*) FROM turns WHERE interrupted=1").fetchone()[0]
        return {"by_outcome": {r["outcome"]: r["n"] for r in rows},
                "calls": sum(r["n"] for r in rows),
                "avg_response_ms": int(latency or 0),
                "interruptions": interruptions}


call_log = CallLog()
