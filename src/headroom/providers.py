"""One client for every provider: the OpenAI-compatible chat completions API."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime

import httpx

from .config import Provider


@dataclass
class ChatResult:
    text: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    headers: dict[str, str] = field(default_factory=dict)


EMPTY = 422  # logged status for a 200 with no answer text, e.g. a reasoning model out of budget


class ProviderError(Exception):
    """A failed call. status 0 means the provider could not be reached."""

    def __init__(self, provider: str, status: int, message: str,
                 retry_after: float | None = None):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.status = status
        self.retry_after = retry_after

    @property
    def rate_limited(self) -> bool:
        return self.status == 429

    @property
    def empty(self) -> bool:
        return self.status == EMPTY

    @property
    def server_error(self) -> bool:
        return self.status == 0 or self.status >= 500


_DURATION = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?"
                       r"(?:(\d+(?:\.\d+)?)ms)?$")


def parse_seconds(value: str | None) -> float | None:
    """Retry-After (seconds or HTTP date) or a duration like '2m59.5s' / '120ms'."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    m = _DURATION.match(value)
    if m and any(m.groups()):
        h, mi, s, ms = (float(g) if g else 0.0 for g in m.groups())
        return h * 3600 + mi * 60 + s + ms / 1000
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class Client:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(transport=transport)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def chat(self, provider: Provider, key: str | None, model: str,
                   messages: list[dict], max_tokens: int | None = None,
                   json_mode: bool = False) -> ChatResult:
        body: dict = {"model": model, "messages": messages}
        if max_tokens:
            body["max_tokens"] = max_tokens
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        start = time.monotonic()
        try:
            r = await self._http.post(f"{provider.base_url}/chat/completions", json=body,
                                      headers=headers, timeout=provider.timeout)
        except httpx.TimeoutException as e:
            raise ProviderError(provider.name, 0, "timed out") from e
        except httpx.HTTPError as e:
            raise ProviderError(provider.name, 0, f"unreachable ({type(e).__name__})") from e
        latency = int((time.monotonic() - start) * 1000)
        hdrs = {k.lower(): v for k, v in r.headers.items()
                if k.lower().startswith("x-ratelimit") or k.lower() == "retry-after"}
        if r.status_code >= 400:
            raise ProviderError(provider.name, r.status_code,
                                f"HTTP {r.status_code}: {_error_text(r)}",
                                parse_seconds(r.headers.get("retry-after")))
        try:
            data = r.json()
            choice = data["choices"][0]
            text = choice["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise ProviderError(provider.name, r.status_code, "malformed response") from e
        if not text.strip():
            # reasoning models can spend the whole budget thinking and return no answer
            raise ProviderError(provider.name, EMPTY,
                                f"empty answer (finish_reason {choice.get('finish_reason')})")
        usage = data.get("usage") or {}
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
        return ChatResult(
            text=text,
            input_tokens=int(usage.get("prompt_tokens") or max(1, prompt_chars // 4)),
            output_tokens=int(usage.get("completion_tokens") or estimate_tokens(text)),
            latency_ms=latency,
            headers=hdrs,
        )


def _error_text(r: httpx.Response) -> str:
    try:
        err = r.json().get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        return str(msg or r.text)[:300]
    except (ValueError, AttributeError):
        return r.text[:300]
