import asyncio
import json
import re
import socket
import threading
import time
from pathlib import Path

import uvicorn

from headroom import statusline
from headroom.cli import task_xml
from headroom.providers import Client
from headroom.router import Router
from headroom.server import build_app, build_mcp
from headroom.store import Store
from headroom.tools import Headroom
from headroom.usage import Usage

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "plugin" / "skills" / "headroom-delegate" / "SKILL.md"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_statusline_with_server_up_and_down(cfg, mock, tmp_path, monkeypatch, capsys):
    port = free_port()
    cfg.port = port
    store = Store(tmp_path / "s.db")
    h = Headroom(cfg, store, Router(cfg, store, Client(mock.transport)),
                 usage=Usage(cfg, store, dirs=[]))
    server = uvicorn.Server(uvicorn.Config(build_app(h, "tok", background=False),
                                           host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    try:
        asyncio.run(h.ask("hi"))
        resets = time.time() + 3 * 3600
        stdin = {"model": {"id": "claude-opus-5-5"},
                 "rate_limits": {"five_hour": {"used_percentage": 62.4, "resets_at": resets}}}
        s = statusline.fetch(stdin, port, "tok")
        line = statusline.render(stdin, s)
        assert line.startswith(f"Claude 62% (resets {statusline.clock(resets)}) | Pool ")
        assert " up" in line
        # the rate limits reached the server: the window now uses them as ground truth
        assert h.usage.window()["source"] == "status line"
        # without a token it still reads, but records nothing
        assert statusline.fetch({}, port, None)["window_pct"] == 62.4
    finally:
        server.should_exit = True
        thread.join(5)

    assert statusline.fetch({}, port, "tok") is None
    assert statusline.render({}, None) == "Headroom off"
    stdin = {"rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": resets}}}
    assert statusline.render(stdin, None).endswith("| Headroom off")


def test_statusline_command_prints_one_line(monkeypatch, capsys):
    monkeypatch.setattr(statusline, "fetch", lambda d, p, t: {
        "window_pct": 41.6, "window_source": "estimate", "resets_at": None, "up": 5,
        "enabled": 7, "pool_left_pct": 81, "today_usd": 3.2})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("{}"))
    assert statusline.main() == 0
    assert capsys.readouterr().out == "Claude ~42% | Pool 5/7 up, 81% left | +$3.20 today\n"


def test_statusline_imports_stay_stdlib():
    src = (ROOT / "src" / "headroom" / "statusline.py").read_text(encoding="utf-8")
    imports = set(re.findall(r"^(?:from|import) ([\w.]+)", src, re.M))
    assert imports <= {"__future__", "json", "os", "sys", "tomllib", "urllib.request",
                       "datetime", "pathlib"}


def test_skill_names_only_real_tools(cfg, mock, tmp_path):
    store = Store(tmp_path / "k.db")
    mcp = build_mcp(Headroom(cfg, store, Router(cfg, store, Client(mock.transport))))
    tools = {t.name for t in asyncio.run(mcp.list_tools())}
    text = SKILL.read_text(encoding="utf-8")
    named = set(re.findall(r"`([a-z_]+)`", text))
    not_tools = {"schema", "error", "lyrac"}  # a parameter, a result field, Lyra's plugin
    assert named - not_tools <= tools, f"unknown tools in the skill: {named - not_tools - tools}"
    assert {"digest", "map", "submit", "ask", "pool", "result"} <= named
    front = text.split("---")[1]
    assert "name: headroom-delegate" in front and len(front) < 1024


def test_plugin_files_agree():
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    plugin = json.loads((ROOT / "plugin" / ".claude-plugin" / "plugin.json").read_text())
    mcp = json.loads((ROOT / "plugin" / ".mcp.json").read_text())["mcpServers"]["headroom"]
    assert market["plugins"][0]["name"] == plugin["name"] == "headroom"
    assert (ROOT / market["plugins"][0]["source"]).resolve() == (ROOT / "plugin").resolve()
    assert mcp["url"] == "http://127.0.0.1:8420/mcp"
    assert mcp["headers"]["Authorization"] == "Bearer ${HEADROOM_TOKEN}"


def test_autostart_task_runs_pythonw_without_limits():
    x = task_xml()
    assert "pythonw.exe</Command>" in x and "<Arguments>-m headroom serve</Arguments>" in x
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in x
    assert "<LogonTrigger>" in x and "<RunLevel>LeastPrivilege</RunLevel>" in x


def test_session_hook_is_valid_json_command():
    hooks = json.loads((ROOT / "plugin" / "hooks" / "hooks.json").read_text())["hooks"]
    cmd = hooks["SessionStart"][0]["hooks"][0]
    assert cmd["type"] == "command" and "digest" in cmd["command"]
