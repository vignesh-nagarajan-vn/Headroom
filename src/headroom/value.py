"""Dollar value, all estimates at Claude API list prices.

Pro value: what this month's Claude Code usage would have cost on the API, against the plan's
price prorated to today.

Headroom value: for each finished pool call, what Claude would have spent doing the work
itself (reading the input the pool read, writing the output it wrote) minus what the call
cost Claude (writing the tool call, reading the result back, plus fixed framing), priced at a
baseline model. Sonnet by default, so the number stays conservative.
"""

from __future__ import annotations

import calendar
import time
from datetime import datetime, timedelta

from .config import Config, Price
from .store import Store

M = 1_000_000


def cost_usd(cfg: Config, model: str, input: int = 0, output: int = 0, cache_write_5m: int = 0,
             cache_write_1h: int = 0, cache_read: int = 0) -> float:
    p = cfg.price(model)
    if p is None:
        return 0.0
    w1h = p.cache_write_1h if p.cache_write_1h is not None else p.input * 2
    return (input * p.input + output * p.output + cache_write_5m * p.cache_write
            + cache_write_1h * w1h + cache_read * p.cache_read) / M


def call_value(price: Price, pool_in: int, pool_out: int, call_tokens: int,
               result_tokens: int, overhead: int) -> float:
    """USD Claude saved on one pool call. Claude writes the call (output price) and reads the
    result and framing (input price). Can be negative: pasting a big context into `ask`
    costs Claude about as much as doing the work."""
    did = pool_in * price.input + pool_out * price.output
    spent = call_tokens * price.output + (result_tokens + overhead) * price.input
    return (did - spent) / M


def period_starts(now: float) -> dict[str, float]:
    local = datetime.fromtimestamp(now).astimezone()
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return {"today": day.timestamp(),
            "week": (day - timedelta(days=day.weekday())).timestamp(),
            "month": day.replace(day=1).timestamp()}


def calls_since(store: Store, since: float) -> list:
    return store.q(
        "SELECT c.id, c.tool, c.call_tokens, c.result_tokens,"
        " COALESCE(SUM(r.input_tokens), 0) pool_in, COALESCE(SUM(r.output_tokens), 0) pool_out"
        " FROM calls c JOIN requests r ON r.call_id = c.id AND r.status = 200"
        " WHERE c.done = 1 AND c.ts >= ? GROUP BY c.id", (since,))


def headroom_value(cfg: Config, store: Store, now: float | None = None) -> dict:
    now = now or time.time()
    price = cfg.price(cfg.baseline_model)
    assert price is not None  # checked when the config loads
    out: dict = {"baseline_model": cfg.baseline_model}
    for name, since in period_starts(now).items():
        rows = calls_since(store, since)
        out[name] = {
            "usd": round(sum(call_value(price, r["pool_in"], r["pool_out"], r["call_tokens"],
                                        r["result_tokens"], cfg.overhead_tokens)
                             for r in rows), 2),
            "calls": len(rows),
            "pool_tokens": sum(r["pool_in"] + r["pool_out"] for r in rows),
        }
    return out


def pro_value(cfg: Config, month_cost: float, now: float | None = None) -> dict:
    now = now or time.time()
    local = datetime.fromtimestamp(now).astimezone()
    days = calendar.monthrange(local.year, local.month)[1]
    paid = cfg.plan_usd * local.day / days
    return {"plan_usd": cfg.plan_usd, "paid_so_far_usd": round(paid, 2),
            "api_equivalent_usd": round(month_cost, 2),
            "ratio": round(month_cost / paid, 1) if paid else None}


def summary(cfg: Config, store: Store, month_cost: float, now: float | None = None) -> dict:
    """Pro value, Headroom value, and how far Headroom stretched the plan this month."""
    hv = headroom_value(cfg, store, now)
    pv = pro_value(cfg, month_cost, now)
    stretch = None
    if month_cost > 0:
        stretch = round((month_cost + max(0.0, hv["month"]["usd"])) / month_cost, 2)
    return {"pro": pv, "headroom": hv, "stretch": stretch}


def request_savings(cfg: Config, store: Store, request_ids: list[int]) -> dict[int, float]:
    """Each request's share of its call's value, by tokens, for the dashboard log."""
    if not request_ids:
        return {}
    price = cfg.price(cfg.baseline_model)
    assert price is not None
    marks = ",".join("?" * len(request_ids))
    rows = store.q(f"SELECT id, call_id, input_tokens + output_tokens t FROM requests"
                   f" WHERE id IN ({marks}) AND status = 200", tuple(request_ids))
    call_ids = sorted({r["call_id"] for r in rows if r["call_id"]})
    if not call_ids:
        return {}
    cmarks = ",".join("?" * len(call_ids))
    calls = {c["id"]: c for c in store.q(
        "SELECT c.id, c.call_tokens, c.result_tokens, c.done,"
        " COALESCE(SUM(r.input_tokens), 0) pool_in, COALESCE(SUM(r.output_tokens), 0) pool_out"
        f" FROM calls c JOIN requests r ON r.call_id = c.id AND r.status = 200"
        f" WHERE c.id IN ({cmarks}) GROUP BY c.id", tuple(call_ids))}
    out = {}
    for r in rows:
        c = calls.get(r["call_id"])
        if not c or not c["done"]:
            continue
        total = c["pool_in"] + c["pool_out"]
        v = call_value(price, c["pool_in"], c["pool_out"], c["call_tokens"],
                       c["result_tokens"], cfg.overhead_tokens)
        out[r["id"]] = v * r["t"] / total if total else 0.0
    return out
