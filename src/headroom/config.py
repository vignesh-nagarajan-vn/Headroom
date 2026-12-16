"""Config: headroom.toml plus secrets.env, both in the Headroom home directory."""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TASK_CLASSES = ("quick", "bulk", "long", "code")


class ConfigError(ValueError):
    pass


def home() -> Path:
    """%APPDATA%\\Headroom on Windows, ~/.config/headroom elsewhere. HEADROOM_HOME wins."""
    if env := os.environ.get("HEADROOM_HOME"):
        return Path(env).expanduser()
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "Headroom"
    return Path.home() / ".config" / "headroom"


@dataclass
class Limits:
    rpm: int | None = None
    rpd: int | None = None
    tpm: int | None = None
    tpd: int | None = None

    @classmethod
    def parse(cls, d: dict, where: str) -> Limits:
        unknown = set(d) - {"rpm", "rpd", "tpm", "tpd"}
        if unknown:
            raise ConfigError(f"{where}: unknown limit keys {sorted(unknown)}")
        return cls(**{k: int(v) for k, v in d.items()})


@dataclass
class Reset:
    """Daily reset point, e.g. "00:00 UTC" or "00:00 America/Los_Angeles"."""

    at: time
    tz: ZoneInfo

    @classmethod
    def parse(cls, s: str, where: str) -> Reset:
        try:
            hhmm, tzname = s.split()
            h, m = hhmm.split(":")
            return cls(time(int(h), int(m)), ZoneInfo(tzname))
        except (ValueError, ZoneInfoNotFoundError) as e:
            raise ConfigError(f"{where}: bad daily_reset {s!r} (want 'HH:MM Zone')") from e

    def last(self, now: datetime) -> datetime:
        """Most recent reset at or before `now` (aware)."""
        local = now.astimezone(self.tz)
        point = datetime.combine(local.date(), self.at, self.tz)
        if point > local:
            point = datetime.combine(local.date() - timedelta(days=1), self.at, self.tz)
        return point

    def next(self, now: datetime) -> datetime:
        last = self.last(now)
        return datetime.combine(last.date() + timedelta(days=1), self.at, self.tz)


@dataclass
class Model:
    context: int
    limits: Limits = field(default_factory=Limits)


@dataclass
class Provider:
    name: str
    base_url: str
    key_env: str
    models: dict[str, Model]
    enabled: bool = True
    private_ok: bool = False
    concurrency: int = 2
    timeout: float = 120.0
    limits: Limits = field(default_factory=Limits)
    daily_reset: Reset | None = None

    def key(self, secrets: dict[str, str]) -> str | None:
        return os.environ.get(self.key_env) or secrets.get(self.key_env) or None


@dataclass
class Price:
    input: float
    output: float
    cache_write: float
    cache_read: float
    cache_write_1h: float | None = None


@dataclass
class Config:
    port: int
    retention_days: int
    daily_reset: Reset
    allowed_roots: list[Path]
    private_paths: list[Path]
    digest_max_bytes: int
    providers: dict[str, Provider]
    classes: dict[str, list[str]]
    prices: dict[str, Price]
    plan_usd: float
    baseline_model: str
    overhead_tokens: int
    secrets: dict[str, str] = field(default_factory=dict)
    home: Path = field(default_factory=home)

    def reset_for(self, provider: Provider) -> Reset:
        return provider.daily_reset or self.daily_reset

    def price(self, model: str) -> Price | None:
        """Longest configured prefix of the model id, so claude-opus-5-5 beats claude-opus-5."""
        best = max((k for k in self.prices if model.startswith(k)), key=len, default=None)
        return self.prices.get(best) if best else None

    def target(self, spec: str) -> tuple[Provider, str, Model]:
        name, _, model = spec.partition(":")
        p = self.providers.get(name)
        if p is None or model not in p.models:
            raise ConfigError(f"unknown target {spec!r}")
        return p, model, p.models[model]


def read_secrets(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _paths(items: list[str]) -> list[Path]:
    return [Path(os.path.expandvars(p)).expanduser().resolve() for p in items]


def parse(data: dict, secrets: dict[str, str] | None = None, root: Path | None = None) -> Config:
    server = data.get("server", {})
    digest = data.get("digest", {})
    privacy = data.get("privacy", {})
    value = data.get("value", {})

    providers: dict[str, Provider] = {}
    for name, p in data.get("providers", {}).items():
        where = f"providers.{name}"
        if ":" in name:
            raise ConfigError(f"{where}: provider names cannot contain ':'")
        try:
            models = {
                m: Model(int(md["context"]), Limits.parse(md.get("limits", {}), f"{where}.{m}"))
                for m, md in p["models"].items()
            }
            providers[name] = Provider(
                name=name,
                base_url=p["base_url"].rstrip("/"),
                key_env=p.get("key_env", ""),
                models=models,
                enabled=bool(p.get("enabled", True)),
                private_ok=bool(p.get("private_ok", False)),
                concurrency=max(1, int(p.get("concurrency", 2))),
                timeout=float(p.get("timeout", 120)),
                limits=Limits.parse(p.get("limits", {}), where),
                daily_reset=Reset.parse(p["daily_reset"], where) if "daily_reset" in p else None,
            )
        except KeyError as e:
            raise ConfigError(f"{where}: missing {e.args[0]!r}") from e

    classes = {c: list(t) for c, t in data.get("classes", {}).items()}
    for c in TASK_CLASSES:
        classes.setdefault(c, [])
    for c, targets in classes.items():
        if c not in TASK_CLASSES:
            raise ConfigError(f"classes.{c}: unknown task class (use {', '.join(TASK_CLASSES)})")
        for t in targets:
            name, _, model = t.partition(":")
            if name not in providers or model not in providers[name].models:
                raise ConfigError(f"classes.{c}: {t!r} is not a configured provider:model")

    prices = {}
    for model, pr in data.get("prices", {}).items():
        try:
            prices[model] = Price(
                input=float(pr["input"]), output=float(pr["output"]),
                cache_write=float(pr["cache_write"]), cache_read=float(pr["cache_read"]),
                cache_write_1h=float(pr["cache_write_1h"]) if "cache_write_1h" in pr else None)
        except KeyError as e:
            raise ConfigError(f"prices.{model}: missing {e.args[0]!r}") from e

    cfg = Config(
        port=int(server.get("port", 8420)),
        retention_days=int(server.get("retention_days", 14)),
        daily_reset=Reset.parse(server.get("daily_reset", "00:00 UTC"), "server"),
        allowed_roots=_paths(digest.get("allowed_roots", [])),
        private_paths=_paths(privacy.get("private_paths", [])),
        digest_max_bytes=int(digest.get("max_bytes", 2_000_000)),
        providers=providers,
        classes=classes,
        prices=prices,
        plan_usd=float(value.get("plan_usd", 20)),
        baseline_model=value.get("baseline_model", "claude-sonnet-5-5"),
        overhead_tokens=int(value.get("overhead_tokens", 400)),
        secrets=secrets or {},
        home=root or home(),
    )
    if cfg.price(cfg.baseline_model) is None:
        raise ConfigError(f"value.baseline_model {cfg.baseline_model!r} has no entry in [prices]")
    return cfg


def load(root: Path | None = None) -> Config:
    root = root or home()
    path = root / "headroom.toml"
    if not path.exists():
        raise ConfigError(f"{path} not found; run `uv run python -m headroom init` first")
    with path.open("rb") as f:
        try:
            data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path}: {e}") from e
    return parse(data, read_secrets(root / "secrets.env"), root)


def token(cfg: Config) -> str | None:
    return os.environ.get("HEADROOM_TOKEN") or cfg.secrets.get("HEADROOM_TOKEN") or None
