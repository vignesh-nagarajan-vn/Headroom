import asyncio
from datetime import UTC, datetime

import pytest

from headroom.privacy import MASK, blocked_file, redact
from headroom.providers import Client
from headroom.quota import Quota
from headroom.router import PoolExhausted, Router, StructuredOutputError
from headroom.store import Store

GROQ, GEMINI, LYRA = "api.groq.com", "generativelanguage.googleapis.com", "lyra"


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 16, 15, 0, tzinfo=UTC).timestamp())


@pytest.fixture
def router(cfg, mock, clock, tmp_path):
    store = Store(tmp_path / "h.db")
    return Router(cfg, store, Client(mock.transport), Quota(cfg, store, clock))


GPT = "openai/gpt-oss-120b"


def run(coro):
    return asyncio.run(coro)


def test_first_target_answers(router, mock):
    a = run(router.complete("hi", task_class="quick"))
    assert (a.provider, a.model, a.text) == ("groq", "openai/gpt-oss-120b", "ok")
    assert mock.calls[0]["auth"] == "Bearer test-key"


def test_429_cools_down_and_falls_through(router, mock, clock):
    mock.script[GROQ] = [(429, "slow down", {"retry-after": "30"})]
    a = run(router.complete("hi", task_class="quick"))
    assert a.provider == "gemini"
    assert router.quota.cooling("groq", GPT).until == clock.t + 30
    mock.script.pop(GROQ)
    run(router.complete("hi", task_class="quick"))
    assert [c["host"] for c in mock.calls] == [GROQ, GEMINI, GEMINI]  # groq skipped
    clock.t += 31
    assert run(router.complete("hi", task_class="quick")).provider == "groq"


def test_empty_answer_falls_through_without_cooldown(router, mock):
    # a reasoning model that spends its whole budget thinking returns 200 with no content
    mock.script[GROQ] = [(200, "", {})]
    a = run(router.complete("hi", task_class="quick"))
    assert a.provider == "gemini" and a.text == "ok"
    assert router.quota.cooling("groq", GPT) is None
    rows = router.store.q("SELECT provider, status, error FROM requests ORDER BY id")
    assert [(r["provider"], r["status"]) for r in rows] == [("groq", 422), ("gemini", 200)]
    assert "empty answer" in rows[0]["error"]


def test_repeated_5xx_cools_down_with_backoff(router, mock, clock):
    mock.script[GROQ] = [(503, "busy", {})]
    run(router.complete("hi"))
    assert router.quota.cooling("groq", GPT) is None  # one 5xx is not enough
    run(router.complete("hi"))
    first = router.quota.cooling("groq", GPT).until - clock.t
    clock.t += first + 1
    run(router.complete("hi"))
    assert router.quota.cooling("groq", GPT).until - clock.t == first * 2


def test_one_overloaded_model_leaves_the_providers_others_up(router, mock):
    mock.script[GEMINI] = [(429, "busy", {}), (200, "ok", {})]
    a = run(router.complete("hi", task_class="long"))
    assert (a.provider, a.model) == ("gemini", "gemini-4-hydrogen")
    assert router.quota.cooling("gemini") is None
    assert {p["name"]: p["status"] for p in router.pool_state()}["gemini"] == "up"


def test_short_retry_after_backs_off_when_it_keeps_failing(router, mock, clock):
    mock.script[GROQ] = [(429, "busy", {"retry-after": "5"})]
    waits = []
    for _ in range(4):
        run(router.complete("hi"))
        waits.append(router.quota.cooling("groq", GPT).until - clock.t)
        clock.t += waits[-1] + 1
    assert waits == [5, 15, 30, 60]


def test_long_class_reaches_nvidia_when_gemini_and_openrouter_are_busy(router, mock):
    mock.script[GEMINI] = mock.script["openrouter.ai"] = [(429, "busy", {})]
    assert run(router.complete("hi", task_class="long")).provider == "nvidia"


def test_unreachable_lyra_shows_as_unreachable(router, mock):
    def handler(req):
        if req.url.host == LYRA:
            raise __import__("httpx").ConnectError("no route")
        return mock.handler(req)

    router.client = Client(__import__("httpx").MockTransport(handler))
    a = run(router.complete("hi", task_class="bulk"))
    assert a.provider == "groq"
    states = {p["name"]: p["status"] for p in router.pool_state()}
    assert states["lyra"] == "unreachable" and states["groq"] == "up"


def test_rolling_minute_window(router, clock, cfg):
    cfg.providers["groq"].models["openai/gpt-oss-120b"].limits.rpm = 2
    providers = [run(router.complete("hi")).provider for _ in range(3)]
    assert providers == ["groq", "groq", "gemini"]
    clock.t += 61
    assert run(router.complete("hi")).provider == "groq"


def test_daily_limit_resets_at_configured_time(router, clock, cfg):
    # Gemini resets at midnight Pacific: 08:00 UTC in December.
    cfg.classes["long"] = ["gemini:gemini-3.8-flash"]
    cfg.providers["gemini"].models["gemini-3.8-flash"].limits.rpd = 1
    clock.t = datetime(2026, 12, 16, 7, 0, tzinfo=UTC).timestamp()
    run(router.complete("hi", task_class="long"))
    with pytest.raises(PoolExhausted) as e:
        run(router.complete("hi", task_class="long"))
    assert e.value.retry_at == datetime(2026, 12, 16, 8, 0, tzinfo=UTC).timestamp()
    assert "Resets at" in str(e.value) and "out of requests today" in str(e.value)
    clock.t = e.value.retry_at + 1
    assert run(router.complete("hi", task_class="long")).provider == "gemini"


def test_token_limits_and_context_fit(router, cfg):
    cfg.classes["quick"] = ["groq:openai/gpt-oss-120b", "gemini:gemini-3.8-flash"]
    big = "x" * 4 * 20_000  # ~20K tokens: over groq's 8K tokens per minute
    assert run(router.complete(big)).provider == "gemini"
    huge = "x" * 4 * 1_100_000  # larger than every context
    with pytest.raises(PoolExhausted, match="too large"):
        run(router.complete(huge))


def test_live_headers_block_until_reset(router, mock, clock):
    mock.script[GROQ] = [(200, "ok", {"x-ratelimit-remaining-requests": "0",
                                      "x-ratelimit-reset-requests": "2m"})]
    assert run(router.complete("hi")).provider == "groq"
    assert run(router.complete("hi")).provider == "gemini"
    clock.t += 121
    mock.script.pop(GROQ)
    assert run(router.complete("hi")).provider == "groq"


def test_private_requests_only_reach_private_ok(router, mock, cfg):
    a = run(router.complete("my private code", task_class="quick", privacy="private"))
    assert a.provider == "lyra" and [c["host"] for c in mock.calls] == [LYRA]
    cfg.providers["lyra"].enabled = False
    with pytest.raises(PoolExhausted) as e:
        run(router.complete("x", privacy="private"))
    assert e.value.retry_at is None and "not trusted" in str(e.value)


def test_cloud_providers_get_redacted_input(router, mock):
    secret = "GROQ_API_KEY=gsk_abcdefghijklmnopqrstuvwxyz123456"
    a = run(router.complete(f"what is this?\n{secret}"))
    sent = mock.calls[-1]["body"]["messages"][-1]["content"]
    assert "gsk_" not in sent and MASK in sent and a.redactions == 1
    run(router.complete(secret, privacy="private"))
    assert "gsk_" in mock.calls[-1]["body"]["messages"][-1]["content"]  # Lyra sees it as is


def test_overrides_disable_and_reorder(router):
    router.store.put("overrides", {"providers": {"groq": {"enabled": False}},
                                   "classes": {}})
    assert run(router.complete("hi")).provider == "gemini"
    order = list(reversed(router.cfg.classes["quick"]))
    router.store.put("overrides", {"providers": {}, "classes": {"quick": order}})
    assert run(router.complete("hi")).provider == "lyra"


def test_structured_output_retries_once(router, mock):
    schema = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}
    mock.script[GROQ] = [(200, "sure: {\"n\": \"two\"}", {}), (200, "```json\n{\"n\": 2}\n```", {})]
    a = run(router.complete("count", schema=schema))
    assert a.data == {"n": 2} and len(a.request_ids) == 2
    assert "JSON Schema" in mock.calls[0]["body"]["messages"][0]["content"]
    assert "not valid" in mock.calls[1]["body"]["messages"][-1]["content"]

    mock.script[GROQ] = [(200, "no json here", {})]
    with pytest.raises(StructuredOutputError, match="after a retry"):
        run(router.complete("count", schema=schema))


def test_redactor_patterns():
    text = "\n".join([
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
        "key: sk-ant-api03-" + "a" * 40,
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123",
        "export DB_PASSWORD=hunter2",
        "AWS=AKIAABCDEFGHIJKLMNOP",
        "DEBUG=true",
        "timeout = 30",
        "api_key = os.environ['KEY']",
    ])
    out, n = redact(text)
    assert n == 5
    for gone in ("PRIVATE KEY", "sk-ant", "abcdefghijklmnopqrstuvwxyz0123", "hunter2", "AKIA"):
        assert gone not in out
    for kept in ("DEBUG=true", "timeout = 30", "os.environ['KEY']"):
        assert kept in out


@pytest.mark.parametrize("name,blocked", [
    (".env", True), (".env.local", True), ("server.pem", True), ("tls.key", True),
    ("id_ed25519", True), ("aws_credentials.json", True), ("client_secret.json", True),
    ("main.py", False), ("keys.md", False), ("environment.yml", False),
])
def test_blocked_files(tmp_path, name, blocked):
    assert blocked_file(tmp_path / name) is blocked
