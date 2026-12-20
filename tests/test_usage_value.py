import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from headroom import value
from headroom.store import Store
from headroom.usage import WINDOW, Usage, parse_line

FIXTURE = Path(__file__).parent / "fixtures" / "transcript.jsonl"
RESETS = 1797306000  # from the fixture's limit message: 2026-12-15 03:40 UTC
HIT_TS = datetime(2026, 12, 15, 2, 26, 16, 326000, tzinfo=UTC).timestamp()


def expected_cost() -> float:
    """Independent of the parser: Opus 5.5 prices over the fixture's unique messages."""
    seen, total = set(), 0.0
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        d = json.loads(line)
        m = d["message"]
        u = m.get("usage")
        if d["type"] != "assistant" or not u or m["model"] == "<synthetic>":
            continue
        if (m["id"], d["requestId"]) in seen:
            continue
        seen.add((m["id"], d["requestId"]))
        w1h = u["cache_creation"]["ephemeral_1h_input_tokens"]
        w5m = u["cache_creation_input_tokens"] - w1h
        total += (u["input_tokens"] * 4 + u["output_tokens"] * 20 + w5m * 5 + w1h * 8
                  + u["cache_read_input_tokens"] * 0.2) / 1e6
    return total


@pytest.fixture
def usage(cfg, tmp_path):
    proj = tmp_path / "claude" / "projects" / "demo"
    proj.mkdir(parents=True)
    shutil.copy(FIXTURE, proj / "session.jsonl")
    u = Usage(cfg, Store(tmp_path / "u.db"), dirs=[tmp_path / "claude" / "projects"])
    u.scan(now=HIT_TS)
    return u


def test_parser_reads_real_format():
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    parsed = [p for p in map(parse_line, lines) if p]
    usage = [p for p in parsed if p[0] == "usage"]
    hits = [p for p in parsed if p[0] == "hit"]
    assert len(usage) == 13 and len({p[1] for p in usage}) == 12  # one duplicate line
    assert hits == [("hit", f"hit:{RESETS}", (HIT_TS, RESETS))]
    first = usage[0][2]
    assert first.model == "claude-opus-5-5" and first.cache_write_1h == 36688
    assert first.cache_write_5m == 0 and first.cache_read == 40993


def test_scan_dedupes_and_is_incremental(usage, tmp_path):
    rows = usage.store.q("SELECT COUNT(*) n FROM claude_usage")
    assert rows[0]["n"] == 12
    f = tmp_path / "claude" / "projects" / "demo" / "session.jsonl"
    line = f.read_text(encoding="utf-8").splitlines()[2]
    d = json.loads(line)
    d["message"]["id"], d["timestamp"] = "msg_new", "2026-12-15T05:00:00.000Z"
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(d) + "\n" + '{"type": "assistant", "partial')  # half-written line
    assert usage.scan(now=HIT_TS) == 1
    assert usage.scan(now=HIT_TS) == 0


def test_limit_message_pins_the_block(usage):
    blocks = usage.blocks(HIT_TS - 2 * WINDOW)
    assert len(blocks) == 1
    b = blocks[0]
    assert b.known and (b.start, b.end) == (RESETS - WINDOW, RESETS)
    assert b.cost == pytest.approx(expected_cost())


def test_new_block_starts_at_first_message_after_end(usage, tmp_path):
    f = tmp_path / "claude" / "projects" / "demo" / "session.jsonl"
    d = json.loads(f.read_text(encoding="utf-8").splitlines()[2])
    d["message"]["id"], d["timestamp"] = "msg_late", "2026-12-15T06:10:00.000Z"
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(d) + "\n")
    usage.scan(now=HIT_TS)
    blocks = usage.blocks(HIT_TS - WINDOW)
    late = datetime(2026, 12, 15, 6, 10, tzinfo=UTC).timestamp()
    assert [(b.start, b.end) for b in blocks][-1] == (late, late + WINDOW)


def test_window_estimate_calibrates_from_limit_hits(usage):
    w = usage.window(now=HIT_TS + 60)
    assert w["source"] == "estimate" and w["samples"] == 1
    assert w["limit_usd_est"] == pytest.approx(expected_cost(), abs=0.01)
    assert w["used_pct"] == pytest.approx(100, abs=0.5) and w["resets_at"] == RESETS
    assert usage.window(now=RESETS + 60)["active"] is False


def test_status_line_rate_limits_are_ground_truth(usage):
    usage.record_statusline({"rate_limits": {"five_hour": {"used_percentage": 40,
                                                           "resets_at": RESETS}}},
                            now=HIT_TS)
    w = usage.window(now=HIT_TS + 60)
    assert (w["used_pct"], w["source"]) == (40, "status line")
    implied = usage.store.q("SELECT limit_usd FROM limit_samples WHERE source = 'statusline'")
    assert implied[0]["limit_usd"] == pytest.approx(expected_cost() / 0.4)


def test_estimate_is_not_frozen_by_a_partial_scan(usage, tmp_path):
    """A limit message read before the rest of its block was scanned must not pin a low limit."""
    late = tmp_path / "claude" / "projects" / "other"
    late.mkdir()
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    d = json.loads(lines[3])
    d["message"]["id"] = "msg_other_file"
    (late / "s.jsonl").write_text(json.dumps(d) + "\n", encoding="utf-8")
    before = usage.limit_estimate()[0]
    usage.scan(now=HIT_TS)
    assert usage.limit_estimate()[0] > before


def test_limit_button_records_a_sample(usage):
    usage.record_hit(now=HIT_TS)
    assert usage.limit_estimate()[1] >= 1


def test_repeated_presses_in_one_block_count_once(usage):
    """Three early presses in one block once pinned the limit at a third of its real size."""
    usage.record_hit(now=HIT_TS)
    n = usage.limit_estimate()[1]
    usage.record_hit(now=HIT_TS + 1)
    usage.record_hit(now=HIT_TS + 2)
    assert usage.limit_estimate()[1] == n


# value -----------------------------------------------------------------------------------

def test_cost_uses_longest_prefix(cfg):
    assert value.cost_usd(cfg, "claude-opus-5-5", input=1_000_000) == 4
    assert value.cost_usd(cfg, "claude-opus-5", input=1_000_000) == 5
    assert value.cost_usd(cfg, "claude-sonnet-5-5", cache_write_1h=1_000_000) == 4
    assert value.cost_usd(cfg, "unknown-model", input=1_000_000) == 0


def test_call_value_math(cfg):
    sonnet = cfg.price("claude-sonnet-5-5")  # $2 in, $10 out
    # digest: the pool read 200K tokens and wrote 500; Claude wrote a 100-token call and
    # read a 600-token result plus 400 of framing.
    v = value.call_value(sonnet, 200_000, 500, 100, 600, 400)
    assert v == pytest.approx((200_000 * 2 + 500 * 10 - 100 * 10 - 1000 * 2) / 1e6)
    # ask with a pasted context: Claude wrote what the pool read, so it saves nothing
    assert value.call_value(sonnet, 5000, 200, 5000, 300, 400) < 0


def test_headroom_and_pro_value(cfg, tmp_path):
    store = Store(tmp_path / "v.db")
    now = datetime(2026, 12, 16, 12, 0).astimezone().timestamp()
    cid = store.x("INSERT INTO calls (ts, tool, call_tokens, result_tokens, done)"
                  " VALUES (?, 'digest', 100, 600, 1)", (now - 3600,))
    store.log_request(provider="groq", model="m", status=200, input_tokens=200_000,
                      output_tokens=500, call_id=cid, ts=now - 3600)
    store.log_request(provider="groq", model="m", status=429, input_tokens=0, call_id=cid,
                      ts=now - 3600)
    s = value.summary(cfg, store, month_cost=31.0, now=now)
    usd = (200_000 * 2 + 500 * 10 - 100 * 10 - 1000 * 2) / 1e6
    assert s["headroom"]["today"] == {"usd": round(usd, 2), "calls": 1, "pool_tokens": 200_500}
    assert s["pro"]["paid_so_far_usd"] == round(20 * 16 / 31, 2)
    assert s["pro"]["ratio"] == round(31 / (20 * 16 / 31), 1)
    assert s["stretch"] == round((31 + round(usd, 2)) / 31, 2)
    shares = value.request_savings(cfg, store, [1, 2])
    assert shares == {1: pytest.approx(usd)}
