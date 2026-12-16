import asyncio
import json
from datetime import UTC, datetime

import pytest

from headroom import cli, config
from headroom.providers import Client, parse_seconds


def test_example_config_parses(example_data):
    cfg = config.parse(example_data)
    assert set(cfg.classes) == set(config.TASK_CLASSES)
    assert cfg.providers["lyra"].enabled is False and cfg.providers["lyra"].private_ok
    assert not any(p.private_ok for n, p in cfg.providers.items() if n != "lyra")
    assert cfg.price("claude-opus-5-5-20261101").input == 4
    assert cfg.price("claude-opus-5").input == 5
    assert cfg.price("gpt-4") is None


def test_bad_target_and_unknown_class_rejected(example_data):
    example_data["classes"]["quick"].append("groq:no-such-model")
    with pytest.raises(config.ConfigError, match="no-such-model"):
        config.parse(example_data)
    example_data["classes"]["quick"].pop()
    example_data["classes"]["fast"] = []
    with pytest.raises(config.ConfigError, match="unknown task class"):
        config.parse(example_data)


def test_daily_reset_in_pacific_time():
    r = config.Reset.parse("00:00 America/Los_Angeles", "x")
    now = datetime(2026, 12, 16, 7, 30, tzinfo=UTC)  # 23:30 Pacific on the 15th
    assert r.last(now) == datetime(2026, 12, 15, 8, 0, tzinfo=UTC)
    assert r.next(now) == datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    with pytest.raises(config.ConfigError):
        config.Reset.parse("midnight", "x")


def test_secrets_file(tmp_path):
    p = tmp_path / "secrets.env"
    p.write_text("# comment\nA=1\nB = 'two'\nnot a line\n", encoding="utf-8")
    assert config.read_secrets(p) == {"A": "1", "B": "two"}


def test_parse_seconds():
    assert parse_seconds("12") == 12 and parse_seconds("2m30s") == 150
    assert parse_seconds("120ms") == 0.12 and parse_seconds(None) is None


def test_init_creates_config_and_token(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEADROOM_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "offer_statusline", lambda choice: False)
    assert cli.main(["init"]) == 0
    cfg = config.load()
    token = config.read_secrets(tmp_path / "home" / "secrets.env")["HEADROOM_TOKEN"]
    assert len(token) > 30 and token in capsys.readouterr().out
    assert cli.main(["init"]) == 0  # idempotent: the token is kept
    assert config.read_secrets(tmp_path / "home" / "secrets.env")["HEADROOM_TOKEN"] == token
    assert cfg.port == 8420


def test_statusline_offer_never_overwrites(tmp_path):
    s = tmp_path / "settings.json"
    s.write_text(json.dumps({"statusLine": {"type": "command", "command": "mine"}}))
    assert not cli.offer_statusline("yes", s)
    assert json.loads(s.read_text())["statusLine"]["command"] == "mine"

    s.write_text(json.dumps({"theme": "dark"}))
    assert cli.offer_statusline("yes", s)
    data = json.loads(s.read_text())
    assert data["theme"] == "dark" and "headroom statusline" in data["statusLine"]["command"]
    assert len(list(tmp_path.glob("settings.json.bak-*"))) == 1


def test_check_pings_enabled_providers(cfg, mock):
    cfg.providers["cerebras"].enabled = False
    cfg.secrets.pop("NVIDIA_API_KEY")
    mock.script["api.groq.com"] = [(429, "slow down", {})]
    client = Client(mock.transport)
    out = asyncio.run(cli.ping_all(cfg, client))
    rows = {r[0]: r for r in out}
    assert rows["cerebras"][3] == "disabled"
    assert rows["nvidia"][2] == "missing"
    assert rows["groq"][3].startswith("HTTP 429")
    assert rows["gemini"][3].startswith("ok")
    assert all(c["body"]["max_tokens"] == 1 for c in mock.calls)
    # every model of a provider with a key is pinged, not just the first
    assert {r[1] for r in out if r[0] == "gemini"} == set(cfg.providers["gemini"].models)
