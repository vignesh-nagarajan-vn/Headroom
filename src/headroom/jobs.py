"""Job queue in SQLite, run by the server's worker loop. Survives restarts."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from .router import PoolExhausted
from .store import Store

log = logging.getLogger("headroom.jobs")

FINISHED = ("done", "failed", "cancelled")


class Jobs:
    def __init__(self, store: Store, execute: Callable[[dict], Awaitable[Any]],
                 clock: Callable[[], float] = time.time, max_running: int = 4):
        self.store = store
        self.execute = execute
        self.clock = clock
        self.max_running = max_running
        self.tasks: dict[str, asyncio.Task] = {}

    def create(self, kind: str, spec: dict, total: int = 1, call_id: int | None = None) -> str:
        jid = uuid.uuid4().hex[:12]
        now = self.clock()
        self.store.x("INSERT INTO jobs (id, kind, state, created, updated, spec, total, call_id)"
                     " VALUES (?,?,?,?,?,?,?,?)",
                     (jid, kind, "queued", now, now, json.dumps(spec), total, call_id))
        return jid

    def get(self, jid: str) -> dict | None:
        rows = self.store.q("SELECT * FROM jobs WHERE id = ?", (jid,))
        if not rows:
            return None
        job = dict(rows[0])
        job["spec"] = json.loads(job["spec"])
        job["output"] = json.loads(job["output"]) if job["output"] else None
        return job

    def update(self, jid: str, **fields: Any) -> None:
        if "output" in fields:
            fields["output"] = json.dumps(fields["output"])
        fields["updated"] = self.clock()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.store.x(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), jid))

    def cancel(self, jid: str) -> bool:
        job = self.get(jid)
        if job is None or job["state"] in FINISHED:
            return False
        self.update(jid, state="cancelled", finished=self.clock())
        if task := self.tasks.get(jid):
            task.cancel()
        return True

    def counts(self) -> dict[str, int]:
        rows = self.store.q("SELECT state, COUNT(*) n FROM jobs WHERE state IN"
                            " ('queued', 'running') GROUP BY state")
        out = {"queued": 0, "running": 0}
        out.update({r["state"]: r["n"] for r in rows})
        return out

    def recover(self) -> None:
        """Jobs that were running when the server stopped go back to the queue."""
        self.store.x("UPDATE jobs SET state = 'queued' WHERE state = 'running'")

    def prune(self, retention_days: int) -> None:
        cutoff = self.clock() - retention_days * 86400
        self.store.x("DELETE FROM jobs WHERE state IN ('done', 'failed', 'cancelled')"
                     " AND updated < ?", (cutoff,))

    def due(self) -> list[dict]:
        rows = self.store.q("SELECT id FROM jobs WHERE state = 'queued' AND not_before <= ?"
                            " ORDER BY created", (self.clock(),))
        return [j for r in rows if (j := self.get(r["id"]))]

    async def tick(self) -> None:
        """Start whatever is due, up to max_running at once."""
        self.tasks = {k: t for k, t in self.tasks.items() if not t.done()}
        for job in self.due():
            if len(self.tasks) >= self.max_running:
                break
            if job["id"] in self.tasks:
                continue
            self.update(job["id"], state="running", started=job["started"] or self.clock())
            self.tasks[job["id"]] = asyncio.create_task(self.run_one(job))

    async def run_one(self, job: dict) -> None:
        jid = job["id"]
        try:
            output = await self.execute(job)
        except asyncio.CancelledError:
            return
        except PoolExhausted as e:
            if self._state(jid) == "cancelled":
                return
            if e.retry_at:
                self.update(jid, state="queued", not_before=e.retry_at, error=str(e))
            else:
                self.update(jid, state="failed", error=str(e), finished=self.clock())
            return
        except Exception as e:  # a job's failure must not stop the worker loop
            log.warning("job %s failed: %s", jid, e)
            if self._state(jid) != "cancelled":
                self.update(jid, state="failed", error=f"{type(e).__name__}: {e}",
                            finished=self.clock())
            return
        if self._state(jid) != "cancelled":
            self.update(jid, state="done", output=output, error=None, finished=self.clock())
            self.store.x("UPDATE calls SET done = 1 WHERE id = ?", (job["call_id"],))

    def _state(self, jid: str) -> str | None:
        rows = self.store.q("SELECT state FROM jobs WHERE id = ?", (jid,))
        return rows[0]["state"] if rows else None

    async def run(self, poll: float = 1.0) -> None:
        self.recover()
        while True:
            try:
                await self.tick()
            except Exception:  # keep the loop alive; the next tick retries
                log.exception("job loop tick failed")
            await asyncio.sleep(poll)

    async def drain(self) -> None:
        """Run until nothing is due or running (tests)."""
        while True:
            await self.tick()
            if not self.tasks:
                return
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
