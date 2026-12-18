"""Command line: python -m headroom <command>."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config
from .providers import Client, ProviderError

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "headroom.example.toml"
TASK_NAME = "Headroom"

SECRETS_TEMPLATE = """# Headroom secrets. Never commit this file. One KEY=value per line.
HEADROOM_TOKEN={token}
# GEMINI_API_KEY=
# GROQ_API_KEY=
# OPENROUTER_API_KEY=
# NVIDIA_API_KEY=
# LYRA_API_KEY=
"""


def cmd_init(args: argparse.Namespace) -> int:
    root = config.home()
    root.mkdir(parents=True, exist_ok=True)
    cfg_path = root / "headroom.toml"
    if cfg_path.exists():
        print(f"config exists, left as is: {cfg_path}")
    else:
        shutil.copyfile(EXAMPLE, cfg_path)
        print(f"wrote {cfg_path}")

    sec_path = root / "secrets.env"
    existing = config.read_secrets(sec_path)
    token = existing.get("HEADROOM_TOKEN")
    if token:
        print(f"secrets exist, left as is: {sec_path}")
    else:
        token = secrets.token_urlsafe(32)
        if sec_path.exists():
            with sec_path.open("a", encoding="utf-8") as f:
                f.write(f"\nHEADROOM_TOKEN={token}\n")
        else:
            sec_path.write_text(SECRETS_TEMPLATE.format(token=token), encoding="utf-8")
        print(f"wrote {sec_path} with a new token")

    print("\nSet the token for Claude Code, then quit Claude fully and reopen it (desktop app: quit"
          " from the tray; terminal: open a new window). A new session alone won't see it:")
    if sys.platform == "win32":
        print(f"  setx HEADROOM_TOKEN {token}")
    else:
        print(f"  export HEADROOM_TOKEN={token}   # add to your shell profile")

    offer_statusline(args.statusline)
    print(f"\nNext: add API keys to {sec_path}, then run check.")
    return 0


def statusline_command() -> str:
    return f'"{Path(sys.executable).as_posix()}" -m headroom statusline'


def offer_statusline(choice: str | None, settings: Path | None = None) -> bool:
    """Add Headroom's status line to ~/.claude/settings.json, only if none is set."""
    settings = settings or Path.home() / ".claude" / "settings.json"
    data = {}
    if settings.exists():
        try:
            data = json.loads(settings.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError:
            print(f"\n{settings} is not valid JSON; status line not added.")
            return False
    if "statusLine" in data:
        print("\nClaude Code already has a status line; left as is. To use Headroom's, set:")
        line = {"type": "command", "command": statusline_command()}
        print(f'  "statusLine": {json.dumps(line)}')
        return False
    if choice is None:
        if not sys.stdin.isatty():
            choice = "no"
        else:
            reply = input("\nAdd Headroom's status line to Claude Code? [y/N] ").strip().lower()
            choice = "yes" if reply in ("y", "yes") else "no"
    if choice != "yes":
        return False
    if settings.exists():
        backup = settings.with_name(f"settings.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copyfile(settings, backup)
        print(f"backed up {settings} to {backup.name}")
    data["statusLine"] = {"type": "command", "command": statusline_command(),
                          "refreshInterval": 30}
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"added the status line to {settings}")
    return True


async def ping_all(cfg: config.Config, client: Client) -> list[tuple[str, str, str, str]]:
    """One row per model of each enabled provider with a key, so a retired model shows up."""
    async def one(p: config.Provider, model: str) -> tuple[str, str, str, str]:
        key = p.key(cfg.secrets)
        try:
            r = await client.chat(p, key, model, [{"role": "user", "content": "Say OK"}],
                                  max_tokens=1)
            return p.name, model, "set" if key else "-", f"ok ({r.latency_ms} ms)"
        except ProviderError as e:
            if e.empty:  # answered, but a reasoning model used the 1-token budget thinking
                return p.name, model, "set" if key else "-", "ok (reasoning model)"
            return p.name, model, "set" if key else "-", str(e).split(": ", 1)[-1][:70]

    rows: list = []
    for p in cfg.providers.values():
        first = next(iter(p.models))
        if not p.enabled:
            rows.append((p.name, first, "-", "disabled"))
        elif p.key_env and not p.key(cfg.secrets):
            rows.append((p.name, first, "missing", f"set {p.key_env} in secrets.env"))
        else:
            rows.extend(one(p, m) for m in p.models)
    done = iter(await asyncio.gather(*(r for r in rows if not isinstance(r, tuple))))
    return [r if isinstance(r, tuple) else next(done) for r in rows]


def cmd_check(args: argparse.Namespace) -> int:
    try:
        cfg = config.load()
    except config.ConfigError as e:
        print(f"config error: {e}")
        return 1
    print(f"config ok: {cfg.home / 'headroom.toml'}")
    if not config.token(cfg):
        print("warning: no HEADROOM_TOKEN; run init")

    async def run() -> list[tuple[str, str, str, str]]:
        client = Client()
        try:
            return await ping_all(cfg, client)
        finally:
            await client.aclose()

    rows = [("provider", "model", "key", "result"), *asyncio.run(run())]
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())
    return 0


TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Headroom: local pool of free compute for Claude Code</Description>
  </RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{user}</UserId>
    <LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>{command}</Command>
    <Arguments>-m headroom serve</Arguments><WorkingDirectory>{cwd}</WorkingDirectory></Exec>
  </Actions>
</Task>
"""


def task_xml() -> str:
    """Logon task for this user only (no admin needed), no time limit, runs on battery."""
    from xml.sax.saxutils import escape

    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return TASK_XML.format(user=escape(user), command=escape(str(pythonw)),
                           cwd=escape(str(REPO)))


def cmd_autostart(args: argparse.Namespace) -> int:
    if sys.platform != "win32":
        print("autostart uses Windows Task Scheduler. Elsewhere, run "
              "`uv run python -m headroom serve` from a systemd user unit or launchd agent.")
        return 1
    if args.state == "off":
        r = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
                           capture_output=True, text=True)
        print(r.stdout.strip() or r.stderr.strip())
        return r.returncode
    xml = config.home() / "autostart.xml"
    xml.parent.mkdir(parents=True, exist_ok=True)
    xml.write_text(task_xml(), encoding="utf-16")
    r = subprocess.run(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml), "/F"],
                       capture_output=True, text=True)
    xml.unlink(missing_ok=True)
    print(r.stdout.strip() or r.stderr.strip())
    if r.returncode == 0:
        print(f"Headroom starts at logon without a console. Start it now: "
              f"schtasks /Run /TN {TASK_NAME}")
    return r.returncode


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import serve

    return serve()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m headroom")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="create config, secrets and token")
    p.add_argument("--statusline", choices=["yes", "no"], default=None,
                   help="add the Claude Code status line without asking")
    p.set_defaults(fn=cmd_init)
    sub.add_parser("serve", help="run the server").set_defaults(fn=cmd_serve)
    sub.add_parser("check", help="validate config and ping providers").set_defaults(fn=cmd_check)
    p = sub.add_parser("autostart", help="start the server at logon (Windows)")
    p.add_argument("state", choices=["on", "off"])
    p.set_defaults(fn=cmd_autostart)
    sub.add_parser("statusline", help="print the Claude Code status line (reads stdin)")
    args = ap.parse_args(argv)
    return args.fn(args)
