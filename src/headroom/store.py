"""SQLite: the request log (also the quota counters), tool calls, jobs and routing overrides."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, call_id INTEGER, tool TEXT, task_class TEXT,
    provider TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0, latency_ms INTEGER NOT NULL DEFAULT 0,
    status INTEGER NOT NULL, error TEXT);
CREATE INDEX IF NOT EXISTS requests_ts ON requests (provider, ts);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, tool TEXT NOT NULL, job_id TEXT,
    call_tokens INTEGER NOT NULL DEFAULT 0, result_tokens INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS calls_ts ON calls (ts);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
    updated REAL NOT NULL, spec TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 1,
    done INTEGER NOT NULL DEFAULT 0, output TEXT, error TEXT, call_id INTEGER,
    not_before REAL NOT NULL DEFAULT 0, started REAL, finished REAL);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state, created);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: Path | str):
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def x(self, sql: str, args: tuple = ()) -> int:
        """Execute a write; returns lastrowid."""
        with self._lock:
            return self._db.execute(sql, args).lastrowid or 0

    def n(self, sql: str, args: tuple = ()) -> int:
        """Execute a write; returns the number of rows changed."""
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # requests ----------------------------------------------------------------------------
    def log_request(self, *, provider: str, model: str, status: int, input_tokens: int = 0,
                    output_tokens: int = 0, latency_ms: int = 0, error: str | None = None,
                    tool: str | None = None, task_class: str | None = None,
                    call_id: int | None = None, ts: float | None = None) -> int:
        return self.x(
            "INSERT INTO requests (ts, call_id, tool, task_class, provider, model, input_tokens,"
            " output_tokens, latency_ms, status, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ts or time.time(), call_id, tool, task_class, provider, model, input_tokens,
             output_tokens, latency_ms, status, error))

    def counted(self, provider: str, since: float, model: str | None = None) -> tuple[int, int]:
        """Requests and tokens a provider counts against quota since `since`. Calls that never
        reached it (status 0) or were refused (429) don't count."""
        sql = ("SELECT COUNT(*), COALESCE(SUM(input_tokens + output_tokens), 0) FROM requests"
               " WHERE provider = ? AND ts >= ? AND status NOT IN (0, 429)")
        args: tuple = (provider, since)
        if model is not None:
            sql += " AND model = ?"
            args += (model,)
        n, tokens = self.q(sql, args)[0]
        return int(n), int(tokens)

    # kv and overrides --------------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        rows = self.q("SELECT value FROM kv WHERE key = ?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def put(self, key: str, value: Any) -> None:
        self.x("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET"
               " value = excluded.value", (key, json.dumps(value)))

    def delete(self, key: str) -> None:
        self.x("DELETE FROM kv WHERE key = ?", (key,))
