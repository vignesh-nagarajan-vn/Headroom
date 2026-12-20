"""The one process: MCP at /mcp, dashboard at /, JSON API under /api. Localhost only."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import logging
import sys
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from . import config
from .api import routes
from .tools import EXPECTED, Headroom

log = logging.getLogger("headroom.server")

ALLOWED_HOSTS = ("127.0.0.1", "localhost")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

INSTRUCTIONS = """Headroom is a pool of free models (free-tier APIs and a home GPU server) for
side work, so Claude's own usage goes further. Use it by default for mechanical work whose
result is easy to check: before you read a file over about 200 lines, a log or a diff to answer
a narrow question, call `digest` with its absolute path instead; for the same prompt over three
or more items, call `map`; for a first draft or summary, call `ask` or `submit`. Keep decisions,
design and edits yourself. Never paste file contents into a tool call. `map` and `submit` queue
jobs; poll `status`, then `result`. Call `pool` once per session to see what is available and
how much of the Claude window is used. Past 85% used, queue the remaining mechanical work."""

TaskClass = Literal["quick", "bulk", "long", "code"]
Privacy = Literal["open", "private"]


def expected_errors(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            result = fn(*args, **kwargs)
            return await result if asyncio.iscoroutine(result) else result
        except EXPECTED as e:
            raise McpToolError(str(e)) from e

    return wrapper


def build_mcp(h: Headroom) -> MCPServer:
    mcp = MCPServer("headroom", instructions=INSTRUCTIONS)

    @mcp.tool()
    @expected_errors
    async def ask(prompt: str, context: str = "", schema: dict[str, Any] | None = None,
                  task_class: TaskClass = "quick", privacy: Privacy = "open") -> dict:
        """Short synchronous answer from the free pool. `schema` (JSON Schema) returns
        validated JSON. privacy='private' keeps it on trusted providers only."""
        return await h.ask(prompt, context, schema, task_class, privacy)

    @mcp.tool()
    @expected_errors
    async def digest(paths: list[str], question: str, schema: dict[str, Any] | None = None,
                     privacy: Privacy = "open") -> dict:
        """Answer a narrow question about local files without reading them yourself.
        Headroom reads the files on this machine (absolute paths or globs, ** allowed),
        chunks big inputs and returns a short answer. Use for big files, logs and diffs."""
        return await h.digest(paths, question, schema, privacy)

    @mcp.tool()
    @expected_errors
    async def map(template: str, items: list[Any], schema: dict[str, Any] | None = None,
                  privacy: Privacy = "open") -> dict:
        """Run one prompt template containing {item} over many items. Returns a job id;
        `result` gives one entry per item, with an `error` field on failures."""
        return h.map(template, items, schema, "bulk", privacy)

    @mcp.tool()
    @expected_errors
    async def submit(task: str, inputs: str = "", paths: list[str] | None = None,
                     schema: dict[str, Any] | None = None, task_class: TaskClass = "long",
                     privacy: Privacy = "open") -> dict:
        """Queue a longer task and get a job id. `paths` (absolute, globs) are read locally
        like digest. Queued jobs wait for quota and keep running while you are paused."""
        return h.submit(task, inputs, paths, schema, task_class, privacy)

    @mcp.tool()
    @expected_errors
    async def status(job_id: str) -> dict:
        """State and progress of a job."""
        return h.status(job_id)

    @mcp.tool()
    @expected_errors
    async def result(job_id: str) -> dict:
        """Output of a finished job with provider, tokens, time and estimated savings."""
        return h.result(job_id)

    @mcp.tool()
    @expected_errors
    async def cancel(job_id: str) -> dict:
        """Cancel a queued or running job."""
        return h.cancel(job_id)

    @mcp.tool()
    @expected_errors
    async def pool() -> dict:
        """Each provider's state and quota left, the Claude window estimate, queue depth."""
        return h.pool()

    return mcp


def bearer(value: str | None) -> str | None:
    if not value or not value.lower().startswith("bearer "):
        return None
    return value[7:].strip() or None


class Guard:
    """Localhost guard: Host must be 127.0.0.1 or localhost (DNS rebinding), state-changing
    requests must not come from another origin, and /mcp plus state-changing /api calls need
    the bearer token."""

    def __init__(self, app, token: str, port: int):
        self.app = app
        self.token = token
        self.origins = {f"http://{h}:{port}" for h in ALLOWED_HOSTS}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        host = headers.get("host", "").rsplit(":", 1)[0]
        method, path = scope["method"], scope["path"]
        error = None
        if host not in ALLOWED_HOSTS:
            error = (421, "bad host")
        elif method not in SAFE_METHODS and (
                ("origin" in headers and headers["origin"] not in self.origins)
                or headers.get("sec-fetch-site") == "cross-site"):
            error = (403, "cross-origin request refused")
        elif path.startswith("/mcp") or (path.startswith("/api") and method not in SAFE_METHODS):
            given = bearer(headers.get("authorization")) or ""
            if not hmac.compare_digest(given.encode(), self.token.encode()):
                error = (401, "missing or invalid bearer token")
                log.warning("refused %s %s: missing or wrong HEADROOM_TOKEN. If this is Claude, "
                            "quit it fully and reopen it.", method, path)
        if error:
            resp = JSONResponse({"error": error[1]}, error[0],
                                headers={"WWW-Authenticate": "Bearer"} if error[0] == 401 else {})
            return await resp(scope, receive, send)
        return await self.app(scope, receive, send)


def build_app(h: Headroom, token: str, background: bool = True) -> Starlette:
    mcp = build_mcp(h)
    port = h.cfg.port
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{x}:{port}" for x in ALLOWED_HOSTS] + list(ALLOWED_HOSTS),
        allowed_origins=[f"http://{x}:{port}" for x in ALLOWED_HOSTS])
    mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", transport_security=security)

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        tasks: list[asyncio.Task] = []
        async with mcp.session_manager.run():
            if background:
                tasks.append(asyncio.create_task(h.jobs.run()))
                tasks.append(asyncio.create_task(housekeeping(h)))
                if h.usage:
                    tasks.append(asyncio.create_task(scan_usage(h)))
            try:
                yield
            finally:
                for t in [*tasks, *h.jobs.tasks.values()]:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await h.router.client.aclose()

    app = Starlette(routes=[Route("/healthz", healthz), *routes(h, token),
                            Mount("/", app=mcp_app)],
                    lifespan=lifespan)
    app.add_middleware(Guard, token=token, port=port)
    return app


async def scan_usage(h: Headroom) -> None:
    """Keep up with Claude Code's transcripts: once at start (may take a while), then often."""
    while True:
        try:
            await asyncio.to_thread(h.usage.scan)
        except Exception:
            log.exception("transcript scan failed")
        await asyncio.sleep(60)


async def housekeeping(h: Headroom) -> None:
    while True:
        try:
            await asyncio.to_thread(h.housekeeping)
        except Exception:
            log.exception("housekeeping failed")
        await asyncio.sleep(3600)


def build_headroom(cfg: config.Config) -> Headroom:
    from .providers import Client
    from .router import Router
    from .store import Store
    from .usage import Usage

    cfg.home.mkdir(parents=True, exist_ok=True)
    store = Store(cfg.home / "headroom.db")
    usage = Usage(cfg, store)
    return Headroom(cfg, store, Router(cfg, store, Client()), usage=usage)


def serve() -> int:
    from logging.handlers import RotatingFileHandler

    import uvicorn

    try:
        cfg = config.load()
    except config.ConfigError as e:
        print(f"config error: {e}")
        return 1
    # pythonw (autostart) has no console, so log to a file beside the config.
    handler = RotatingFileHandler(cfg.home / "headroom.log", maxBytes=1_000_000, backupCount=2,
                                  encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    token = config.token(cfg)
    if not token:
        print("no HEADROOM_TOKEN in secrets.env or the environment; run init")
        return 1
    app = build_app(build_headroom(cfg), token)
    log.info("serving on http://127.0.0.1:%d", cfg.port)
    if sys.stdout:
        print(f"Headroom on http://127.0.0.1:{cfg.port} (log: {cfg.home / 'headroom.log'})")
    uvicorn.run(app, host="127.0.0.1", port=cfg.port, log_config=None, log_level="warning")
    return 0
