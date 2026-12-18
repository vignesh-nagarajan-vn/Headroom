import asyncio
import json

import httpx
import httpx2
import pytest

from headroom.digest import DigestError, chunk, gather
from headroom.providers import Client
from headroom.router import Router
from headroom.server import build_app
from headroom.store import Store
from headroom.tools import Headroom, ToolError


def make(cfg, mock, db=None):
    store = Store(db or cfg.home / "h.db")
    return Headroom(cfg, store, Router(cfg, store, Client(mock.transport)))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def work(cfg):
    root = cfg.allowed_roots[0]
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("def main():\n    return 42\n")
    (root / "src" / "util.py").write_text("X = 1\n")
    (root / ".env").write_text("TOKEN=abc\n")
    (root / "server.pem").write_text("-----BEGIN PRIVATE KEY-----\n")
    return root


# digest -----------------------------------------------------------------------------------

def test_digest_reads_files_itself(cfg, mock, work):
    h = make(cfg, mock)
    out = run(h.digest([str(work / "**" / "*")], "what does main return?"))
    src = work / "src"
    assert sorted(out["files_read"]) == [str(src / "app.py"), str(src / "util.py")]
    reasons = {s["reason"] for s in out["skipped"]}
    assert reasons == {"secrets file, never read"}
    sent = mock.calls[-1]["body"]["messages"][-1]["content"]
    assert "return 42" in sent and "TOKEN=abc" not in sent
    assert out["chunks"] == 1 and out["claude_tokens_saved_est"] >= 0


def test_digest_path_rules(cfg, mock, work, tmp_path):
    with pytest.raises(DigestError, match="absolute"):
        gather(cfg, ["src/*.py"])
    outside = tmp_path / "outside.txt"
    outside.write_text("secret plans")
    with pytest.raises(DigestError, match="outside allowed_roots"):
        gather(cfg, [str(outside)])
    g = gather(cfg, [str(work / "src" / "*.py")], max_bytes=30)  # app.py is 28 bytes
    assert [p.name for p, _ in g.files] == ["app.py"]
    assert g.skipped[0]["reason"].startswith("over the 30-byte cap")


def test_private_paths_force_private(cfg, mock, work):
    cfg.private_paths = [work / "src"]
    out = run(make(cfg, mock).digest([str(work / "src" / "app.py")], "q"))
    assert out["privacy"] == "private" and out["provider"] == "lyra"


def test_chunking_splits_by_lines_and_keeps_names(tmp_path):
    text = "".join(f"line {i}\n" for i in range(1, 2001))
    parts = chunk([(tmp_path / "big.log", text)], budget_tokens=1000)
    header = len(f"=== {tmp_path / 'big.log'} (from line 9999) ===\n")
    assert len(parts) > 1 and all(len(p) <= 4000 + header for p in parts)
    assert parts[1].startswith(f"=== {tmp_path / 'big.log'} (from line")
    assert "".join(p.split("===\n", 1)[1] for p in parts) == text


def test_digest_map_reduces_big_inputs(cfg, mock, work):
    cfg.classes["long"] = ["groq:openai/gpt-oss-120b"]  # 8K tokens per minute
    cfg.providers["groq"].models["openai/gpt-oss-120b"].limits.tpm = 100_000
    cfg.providers["groq"].models["openai/gpt-oss-120b"].limits.rpd = None
    cfg.providers["groq"].models["openai/gpt-oss-120b"].limits.tpd = None
    cfg.providers["groq"].models["openai/gpt-oss-120b"].context = 8000
    (work / "big.log").write_text("".join(f"event {i} ok\n" for i in range(12000)))
    mock.reply = lambda body: "NONE" if "event 5" not in body["messages"][-1]["content"] \
        else "event 5 found"
    out = run(make(cfg, mock).digest([str(work / "big.log")], "is event 5 there?"))
    assert out["chunks"] > 1
    assert len(mock.calls) == out["chunks"] + 1  # map calls plus one reduce
    final = mock.calls[-1]["body"]["messages"]
    assert "notes" in final[0]["content"] and "event 5 found" in final[-1]["content"]


# jobs -------------------------------------------------------------------------------------

def test_map_job_one_entry_per_item(cfg, mock):
    h = make(cfg, mock)
    mock.reply = lambda body: body["messages"][-1]["content"].upper()
    jid = h.map("say {item}", ["a", "b", {"c": 1}])["job_id"]
    run(h.jobs.drain())
    r = h.result(jid)
    assert [i["output"] for i in r["items"]] == ["SAY A", "SAY B", 'SAY {"C": 1}']
    assert r["tokens"]["input"] > 0 and "claude_tokens_saved_est" in r
    with pytest.raises(ToolError, match="item"):
        h.map("no placeholder", ["a"])


def test_map_item_errors_and_quota_wait(cfg, mock):
    cfg.classes["bulk"] = ["groq:openai/gpt-oss-20b"]
    cfg.providers["groq"].models["openai/gpt-oss-20b"].limits.rpd = 2
    h = make(cfg, mock)
    jid = h.map("{item}", ["a", "b", "c"])["job_id"]
    run(h.jobs.drain())
    s = h.status(jid)
    assert s["state"] == "queued" and s["done"] == 2 and "waiting_for_quota_until" in s
    assert "Pool exhausted" in s["note"]


def test_jobs_survive_restart(cfg, mock):
    h = make(cfg, mock)
    jid = h.submit("summarize", "some text")["job_id"]
    h.jobs.update(jid, state="running")  # the server died mid-job
    h.store.close()
    h2 = make(cfg, mock)
    h2.jobs.recover()
    assert h2.status(jid)["state"] == "queued"
    run(h2.jobs.drain())
    r = h2.result(jid)
    assert r["state"] == "done" and r["answer"] == "ok"


def test_cancel(cfg, mock):
    h = make(cfg, mock)
    jid = h.submit("x")["job_id"]
    assert h.cancel(jid)["cancelled"] is True
    run(h.jobs.drain())
    assert h.status(jid)["state"] == "cancelled" and h.cancel(jid)["cancelled"] is False


def test_pool_summary(cfg, mock):
    cfg.providers["lyra"].enabled = False
    p = make(cfg, mock).pool()
    states = {x["name"]: x["status"] for x in p["providers"]}
    assert states["lyra"] == "disabled" and states["groq"] == "up"
    assert p["queue"] == {"queued": 0, "running": 0}
    groq = next(x for x in p["providers"] if x["name"] == "groq")
    assert groq["requests_left_today"] == 200


# server -----------------------------------------------------------------------------------

async def _client(app, host="127.0.0.1:8420", **headers):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{host}",
                             headers=headers)


def test_guard_checks_host_origin_and_token(cfg, mock, caplog):
    app = build_app(make(cfg, mock), "tok", background=False)

    async def go():
        async with await _client(app) as c:
            assert (await c.get("/healthz")).status_code == 200
            assert (await c.post("/mcp", json={})).status_code == 401
            r = await c.post("/mcp", json={}, headers={"Authorization": "Bearer nope"})
            assert r.status_code == 401
            assert "refused POST /mcp" in caplog.text and "nope" not in caplog.text
        async with await _client(app, host="evil.example:8420") as c:
            assert (await c.get("/healthz")).status_code == 421
        async with await _client(app, Authorization="Bearer tok") as c:
            r = await c.post("/api/x", headers={"Origin": "http://evil.example"})
            assert r.status_code == 403

    run(go())


def test_mcp_round_trip(cfg, mock, work):
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    h = make(cfg, mock)
    app = build_app(h, "tok", background=False)

    async def go():
        async with app.router.lifespan_context(app):
            http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                      base_url="http://127.0.0.1:8420",
                                      headers={"Authorization": "Bearer tok"})
            async with (http,
                        streamable_http_client("http://127.0.0.1:8420/mcp",
                                               http_client=http) as streams,
                        ClientSession(streams[0], streams[1]) as s):
                    init = await s.initialize()
                    assert "digest" in init.instructions
                    names = {t.name for t in (await s.list_tools()).tools}
                    assert names == {"ask", "digest", "map", "submit", "status", "result",
                                     "cancel", "pool"}
                    r = await s.call_tool("ask", {"prompt": "hi"})
                    body = r.structured_content or json.loads(r.content[0].text)
                    assert not r.is_error and body["answer"] == "ok"
                    r = await s.call_tool("digest", {"paths": [str(work / "src" / "app.py")],
                                                     "question": "q"})
                    assert not r.is_error
                    r = await s.call_tool("digest", {"paths": ["relative.py"], "question": "q"})
                    assert r.is_error and "absolute" in r.content[0].text
                    r = await s.call_tool("pool", {})
                    assert "providers" in (r.structured_content or json.loads(r.content[0].text))

    run(go())
