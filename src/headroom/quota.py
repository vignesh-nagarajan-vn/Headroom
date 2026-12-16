"""Free-quota tracking: configured limits, live x-ratelimit headers, local counters, cooldowns."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from .config import Config, Limits, Provider
from .providers import ProviderError, parse_seconds
from .store import Store

BACKOFF_BASE = 15.0
BACKOFF_MAX = 900.0
SERVER_ERRORS_BEFORE_COOLDOWN = 2


@dataclass
class Cooldown:
    until: float = 0.0
    failures: int = 0
    server_errors: int = 0
    unreachable: bool = False
    reason: str = ""


class Quota:
    def __init__(self, cfg: Config, store: Store, clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.store = store
        self.clock = clock
        self.cool: dict[str, Cooldown] = {}
        # (provider, model) -> {"requests": (remaining, until), "tokens": (remaining, until)}
        self.live: dict[tuple[str, str], dict[str, tuple[int, float]]] = {}

    # cooldowns ---------------------------------------------------------------------------
    def cooling(self, provider: str) -> Cooldown | None:
        c = self.cool.get(provider)
        return c if c and c.until > self.clock() else None

    def success(self, provider: str) -> None:
        c = self.cool.get(provider)
        if c:
            c.failures = c.server_errors = 0
            c.unreachable = False
            c.until = 0.0

    def failure(self, err: ProviderError) -> None:
        """429: cool down (Retry-After, else exponential backoff). Unreachable: cool down.
        Other 5xx: cool down once they repeat. 4xx: the request's fault, no cooldown."""
        c = self.cool.setdefault(err.provider, Cooldown())
        if err.rate_limited:
            reason = "rate limited"
        elif err.status == 0:
            reason = "unreachable"
        elif err.status >= 500:
            c.server_errors += 1
            if c.server_errors < SERVER_ERRORS_BEFORE_COOLDOWN:
                return
            reason = f"HTTP {err.status} repeated"
        else:
            return
        c.failures += 1
        wait = err.retry_after if err.retry_after is not None else min(
            BACKOFF_MAX, BACKOFF_BASE * 2 ** (c.failures - 1))
        c.until = self.clock() + wait
        c.unreachable = err.status == 0
        c.reason = reason

    # live headers ------------------------------------------------------------------------
    def observe(self, provider: str, model: str, headers: dict[str, str]) -> None:
        now = self.clock()
        entry = self.live.setdefault((provider, model), {})
        for kind in ("requests", "tokens"):
            rem = headers.get(f"x-ratelimit-remaining-{kind}")
            if rem is None:
                continue
            try:
                remaining = int(float(rem))
            except ValueError:
                continue
            reset = parse_seconds(headers.get(f"x-ratelimit-reset-{kind}"))
            entry[kind] = (remaining, now + (reset if reset is not None else 60.0))

    def _live(self, provider: str, model: str, kind: str) -> tuple[int, float] | None:
        v = self.live.get((provider, model), {}).get(kind)
        return v if v and v[1] > self.clock() else None

    # limits ------------------------------------------------------------------------------
    def day_start(self, p: Provider) -> float:
        now = datetime.fromtimestamp(self.clock(), UTC)
        return self.cfg.reset_for(p).last(now).timestamp()

    def day_end(self, p: Provider) -> float:
        now = datetime.fromtimestamp(self.clock(), UTC)
        return self.cfg.reset_for(p).next(now).timestamp()

    def _scopes(self, p: Provider, model: str) -> list[tuple[Limits, str | None]]:
        return [(p.limits, None), (p.models[model].limits, model)]

    def blocked(self, p: Provider, model: str, est_tokens: int) -> tuple[str, float] | None:
        """Why this target can't take a request of est_tokens now, and when that clears."""
        now = self.clock()
        if c := self.cooling(p.name):
            return ("unreachable" if c.unreachable else "cooling down"), c.until
        for kind, need in (("requests", 1), ("tokens", est_tokens)):
            live = self._live(p.name, model, kind)
            if live and live[0] < need:
                return f"out of {kind} (live)", live[1]
        day0, day1 = self.day_start(p), self.day_end(p)
        for limits, scope in self._scopes(p, model):
            if limits.rpm or limits.tpm:
                n, tok = self.store.counted(p.name, now - 60, scope)
                if limits.rpm and n + 1 > limits.rpm:
                    return "out of requests per minute", now + 60
                if limits.tpm and tok + est_tokens > limits.tpm:
                    if est_tokens > limits.tpm:
                        return "request larger than tokens per minute", day1
                    return "out of tokens per minute", now + 60
            if limits.rpd or limits.tpd:
                n, tok = self.store.counted(p.name, day0, scope)
                if limits.rpd and n + 1 > limits.rpd:
                    return "out of requests today", day1
                if limits.tpd and tok + est_tokens > limits.tpd:
                    return "out of tokens today", day1
        return None

    def left_today(self, p: Provider) -> dict:
        """Requests and tokens left today, summed over the provider's daily limits."""
        day0 = self.day_start(p)
        out: dict = {"requests": None, "requests_limit": None, "tokens": None,
                     "tokens_limit": None, "resets_at": self.day_end(p)}
        req_lim = p.limits.rpd or sum(m.limits.rpd or 0 for m in p.models.values()) or None
        tok_lim = p.limits.tpd or sum(m.limits.tpd or 0 for m in p.models.values()) or None
        n, tok = self.store.counted(p.name, day0)
        if req_lim:
            out["requests"], out["requests_limit"] = max(0, req_lim - n), req_lim
        if tok_lim:
            out["tokens"], out["tokens_limit"] = max(0, tok_lim - tok), tok_lim
        out["used_requests"], out["used_tokens"] = n, tok
        return out
