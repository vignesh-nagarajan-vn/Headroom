"""Command line: python -m headroom <command>."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import shutil
import sys
import time
from pathlib import Path

from . import config
from .providers import Client, ProviderError

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "headroom.example.toml"

SECRETS_TEMPLATE = """# Headroom secrets. Never commit this file. One KEY=value per line.
HEADROOM_TOKEN={token}
# GEMINI_API_KEY=
# GROQ_API_KEY=
# OPENROUTER_API_KEY=
# NVIDIA_API_KEY=
# CEREBRAS_API_KEY=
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

    print("\nSet the token for Claude Code (then restart it):")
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
    async def one(p: config.Provider) -> tuple[str, str, str, str]:
        model = next(iter(p.models))
        if not p.enabled:
            return p.name, model, "-", "disabled"
        key = p.key(cfg.secrets)
        if p.key_env and not key:
            return p.name, model, "missing", f"set {p.key_env} in secrets.env"
        try:
            r = await client.chat(p, key, model, [{"role": "user", "content": "Say OK"}],
                                  max_tokens=1)
            return p.name, model, "set" if key else "-", f"ok ({r.latency_ms} ms)"
        except ProviderError as e:
            return p.name, model, "set" if key else "-", str(e).split(": ", 1)[-1][:70]

    return list(await asyncio.gather(*(one(p) for p in cfg.providers.values())))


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
    args = ap.parse_args(argv)
    return args.fn(args)
