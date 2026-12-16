import asyncio

import httpx

from headroom.providers import Client
from headroom.router import Router
from headroom.server import build_app
from headroom.store import Store
from headroom.tools import Headroom
from headroom.usage import Usage


def make_app(cfg, mock, tmp_path):
    store = Store(tmp_path / "api.db")
    usage = Usage(cfg, store, dirs=[])
    h = Headroom(cfg, store, Router(cfg, store, Client(mock.transport)), usage=usage)
    return h, build_app(h, "tok", background=False)


def client(app, **headers):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://127.0.0.1:8420", headers=headers)


def test_dashboard_state_log_and_routing(cfg, mock, tmp_path):
    h, app = make_app(cfg, mock, tmp_path)

    async def go():
        await h.ask("hi")
        async with client(app) as c:
            page = (await c.get("/")).text
            assert 'content="tok"' in page and "fetch(" in page and "cdn" not in page.lower()
            assert "googleapis" not in page  # fonts are bundled, the page works offline
            font = await c.get("/fonts/overpass.woff2")
            assert font.status_code == 200 and font.content[:4] == b"wOF2"
            assert (await c.get("/fonts/OFL.txt")).status_code == 404
            assert (await c.get("/fonts/..%2Fapi.py")).status_code == 404
            s = (await c.get("/api/state")).json()
            assert {p["name"] for p in s["pool"]} == set(cfg.providers)
            assert s["value"]["headroom"]["today"]["calls"] == 1
            log = (await c.get("/api/log")).json()
            assert log[0]["provider"] == "groq" and log[0]["ok"] and "prompt" not in log[0]
            assert (await c.post("/api/routing", json={"provider": "groq",
                                                       "enabled": False})).status_code == 401
        async with client(app, Authorization="Bearer tok") as c:
            r = await c.post("/api/routing", json={"provider": "groq", "enabled": False})
            assert r.json()["providers"]["groq"] == {"enabled": False, "private_ok": False,
                                                     "overridden": True}
            order = list(reversed(cfg.classes["code"]))
            r = await c.post("/api/routing", json={"class": "code", "order": order})
            assert r.json()["classes"]["code"]["order"] == order
            bad = await c.post("/api/routing", json={"class": "code", "order": order[:2]})
            assert bad.status_code == 400
            assert (await h.ask("hi"))["provider"] == "gemini"  # groq is now off
            r = await c.post("/api/routing/reset")
            assert r.json()["has_overrides"] is False
            assert cfg.classes["code"] != order  # the config itself was never touched

    asyncio.run(go())


def test_statusline_endpoint_records_rate_limits(cfg, mock, tmp_path):
    h, app = make_app(cfg, mock, tmp_path)
    import time

    resets = time.time() + 3600
    body = {"rate_limits": {"five_hour": {"used_percentage": 62, "resets_at": resets}}}

    async def go():
        async with client(app) as c:
            r = (await c.get("/api/statusline")).json()
            assert r["window_pct"] is None and r["enabled"] == 4  # lyra off
        async with client(app, Authorization="Bearer tok") as c:
            r = (await c.post("/api/statusline", json=body)).json()
            assert r["window_pct"] == 62 and r["window_source"] == "status line"
            assert r["up"] == 4 and r["pool_left_pct"] == 100

    cfg.providers["lyra"].enabled = False
    asyncio.run(go())
