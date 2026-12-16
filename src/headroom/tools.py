"""What Claude calls: ask, digest, map, submit, status, result, cancel, pool."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from typing import Any

from .config import Config
from .digest import DigestError, answer_question, gather
from .jobs import Jobs
from .providers import estimate_tokens
from .router import Answer, PoolExhausted, Router, StructuredOutputError
from .store import Store
from .usage import Usage

MAP_PARALLEL = 4
MAX_MAP_ITEMS = 1000
SYNC_WAIT = 75  # seconds a sync call waits out a per-minute limit

# Failures Claude should see the reason for.
EXPECTED = (ValueError, PoolExhausted, StructuredOutputError, DigestError)


class ToolError(ValueError):
    pass


def iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes") if ts else None


class Headroom:
    def __init__(self, cfg: Config, store: Store, router: Router, usage: Usage | None = None):
        self.cfg = cfg
        self.store = store
        self.router = router
        self.usage = usage
        self.jobs = Jobs(store, self._execute)

    # accounting: what each tool call cost Claude, to set against what the pool did ------------
    def _open_call(self, tool: str, args: dict, job_id: str | None = None) -> int:
        tokens = estimate_tokens(json.dumps(args, default=str))
        return self.store.x("INSERT INTO calls (ts, tool, job_id, call_tokens) VALUES (?,?,?,?)",
                            (time.time(), tool, job_id, tokens))

    def _close_call(self, call_id: int, result: dict) -> dict:
        tokens = estimate_tokens(json.dumps(result, default=str))
        self.store.x("UPDATE calls SET result_tokens = ?, done = 1 WHERE id = ?",
                     (tokens, call_id))
        row = self.store.q(
            "SELECT c.call_tokens, COALESCE(SUM(r.input_tokens + r.output_tokens), 0) pool"
            " FROM calls c LEFT JOIN requests r ON r.call_id = c.id AND r.status = 200"
            " WHERE c.id = ? GROUP BY c.id", (call_id,))[0]
        saved = row["pool"] - row["call_tokens"] - tokens - self.cfg.overhead_tokens
        result["claude_tokens_saved_est"] = max(0, saved)
        return result

    @staticmethod
    def _answer(a: Answer) -> dict:
        out: dict[str, Any] = {"answer": a.data if a.data is not None else a.text,
                               "provider": a.provider, "model": a.model,
                               "tokens": {"input": a.input_tokens, "output": a.output_tokens},
                               "latency_ms": a.latency_ms}
        if a.redactions:
            out["redacted_secrets"] = a.redactions
        return out

    # sync tools ---------------------------------------------------------------------------
    async def ask(self, prompt: str, context: str = "", schema: dict | None = None,
                  task_class: str = "quick", privacy: str = "open", *,
                  call_id: int | None = None, wait: float = SYNC_WAIT) -> dict:
        own = call_id is None
        if own:
            call_id = self._open_call("ask", {"prompt": prompt, "context": context,
                                              "schema": schema})
        full = f"{prompt}\n\nContext:\n{context}" if context else prompt
        a = await self.router.complete(full, task_class=task_class, privacy=privacy,
                                       schema=schema, tool="ask", call_id=call_id, wait=wait)
        out = self._answer(a)
        return self._close_call(call_id, out) if own else out

    async def digest(self, paths: list[str], question: str, schema: dict | None = None,
                     privacy: str = "open", task_class: str = "long", *,
                     call_id: int | None = None, wait: float = SYNC_WAIT) -> dict:
        if not paths:
            raise ToolError("give at least one absolute path or glob")
        own = call_id is None
        if own:
            call_id = self._open_call("digest", {"paths": paths, "question": question,
                                                 "schema": schema})
        g = await asyncio.to_thread(gather, self.cfg, paths)
        if g.private:
            privacy = "private"
        docs = [f"=== {p} ===\n{text}" for p, text in g.files]
        r = await answer_question(self.router, docs, question, schema=schema, privacy=privacy,
                                  task_class=task_class, tool="digest", call_id=call_id,
                                  wait=wait)
        out = self._answer(r.answer)
        out.update({
            "files_read": [str(p) for p, _ in g.files], "bytes_read": g.bytes_read,
            "chunks": r.chunks, "privacy": privacy, "targets": r.targets,
            "tokens": {"input": r.input_tokens, "output": r.output_tokens},
        })
        if g.skipped:
            out["skipped"] = g.skipped
        return self._close_call(call_id, out) if own else out

    # jobs ---------------------------------------------------------------------------------
    def map(self, template: str, items: list[Any], schema: dict | None = None,
            task_class: str = "bulk", privacy: str = "open") -> dict:
        if "{item}" not in template:
            raise ToolError("template must contain {item}")
        if not items:
            raise ToolError("items is empty")
        if len(items) > MAX_MAP_ITEMS:
            raise ToolError(f"at most {MAX_MAP_ITEMS} items per map")
        self._check_args(task_class, privacy)
        spec = {"template": template, "items": items, "schema": schema,
                "task_class": task_class, "privacy": privacy}
        call_id = self._open_call("map", spec)
        jid = self.jobs.create("map", spec, total=len(items), call_id=call_id)
        self.store.x("UPDATE calls SET job_id = ? WHERE id = ?", (jid, call_id))
        return {"job_id": jid, "items": len(items), "state": "queued"}

    def submit(self, task: str, inputs: str = "", paths: list[str] | None = None,
               schema: dict | None = None, task_class: str = "long",
               privacy: str = "open") -> dict:
        self._check_args(task_class, privacy)
        spec = {"task": task, "inputs": inputs, "paths": paths or [], "schema": schema,
                "task_class": task_class, "privacy": privacy}
        call_id = self._open_call("submit", spec)
        jid = self.jobs.create("submit", spec, call_id=call_id)
        self.store.x("UPDATE calls SET job_id = ? WHERE id = ?", (jid, call_id))
        return {"job_id": jid, "state": "queued"}

    def _check_args(self, task_class: str, privacy: str) -> None:
        if task_class not in self.cfg.classes:
            raise ToolError(f"task_class must be one of {', '.join(self.cfg.classes)}")
        if privacy not in ("open", "private"):
            raise ToolError("privacy must be 'open' or 'private'")

    async def _execute(self, job: dict) -> Any:
        spec, cid = job["spec"], job["call_id"]
        if job["kind"] == "submit":
            if spec["paths"]:
                question = f"{spec['task']}\n\n{spec['inputs']}".strip()
                return await self.digest(spec["paths"], question, spec["schema"],
                                         spec["privacy"], spec["task_class"], call_id=cid,
                                         wait=0)
            return await self.ask(spec["task"], spec["inputs"], spec["schema"],
                                  spec["task_class"], spec["privacy"], call_id=cid, wait=0)
        return await self._run_map(job)

    async def _run_map(self, job: dict) -> list[dict]:
        """Items already finished (before a restart or a quota wait) are kept, not redone."""
        spec, jid = job["spec"], job["id"]
        results: list[dict | None] = job["output"] or [None] * len(spec["items"])
        sem = asyncio.Semaphore(MAP_PARALLEL)
        exhausted: list[PoolExhausted] = []

        async def one(i: int, item: Any) -> None:
            async with sem:
                if exhausted:
                    return
                text = item if isinstance(item, str) else json.dumps(item)
                prompt = spec["template"].replace("{item}", text)
                try:
                    a = await self.router.complete(
                        prompt, task_class=spec["task_class"], privacy=spec["privacy"],
                        schema=spec["schema"], tool="map", call_id=job["call_id"])
                    results[i] = {"item": i, "output": a.data if a.data is not None else a.text,
                                  "provider": a.provider, "model": a.model}
                except PoolExhausted as e:
                    if e.retry_at:
                        exhausted.append(e)
                        return
                    results[i] = {"item": i, "error": str(e)}
                except EXPECTED as e:
                    results[i] = {"item": i, "error": str(e)}
                done = sum(r is not None for r in results)
                self.jobs.update(jid, output=results, done=done)

        await asyncio.gather(*(one(i, it) for i, it in enumerate(spec["items"])
                               if results[i] is None))
        if exhausted:
            self.jobs.update(jid, output=results)
            raise exhausted[0]
        return results  # type: ignore[return-value]

    def _job(self, job_id: str) -> dict:
        job = self.jobs.get(job_id)
        if job is None:
            raise ToolError(f"no job {job_id!r} (finished jobs are cleared after "
                            f"{self.cfg.retention_days} days)")
        return job

    def status(self, job_id: str) -> dict:
        job = self._job(job_id)
        out = {"job_id": job_id, "kind": job["kind"], "state": job["state"],
               "done": job["done"], "total": job["total"]}
        if job["state"] == "queued" and job["not_before"] > time.time():
            out["waiting_for_quota_until"] = iso(job["not_before"])
        if job["error"]:
            out["note" if job["state"] == "queued" else "error"] = job["error"]
        return out

    def result(self, job_id: str) -> dict:
        job = self._job(job_id)
        if job["state"] != "done":
            return self.status(job_id)
        out: dict[str, Any] = {"job_id": job_id, "state": "done",
                               "time_s": round((job["finished"] or 0) - job["created"], 1)}
        if job["kind"] == "map":
            out["items"] = job["output"]
            rows = self.store.q("SELECT provider, model, SUM(input_tokens) i,"
                                " SUM(output_tokens) o FROM requests WHERE call_id = ? AND"
                                " status = 200 GROUP BY provider, model", (job["call_id"],))
            out["targets"] = [f"{r['provider']}:{r['model']}" for r in rows]
            out["tokens"] = {"input": sum(r["i"] for r in rows),
                             "output": sum(r["o"] for r in rows)}
        else:
            out.update(job["output"])
        return self._close_call(job["call_id"], out)

    def cancel(self, job_id: str) -> dict:
        self._job(job_id)
        return {"job_id": job_id, "cancelled": self.jobs.cancel(job_id)}

    def window(self) -> dict | None:
        if self.usage is None:
            return None
        w = self.usage.window()
        out = {"used_pct": w["used_pct"], "source": w["source"],
               "resets_at": iso(w["resets_at"])}
        if w["used_pct"] is None:
            out["note"] = "not calibrated yet: no limit hit or status line data recorded"
        return out

    def pool(self) -> dict:
        providers = []
        for p in self.router.pool_state():
            row = {"name": p["name"], "status": p["status"], "private_ok": p["private_ok"]}
            if p["requests_left"] is not None:
                row["requests_left_today"] = p["requests_left"]
            if p["tokens_left"] is not None:
                row["tokens_left_today"] = p["tokens_left"]
            if p["status"] in ("cooling down", "unreachable"):
                row["until"] = iso(p["cooldown_until"])
            elif p["status"] == "out of quota":
                row["resets_at"] = iso(p["resets_at"])
            providers.append(row)
        up = sum(p["status"] == "up" for p in providers)
        return {"providers": providers, "up": f"{up}/{len(providers)}",
                "claude_window": self.window(), "queue": self.jobs.counts()}

    def housekeeping(self) -> None:
        self.jobs.prune(self.cfg.retention_days)
        cutoff = time.time() - 400 * 86400  # keep a year of request history for the dashboard
        self.store.x("DELETE FROM requests WHERE ts < ?", (cutoff,))
        self.store.x("DELETE FROM calls WHERE ts < ?", (cutoff,))
