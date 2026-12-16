"""JSON API for the dashboard and the status line, plus the dashboard page itself."""

from __future__ import annotations

import asyncio
import html
import time
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import value
from .tools import Headroom

DASHBOARD = Path(__file__).with_name("dashboard.html")
FONTS = Path(__file__).with_name("fonts")  # Overpass, SIL Open Font License (fonts/OFL.txt)
LOG_LIMIT = 100
SLOW_TTL = 30.0  # seconds: month cost and window estimate are cached this long


class Slow:
    """The transcript-derived numbers take a few hundred ms; don't redo them every poll."""

    def __init__(self, h: Headroom):
        self.h = h
        self.at = 0.0
        self.data: dict = {}

    def get(self, force: bool = False) -> dict:
        if force or time.time() - self.at > SLOW_TTL:
            u = self.h.usage
            self.data = {"window": u.window() if u else None,
                         "month_cost": u.month_cost() if u else 0.0}
            self.at = time.time()
        return self.data


def routing(h: Headroom) -> dict:
    o = h.router.overrides()
    return {
        "classes": {c: {"order": h.router.targets(c), "overridden": c in o["classes"]}
                    for c in h.cfg.classes},
        "providers": {n: {"enabled": h.router.provider(n).enabled,
                          "private_ok": h.router.provider(n).private_ok,
                          "overridden": n in o["providers"]} for n in h.cfg.providers},
        "has_overrides": bool(o["providers"] or o["classes"]),
    }


def pool_left(pool: list[dict]) -> tuple[int, int, int | None]:
    """Providers up, providers enabled, and % of today's request quota left across them."""
    enabled = [p for p in pool if p["enabled"]]
    up = sum(p["status"] == "up" for p in enabled)
    limits = [p for p in enabled if p["requests_limit"]]
    pct = None
    if limits:
        pct = round(100 * sum(p["requests_left"] for p in limits)
                    / sum(p["requests_limit"] for p in limits))
    return up, len(enabled), pct


def statusline_summary(h: Headroom, slow: dict) -> dict:
    up, enabled, pct = pool_left(h.router.pool_state())
    w = slow.get("window") or {}
    today = value.headroom_value(h.cfg, h.store)["today"]["usd"]
    return {"window_pct": w.get("used_pct"), "window_source": w.get("source"),
            "resets_at": w.get("resets_at"), "up": up, "enabled": enabled,
            "pool_left_pct": pct, "today_usd": today}


def routes(h: Headroom, token: str) -> list[Route]:
    slow = Slow(h)

    async def dashboard(_: Request) -> HTMLResponse:
        page = DASHBOARD.read_text(encoding="utf-8")
        return HTMLResponse(page.replace("__TOKEN__", html.escape(token)),
                            headers={"Cache-Control": "no-store"})

    async def state(_: Request) -> JSONResponse:
        s = await asyncio.to_thread(slow.get)
        return JSONResponse({
            "now": time.time(),
            "window": s["window"],
            "value": value.summary(h.cfg, h.store, s["month_cost"]),
            "pool": h.router.pool_state(),
            "queue": h.jobs.counts(),
            "routing": routing(h),
        })

    async def log(_: Request) -> JSONResponse:
        rows = h.store.q("SELECT * FROM requests ORDER BY id DESC LIMIT ?", (LOG_LIMIT,))
        saved = value.request_savings(h.cfg, h.store, [r["id"] for r in rows])
        return JSONResponse([{
            "ts": r["ts"], "tool": r["tool"], "task_class": r["task_class"],
            "provider": r["provider"], "model": r["model"],
            "tokens": r["input_tokens"] + r["output_tokens"], "latency_ms": r["latency_ms"],
            "ok": r["status"] == 200, "error": (r["error"] or "")[:120] or None,
            "saved_usd": round(saved[r["id"]], 4) if r["id"] in saved else None,
        } for r in rows])

    async def set_routing(request: Request) -> JSONResponse:
        body = await request.json()
        o = h.router.overrides()
        if "provider" in body:
            name = body["provider"]
            if name not in h.cfg.providers:
                return JSONResponse({"error": f"unknown provider {name!r}"}, 400)
            entry = o["providers"].setdefault(name, {})
            for k in ("enabled", "private_ok"):
                if k in body:
                    entry[k] = bool(body[k])
        elif "class" in body:
            c, order = body["class"], body.get("order")
            base = h.cfg.classes.get(c)
            if base is None or not isinstance(order, list) or sorted(order) != sorted(base):
                return JSONResponse({"error": "order must be a reordering of the class"}, 400)
            o["classes"][c] = order
        else:
            return JSONResponse({"error": "give provider or class"}, 400)
        h.store.put("overrides", o)
        return JSONResponse(routing(h))

    async def reset_routing(_: Request) -> JSONResponse:
        h.store.delete("overrides")
        return JSONResponse(routing(h))

    async def limit_hit(_: Request) -> JSONResponse:
        if h.usage is None:
            return JSONResponse({"error": "usage tracking is off"}, 400)
        out = await asyncio.to_thread(h.usage.record_hit)
        slow.get(force=True)
        return JSONResponse(out)

    async def statusline(request: Request) -> JSONResponse:
        if request.method == "POST" and h.usage is not None:
            try:
                data = await request.json()
            except ValueError:
                data = {}
            if isinstance(data, dict) and data.get("rate_limits"):
                h.usage.record_statusline(data)
                slow.get(force=True)
        return JSONResponse(await asyncio.to_thread(statusline_summary, h, slow.get()))

    async def font(request: Request) -> Response:
        name = request.path_params["name"]
        path = FONTS / name
        if not name.endswith(".woff2") or path.parent != FONTS or not path.is_file():
            return Response(status_code=404)
        return Response(path.read_bytes(), media_type="font/woff2",
                        headers={"Cache-Control": "max-age=604800"})

    return [
        Route("/", dashboard),
        Route("/fonts/{name}", font),
        Route("/api/state", state),
        Route("/api/log", log),
        Route("/api/routing", set_routing, methods=["POST"]),
        Route("/api/routing/reset", reset_routing, methods=["POST"]),
        Route("/api/limit-hit", limit_hit, methods=["POST"]),
        Route("/api/statusline", statusline, methods=["GET", "POST"]),
    ]
