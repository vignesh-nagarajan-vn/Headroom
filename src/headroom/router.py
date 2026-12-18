"""Router: walks a task class's targets and sends the request to the first one that can take it."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import jsonschema

from .config import Config, Provider
from .privacy import redact
from .providers import Client, ProviderError, estimate_tokens
from .quota import Quota
from .store import Store

OUTPUT_RESERVE = 1024  # tokens kept free for the answer when max_tokens isn't given
CHUNK_MAX = 100_000  # largest single request digest builds, even for 1M-token models


class PoolExhausted(Exception):
    """No target can take the request. retry_at: when the earliest one frees up, if ever."""

    def __init__(self, message: str, retry_at: float | None):
        super().__init__(message)
        self.retry_at = retry_at


class StructuredOutputError(Exception):
    pass


@dataclass
class Answer:
    text: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    data: Any = None
    redactions: int = 0
    request_ids: list[int] = field(default_factory=list)


def parse_json(text: str) -> Any:
    """JSON from a model reply: bare, fenced, or embedded in prose."""
    t = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no JSON found in the reply")
    start = min(starts)
    end = t.rfind("}" if t[start] == "{" else "]")
    return json.loads(t[start:end + 1])


def schema_prompt(schema: dict) -> str:
    return ("Reply with only a JSON value that matches this JSON Schema, no prose or code "
            f"fences:\n{json.dumps(schema)}")


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z")


class Router:
    def __init__(self, cfg: Config, store: Store, client: Client, quota: Quota | None = None):
        self.cfg = cfg
        self.store = store
        self.client = client
        self.quota = quota or Quota(cfg, store)
        self._sems: dict[str, asyncio.Semaphore] = {}

    # effective config (TOML plus dashboard overrides) ---------------------------------------
    def overrides(self) -> dict:
        return self.store.get("overrides", {"providers": {}, "classes": {}})

    def provider(self, name: str) -> Provider:
        p = self.cfg.providers[name]
        o = self.overrides()["providers"].get(name, {})
        return replace(p, **{k: bool(v) for k, v in o.items() if k in ("enabled", "private_ok")})

    def targets(self, task_class: str) -> list[str]:
        order = self.overrides()["classes"].get(task_class)
        base = self.cfg.classes.get(task_class, [])
        if order and sorted(order) == sorted(base):
            return list(order)
        return list(base)

    def _sem(self, p: Provider) -> asyncio.Semaphore:
        if p.name not in self._sems:
            self._sems[p.name] = asyncio.Semaphore(p.concurrency)
        return self._sems[p.name]

    # routing ----------------------------------------------------------------------------
    async def complete(self, prompt: str, *, wait: float = 0, **kw) -> Answer:
        """Route one request. With `wait`, sleep through a short quota gap (a per-minute
        limit) instead of failing, as long as it clears within `wait` seconds."""
        while True:
            try:
                return await self._complete(prompt, **kw)
            except PoolExhausted as e:
                delay = (e.retry_at - self.quota.clock()) if e.retry_at else None
                if delay is None or delay > wait:
                    raise
                wait -= delay
                await asyncio.sleep(max(0.5, delay))

    def capacity(self, task_class: str, privacy: str, overhead: int = 0) -> int:
        """Input tokens the first usable target in a class takes in one request (0: none)."""
        for spec in self.targets(task_class):
            name, _, model = spec.partition(":")
            p = self.provider(name)
            if self._precheck(p, model, overhead + OUTPUT_RESERVE, privacy)[0]:
                continue
            caps = [p.models[model].context, CHUNK_MAX]
            caps += [x for x in (p.limits.tpm, p.models[model].limits.tpm) if x]
            return max(0, min(caps) - OUTPUT_RESERVE - overhead)
        return 0

    async def _complete(self, prompt: str, *, system: str | None = None,
                        task_class: str = "quick", privacy: str = "open",
                        schema: dict | None = None, max_tokens: int | None = None,
                        tool: str | None = None, call_id: int | None = None) -> Answer:
        if task_class not in self.cfg.classes:
            raise ValueError(f"unknown task class {task_class!r}")
        if privacy not in ("open", "private"):
            raise ValueError("privacy must be 'open' or 'private'")
        if schema is not None:
            jsonschema.Draft202012Validator.check_schema(schema)
            system = f"{system}\n\n{schema_prompt(schema)}" if system else schema_prompt(schema)
        messages = ([{"role": "system", "content": system}] if system else [])
        messages.append({"role": "user", "content": prompt})
        est_in = sum(estimate_tokens(m["content"]) for m in messages)
        est = est_in + (max_tokens or OUTPUT_RESERVE)
        log = {"tool": tool, "task_class": task_class, "call_id": call_id}

        skipped: list[tuple[str, str, float | None]] = []
        for spec in self.targets(task_class):
            name, _, model = spec.partition(":")
            p = self.provider(name)
            reason, until = self._precheck(p, model, est, privacy)
            if reason:
                skipped.append((spec, reason, until))
                continue
            sent = messages
            redactions = 0
            if not p.private_ok:
                sent = []
                for m in messages:
                    text, n = redact(m["content"])
                    redactions += n
                    sent.append({**m, "content": text})
            try:
                answer = await self._call(p, model, sent, max_tokens, log)
            except ProviderError as e:
                skipped.append((spec, str(e), None))
                continue
            answer.redactions = redactions
            if schema is not None:
                answer = await self._structured(p, model, sent, answer, schema, max_tokens, log)
            return answer

        retry = [u for _, _, u in skipped if u]
        retry_at = min(retry) if retry else None
        detail = "; ".join(f"{s}: {r}" for s, r, _ in skipped) or "no targets configured"
        when = f" Resets at {fmt_time(retry_at)}." if retry_at else ""
        raise PoolExhausted(f"Pool exhausted for {task_class} ({privacy}).{when} {detail}",
                            retry_at)

    def _precheck(self, p: Provider, model: str, est: int,
                  privacy: str) -> tuple[str | None, float | None]:
        if not p.enabled:
            return "disabled", None
        if privacy == "private" and not p.private_ok:
            return "not trusted with private input", None
        if est > p.models[model].context:
            return f"input too large for its {p.models[model].context}-token context", None
        if p.key_env and not p.key(self.cfg.secrets):
            return f"no key ({p.key_env})", None
        blocked = self.quota.blocked(p, model, est)
        if blocked:
            return blocked
        return None, None

    async def _call(self, p: Provider, model: str, messages: list[dict],
                    max_tokens: int | None, log: dict) -> Answer:
        async with self._sem(p):
            try:
                r = await self.client.chat(p, p.key(self.cfg.secrets), model, messages,
                                           max_tokens)
            except ProviderError as e:
                self.quota.failure(e, model)
                self.store.log_request(provider=p.name, model=model, status=e.status,
                                       error=str(e)[:300], ts=self.quota.clock(), **log)
                raise
        self.quota.success(p.name, model)
        self.quota.observe(p.name, model, r.headers)
        rid = self.store.log_request(provider=p.name, model=model, status=200,
                                     input_tokens=r.input_tokens, output_tokens=r.output_tokens,
                                     latency_ms=r.latency_ms, ts=self.quota.clock(), **log)
        return Answer(r.text, p.name, model, r.input_tokens, r.output_tokens, r.latency_ms,
                      request_ids=[rid])

    async def _structured(self, p: Provider, model: str, messages: list[dict], answer: Answer,
                          schema: dict, max_tokens: int | None, log: dict) -> Answer:
        """Validate against the schema; on failure retry once with the error, then give up."""
        error = ""
        for attempt in range(2):
            try:
                data = parse_json(answer.text)
                jsonschema.validate(data, schema)
                answer.data = data
                return answer
            except (ValueError, jsonschema.ValidationError) as e:
                error = e.message if isinstance(e, jsonschema.ValidationError) else str(e)
            if attempt == 1:
                break
            retry = [*messages, {"role": "assistant", "content": answer.text},
                     {"role": "user", "content": f"That reply was not valid: {error[:500]}. "
                                                 "Reply again with only the corrected JSON."}]
            try:
                again = await self._call(p, model, retry, max_tokens, log)
            except ProviderError as e:
                raise StructuredOutputError(f"{p.name}:{model} retry failed: {e}") from e
            again.input_tokens += answer.input_tokens
            again.output_tokens += answer.output_tokens
            again.latency_ms += answer.latency_ms
            again.request_ids = answer.request_ids + again.request_ids
            again.redactions = answer.redactions
            answer = again
        raise StructuredOutputError(
            f"{p.name}:{model} did not return JSON matching the schema after a retry: {error}")

    # pool state -------------------------------------------------------------------------
    def pool_state(self) -> list[dict]:
        out = []
        for name in self.cfg.providers:
            p = self.provider(name)
            left = self.quota.left_today(p)
            cool = self.quota.cooling(name)
            if not p.enabled:
                status = "disabled"
            elif p.key_env and not p.key(self.cfg.secrets):
                status = "no key"
            elif cool:
                status = "unreachable" if cool.unreachable else "cooling down"
            elif all(self.quota.blocked(p, m, 1) for m in p.models):
                status = "out of quota"
            else:
                status = "up"
            out.append({
                "name": name, "status": status, "private_ok": p.private_ok, "key_env": p.key_env,
                "enabled": p.enabled, "models": list(p.models),
                "requests_left": left["requests"], "requests_limit": left["requests_limit"],
                "tokens_left": left["tokens"], "tokens_limit": left["tokens_limit"],
                "used_requests": left["used_requests"], "used_tokens": left["used_tokens"],
                "resets_at": left["resets_at"],
                "cooldown_until": cool.until if cool else None,
                "cooldown_reason": cool.reason if cool else None,
            })
        return out
