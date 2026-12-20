"""Claude Code usage from its local transcripts, the 5-hour window, and its calibration.

Anthropic doesn't publish Pro's 5-hour limit as a number, so the window's "% used" is an
estimate: usage is priced at API rates (Opus spends the limit faster than Haiku, cache reads
barely at all), and the limit is the median block cost at recent limit hits. When Claude Code's
status line reports rate_limits, that is ground truth and wins.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import Config
from .store import Store
from .value import cost_usd

WINDOW = 5 * 3600
SCAN_DAYS = 40  # older transcripts can't touch this month or the current window
SAMPLES = 5  # recent limit samples the estimate uses
STATUSLINE_FRESH = 15 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS claude_usage (
    key TEXT PRIMARY KEY, ts REAL NOT NULL, model TEXT NOT NULL, input INTEGER NOT NULL,
    output INTEGER NOT NULL, cache_write_5m INTEGER NOT NULL, cache_write_1h INTEGER NOT NULL,
    cache_read INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS claude_usage_ts ON claude_usage (ts);
CREATE TABLE IF NOT EXISTS claude_files (path TEXT PRIMARY KEY, offset INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS limit_samples (
    key TEXT PRIMARY KEY, ts REAL NOT NULL, resets_at REAL, limit_usd REAL, source TEXT NOT NULL);
"""


@dataclass
class Entry:
    ts: float
    model: str
    input: int = 0
    output: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cache_read: int = 0


@dataclass
class Block:
    start: float
    end: float
    cost: float = 0.0
    last: float = 0.0
    known: bool = False  # boundaries from a limit message, not guessed


def projects_dirs() -> list[Path]:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    bases = [Path(p).expanduser() for p in env.split(",")] if env else [Path.home() / ".claude"]
    return [b / "projects" for b in bases if (b / "projects").is_dir()]


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def parse_line(line: str) -> tuple[str, str, object] | None:
    """('usage', key, Entry) for a billed assistant message, ('hit', key, (ts, resets_at))
    for a 5-hour limit message, else None. Keys dedupe Claude Code's one-line-per-block
    writes: message id plus request id."""
    if '"usage"' not in line:
        return None
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        return None
    if d.get("type") != "assistant" or "timestamp" not in d:
        return None
    if d.get("apiError") == "usage_limit_reached":
        info = (d.get("apiErrorParams") or {}).get("rate_limit_info") or {}
        if info.get("rateLimitType", "five_hour") != "five_hour":
            return None
        resets = info.get("resetsAt")
        return "hit", f"hit:{resets or d['timestamp']}", (_ts(d["timestamp"]), resets)
    m = d.get("message") or {}
    u = m.get("usage")
    if not u or d.get("isApiErrorMessage") or m.get("model") in (None, "<synthetic>"):
        return None
    split = u.get("cache_creation") or {}
    write = int(u.get("cache_creation_input_tokens") or 0)
    w1h = int(split.get("ephemeral_1h_input_tokens") or 0)
    return "usage", f"{m.get('id')}:{d.get('requestId')}", Entry(
        ts=_ts(d["timestamp"]), model=m["model"], input=int(u.get("input_tokens") or 0),
        output=int(u.get("output_tokens") or 0), cache_write_5m=max(0, write - w1h),
        cache_write_1h=w1h, cache_read=int(u.get("cache_read_input_tokens") or 0))


class Usage:
    def __init__(self, cfg: Config, store: Store, dirs: list[Path] | None = None):
        self.cfg = cfg
        self.store = store
        self.dirs = dirs
        self.scanning = False
        with store._lock:
            store._db.executescript(SCHEMA)

    # scanning -----------------------------------------------------------------------------
    def scan(self, now: float | None = None) -> int:
        """Read what's new in every recent transcript. Returns new usage entries."""
        now = now or time.time()
        first = not self.store.get("scanned")
        self.scanning = first
        try:
            added = self._scan_dirs(now)
        finally:
            self.scanning = False
        if first:
            self.store.put("scanned", now)
        return added

    def _scan_dirs(self, now: float) -> int:
        offsets = {r["path"]: r["offset"] for r in self.store.q("SELECT * FROM claude_files")}
        added = 0
        for d in (self.dirs if self.dirs is not None else projects_dirs()):
            for path in d.rglob("*.jsonl"):
                try:
                    st = path.stat()
                except OSError:
                    continue
                key = str(path)
                start = offsets.get(key, 0)
                if st.st_size == start or (key not in offsets
                                           and st.st_mtime < now - SCAN_DAYS * 86400):
                    continue
                if st.st_size < start:
                    start = 0  # rewritten
                added += self._read(path, start)
        return added

    def _read(self, path: Path, start: int) -> int:
        with path.open("rb") as f:
            f.seek(start)
            data = f.read()
        end = data.rfind(b"\n") + 1  # only complete lines; the rest waits for next scan
        added = 0
        for raw in data[:end].splitlines():
            parsed = parse_line(raw.decode("utf-8", errors="replace"))
            if parsed is None:
                continue
            kind, key, val = parsed
            if kind == "usage":
                e: Entry = val  # type: ignore[assignment]
                added += self.store.n(
                    "INSERT OR IGNORE INTO claude_usage VALUES (?,?,?,?,?,?,?,?)",
                    (key, e.ts, e.model, e.input, e.output, e.cache_write_5m,
                     e.cache_write_1h, e.cache_read))
            else:
                ts, resets = val  # type: ignore[misc]
                self.store.x("INSERT OR IGNORE INTO limit_samples (key, ts, resets_at, source)"
                             " VALUES (?,?,?,?)", (key, ts, resets, "transcript"))
        self.store.x("INSERT INTO claude_files VALUES (?, ?) ON CONFLICT(path) DO UPDATE"
                     " SET offset = excluded.offset", (str(path), start + end))
        return added

    def entries(self, since: float) -> list[Entry]:
        rows = self.store.q("SELECT * FROM claude_usage WHERE ts >= ? ORDER BY ts", (since,))
        return [Entry(r["ts"], r["model"], r["input"], r["output"], r["cache_write_5m"],
                      r["cache_write_1h"], r["cache_read"]) for r in rows]

    def cost(self, e: Entry) -> float:
        return cost_usd(self.cfg, e.model, e.input, e.output, e.cache_write_5m,
                        e.cache_write_1h, e.cache_read)

    # windows ------------------------------------------------------------------------------
    def known_windows(self) -> list[tuple[float, float]]:
        rows = self.store.q("SELECT DISTINCT resets_at FROM limit_samples"
                            " WHERE resets_at IS NOT NULL ORDER BY resets_at")
        return [(r["resets_at"] - WINDOW, r["resets_at"]) for r in rows]

    def blocks(self, since: float) -> list[Block]:
        """5-hour blocks: each starts at the first message after the previous one ends.
        A limit message's reset time pins its block's real boundaries."""
        known = self.known_windows()
        out: list[Block] = []
        for e in self.entries(since - WINDOW):
            kw = next(((s, t) for s, t in known if s <= e.ts < t), None)
            cur = out[-1] if out else None
            if kw and not (cur and cur.known and cur.start == kw[0]):
                cur = Block(kw[0], kw[1], known=True)
                out.append(cur)
            elif cur is None or e.ts >= cur.end:
                cur = Block(e.ts, e.ts + WINDOW)
                out.append(cur)
            cur.cost += self.cost(e)
            cur.last = e.ts
        return [b for b in out if b.end > since]

    def hit_cost(self, ts: float, resets_at: float | None) -> float:
        """Cost of the block a limit message ended, up to the message. Computed from the data
        each time, never stored, so a scan that is still catching up can't skew it."""
        start = (resets_at or ts) - WINDOW
        return sum(self.cost(e) for e in self.entries(start) if e.ts <= ts)

    def record_hit(self, now: float | None = None) -> dict:
        """The dashboard's "I just hit my limit" button."""
        now = now or time.time()
        b = self.current_block(now)
        cost = b.cost if b else 0.0
        self.store.x("INSERT OR REPLACE INTO limit_samples VALUES (?,?,?,?,?)",
                     (f"button:{int(now)}", now, b.end if b else None, cost or None, "button"))
        return {"limit_usd": cost}

    def record_statusline(self, data: dict, now: float | None = None) -> None:
        """rate_limits from the status line JSON: ground truth, and a calibration sample."""
        now = now or time.time()
        five = (data.get("rate_limits") or {}).get("five_hour") or {}
        pct, resets = five.get("used_percentage"), five.get("resets_at")
        if pct is None or resets is None:
            return
        self.store.put("statusline", {"used_percentage": float(pct), "resets_at": float(resets),
                                      "seen": now})
        if float(pct) >= 25:
            b = self.current_block(now)
            if b and b.cost > 0:
                self.store.x("INSERT OR REPLACE INTO limit_samples VALUES (?,?,?,?,?)",
                             (f"statusline:{int(resets)}", now, float(resets),
                              b.cost / (float(pct) / 100), "statusline"))

    def current_block(self, now: float) -> Block | None:
        bs = self.blocks(now - WINDOW)
        return bs[-1] if bs and bs[-1].start <= now < bs[-1].end else None

    def limit_estimate(self) -> tuple[float | None, int]:
        """Median limit over the most recent samples: limit messages in the transcripts,
        the dashboard button, and status line readings."""
        # One sample per block, the newest: repeated button presses or status line readings in
        # one block must not outvote real limit hits.
        seen: set = set()
        rows = []
        for r in self.store.q("SELECT * FROM limit_samples ORDER BY ts DESC"):
            k = r["resets_at"] if r["resets_at"] is not None else r["key"]
            if k not in seen:
                seen.add(k)
                rows.append(r)
            if len(rows) == SAMPLES:
                break
        vals = [r["limit_usd"] if r["source"] != "transcript"
                else self.hit_cost(r["ts"], r["resets_at"]) for r in rows]
        vals = [v for v in vals if v and v > 0]
        return (statistics.median(vals) if vals else None), len(vals)

    def window(self, now: float | None = None) -> dict:
        now = now or time.time()
        b = self.current_block(now)
        limit, n = self.limit_estimate()
        out = {"used_pct": None, "source": "uncalibrated", "resets_at": b.end if b else None,
               "scanning": self.scanning,
               "block_cost_usd": round(b.cost, 2) if b else 0.0,
               "limit_usd_est": round(limit, 2) if limit else None, "samples": n,
               "active": b is not None}
        sl = self.store.get("statusline")
        if sl and sl["resets_at"] > now and now - sl["seen"] < STATUSLINE_FRESH:
            out.update(used_pct=round(sl["used_percentage"], 1), source="status line",
                       resets_at=sl["resets_at"], active=True)
        elif limit:
            out.update(used_pct=round(100 * (b.cost if b else 0) / limit, 1), source="estimate")
        return out

    def month_cost(self, now: float | None = None) -> float:
        now = now or time.time()
        local = datetime.fromtimestamp(now).astimezone()
        start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        return sum(self.cost(e) for e in self.entries(start))

