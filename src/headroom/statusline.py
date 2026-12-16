"""Claude Code status line. Standard library only: it runs on every refresh, so it must start fast.

Reads Claude Code's status line JSON on stdin, passes its rate_limits to the local server (ground
truth for the window), and prints one line, e.g.
    Claude 62% (resets 3:40p) | Pool 5/7 up, 81% left | +$3.20 today
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
import urllib.request
from datetime import datetime
from pathlib import Path

TIMEOUT = 0.3


def _port() -> int:
    if env := os.environ.get("HEADROOM_HOME"):
        home = Path(env).expanduser()
    elif sys.platform == "win32" and os.environ.get("APPDATA"):
        home = Path(os.environ["APPDATA"]) / "Headroom"
    else:
        home = Path.home() / ".config" / "headroom"
    try:
        with (home / "headroom.toml").open("rb") as f:
            return int(tomllib.load(f).get("server", {}).get("port", 8420))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return 8420


def clock(ts: float) -> str:
    t = datetime.fromtimestamp(ts)
    return f"{t.hour % 12 or 12}:{t.minute:02d}{'a' if t.hour < 12 else 'p'}"


def fetch(data: dict, port: int, token: str | None) -> dict | None:
    url = f"http://127.0.0.1:{port}/api/statusline"
    headers = {"Content-Type": "application/json"}
    body = None
    if token and data.get("rate_limits"):
        headers["Authorization"] = f"Bearer {token}"
        body = json.dumps({"rate_limits": data["rate_limits"]}).encode()
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method="POST" if body else "GET")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def render(data: dict, s: dict | None) -> str:
    five = (data.get("rate_limits") or {}).get("five_hour") or {}
    pct, resets, approx = five.get("used_percentage"), five.get("resets_at"), ""
    if pct is None and s:
        pct, resets = s.get("window_pct"), s.get("resets_at")
        approx = "~" if s.get("window_source") == "estimate" else ""
    parts = []
    if pct is not None:
        parts.append(f"Claude {approx}{round(pct)}%" + (f" (resets {clock(resets)})"
                                                         if resets else ""))
    if s is None:
        parts.append("Headroom off")
        return " | ".join(parts)
    pool = f"Pool {s['up']}/{s['enabled']} up"
    if s.get("pool_left_pct") is not None:
        pool += f", {s['pool_left_pct']}% left"
    parts.append(pool)
    today = s.get("today_usd") or 0
    if today:
        parts.append(f"+${today:.2f} today")
    return " | ".join(parts)


def main() -> int:
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    print(render(data, fetch(data, _port(), os.environ.get("HEADROOM_TOKEN"))))
    return 0
