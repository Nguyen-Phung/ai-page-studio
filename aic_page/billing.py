"""What each call actually costs, and a hard stop when the month's budget is gone.

Until now the only thing between the operator and a bill was a count of requests, which was safe only
because the key belonged to a project that could not be charged. A paid key changes that: the same number
of calls can cost very different amounts depending on the model and the size of the source document, so the
tool has to count money, not calls.

Rates are not shipped with the tool. Google's price list changes, and a number baked in here that quietly
went stale would be worse than no number at all - it would read like a fact. The operator enters the rates
for the model they use, and until they do, the tool says so plainly and falls back to a cap on tokens,
which needs no price to be enforceable.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .generation import WorkflowError
from .storage import Store, now

MILLION = 1_000_000
DEFAULTS = json.loads((Path(__file__).resolve().parents[1] / "config/pricing.json").read_text(encoding="utf-8"))


def rates(store: Store, model: str) -> dict | None:
    """USD per million tokens for one model, or None when nobody has entered them yet."""
    table = {**{k: v for k, v in DEFAULTS.items() if not k.startswith("_")}, **(store.setting("pricing", {}) or {})}
    entry = table.get(model)
    if not isinstance(entry, dict):
        return None
    if entry.get("input") is None or entry.get("output") is None:
        return None
    return {"input": float(entry["input"]), "output": float(entry["output"])}


def cost_of(store: Store, model: str, prompt_tokens: int, output_tokens: int) -> float | None:
    """What one call cost, or None when the rates for that model are unknown."""
    price = rates(store, model)
    if price is None:
        return None
    return (prompt_tokens * price["input"] + output_tokens * price["output"]) / MILLION


def usage_of(response: dict) -> tuple[int, int]:
    """Real token counts from Gemini's own usageMetadata; zeros when it did not send any.

    Output is taken as total minus prompt, not candidatesTokenCount. A reasoning model reports its thinking
    separately as thoughtsTokenCount, and Google's price list charges thinking at the output rate - so
    reading only the candidates count understates the bill, on one measured call by about three times.
    """
    meta = response.get("usageMetadata") if isinstance(response, dict) else None
    if not isinstance(meta, dict):
        return 0, 0
    prompt = meta.get("promptTokenCount") or 0
    total = meta.get("totalTokenCount")
    if isinstance(total, (int, float)) and total:
        return int(prompt), max(0, int(total) - int(prompt))
    billed = (meta.get("candidatesTokenCount") or 0) + (meta.get("thoughtsTokenCount") or 0)
    return int(prompt), int(billed)


def month_start() -> str:
    today = datetime.now(timezone.utc)
    return today.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def record(store: Store, usage_id: int | None, model: str, kind: str, prompt_tokens: int, output_tokens: int):
    """Attach what a call really used to its reserved row, or add a row for a call that reserved none."""
    money = cost_of(store, model, prompt_tokens, output_tokens)
    if usage_id is None:
        store.execute("""INSERT INTO api_usage(created,model,kind,prompt_tokens,output_tokens,cost)
          VALUES (?,?,?,?,?,?)""", (now(), model, kind, prompt_tokens, output_tokens, money))
        return
    store.execute("UPDATE api_usage SET model=?,kind=?,prompt_tokens=?,output_tokens=?,cost=? WHERE id=?",
                  (model, kind, prompt_tokens, output_tokens, money, usage_id))


def spent(store: Store) -> dict:
    """This month so far: calls, tokens, the cost that could be priced, and how many calls could not be."""
    rows = store.rows("""SELECT model,prompt_tokens,output_tokens,cost FROM api_usage WHERE created>=?""",
                      (month_start(),))
    tokens = sum((r["prompt_tokens"] or 0) + (r["output_tokens"] or 0) for r in rows)
    priced = [r for r in rows if r["cost"] is not None]
    unpriced = [r for r in rows if r["cost"] is None and (r["prompt_tokens"] or r["output_tokens"])]
    return {"calls": len(rows), "tokens": tokens, "cost": round(sum(r["cost"] for r in priced), 4),
            "unpriced": len(unpriced), "models": sorted({r["model"] for r in rows if r["model"]})}


def budget(store: Store) -> float:
    return float(store.setting("monthly_budget_usd", 0) or 0)


def check(store: Store, model: str):
    """Refuse a call that the month's budget cannot pay for.

    Two caps, because either one can be the only one that works. The money cap needs rates and is the one
    the operator actually cares about; the token cap needs nothing and still holds when the rates for a
    model have not been entered, which is exactly when a runaway would otherwise go unnoticed.
    """
    used = spent(store)
    limit = budget(store)
    if limit and used["cost"] >= limit:
        raise WorkflowError("budget_exhausted")
    ceiling = int(store.setting("monthly_token_limit", 0) or 0)
    if ceiling and used["tokens"] >= ceiling:
        raise WorkflowError("token_budget_exhausted")
    if limit and rates(store, model) is None:
        # A budget that cannot see this model's price is not a budget. Say so rather than pretend.
        raise WorkflowError("pricing_missing")


def draft_quality(store: Store, days: int = 30) -> list[dict]:
    """Per model: drafts kept, drafts thrown away, and the checks they failed.

    A dearer model only earns its price if fewer drafts are rejected, so the decision needs this beside the
    spend rather than an impression that the writing reads better. Both sides are counted, never inferred:
    posts carry the model that wrote them, and each rejection is recorded with its own.
    """
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    tally: dict[str, dict] = {}

    def entry(model: str) -> dict:
        return tally.setdefault(model or "?", {"model": model or "?", "kept": 0, "rejected": 0, "reasons": {}})

    for row in store.rows("SELECT model, COUNT(*) AS n FROM posts WHERE created>=? GROUP BY model", (since,)):
        entry(row["model"])["kept"] = row["n"]
    for row in store.rows("SELECT details FROM events WHERE action='draft_rejected' AND created>=?", (since,)):
        model, _, reasons = (row["details"] or "").partition(": ")
        record_for = entry(model)
        record_for["rejected"] += 1
        for reason in filter(None, reasons.split(",")):
            record_for["reasons"][reason] = record_for["reasons"].get(reason, 0) + 1
    entry(store.setting("gemini_model", "gemini-2.5-flash"))
    for row in tally.values():
        attempts = row["kept"] + row["rejected"]
        row["reject_rate"] = round(row["rejected"] / attempts, 3) if attempts else 0.0
    return sorted(tally.values(), key=lambda row: -(row["kept"] + row["rejected"]))
