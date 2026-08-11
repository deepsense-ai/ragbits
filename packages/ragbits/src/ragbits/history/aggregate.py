"""Metrics over the history tables — the whole point of storing history per-SDK-native.

The old SQL views (``v_usage`` / ``v_cost`` / ``v_conversation_stats`` / ``v_transcript``) are
Python rollups now: each public function opens ONE read snapshot and scans the tenant's
``turns`` / ``llm_calls`` / ``messages`` / ``conversations`` key prefixes, so every function is
agnostic to which SDK produced the data — the normalisation happened at write time, exactly as
before. Cost is priced per call against :mod:`.pricing` with the old view's semantics: the
newest price version not newer than the call, ``None`` (visible, not zero) when unpriced.

The printer adds ANSI colour only on a real terminal (``isatty``), so piped / CI output stays
plain.
"""

from __future__ import annotations

import sys
from datetime import datetime

from rb2.db import Database, ReadView

from .pricing import call_cost_usd, resolve_price
from .tables import CONVERSATIONS, LLM_CALLS, MESSAGES, TURNS

# --------------------------------------------------------------------------------------
# Data — Python rollups over the core tables (was: SQL views)
# --------------------------------------------------------------------------------------


def total_tokens(row: dict) -> int:
    """``COALESCE(total_tokens, input_tokens + output_tokens)`` for a turns row.

    Public because it is a composition *rule*, not a local convenience: every reader of the turns
    rows — this module's report and the ``rb2-analytics`` turn facts — has to fold the two token sources
    the same way, or the same database answers two different numbers. Each addend defaults to 0, so
    a row missing one of them contributes what it does know rather than dropping out of the sum.
    """
    total = row.get("total_tokens")
    return total if total is not None else row.get("input_tokens", 0) + row.get("output_tokens", 0)


def _nones_last(value: object) -> tuple[bool, object]:
    """Sort key mirroring SQL's ascending NULLS-last default."""
    return (value is None, value)


def overview(db: Database, tenant_id: str) -> dict:
    """Tenant-wide KPI totals."""
    with db.read() as view:
        conv_rows = view.prefix(CONVERSATIONS, tenant_id)
        turn_rows = view.prefix(TURNS, tenant_id)
        messages = len(view.prefix(MESSAGES, tenant_id))
    turns = [row for _, row in turn_rows]
    return {
        "conversations": len(conv_rows),
        "users": len({row["user_id"] for _, row in conv_rows if row.get("user_id") is not None}),
        "agents": len({row["agent_id"] for _, row in conv_rows if row.get("agent_id") is not None}),
        "turns": len(turns),
        "failed_turns": sum(1 for row in turns if row.get("status") == "error"),
        "input_tokens": sum(row.get("input_tokens", 0) for row in turns),
        "output_tokens": sum(row.get("output_tokens", 0) for row in turns),
        "total_tokens": sum(total_tokens(row) for row in turns),
        "tool_calls": sum(row.get("tool_calls") or 0 for row in turns),
        "models": len({row["model"] for row in turns if row.get("model") is not None}),
        "messages": messages,
    }


def _group_turns(db: Database, tenant_id: str, key_of) -> dict[tuple, list[dict]]:
    groups: dict[tuple, list[dict]] = {}
    with db.read() as view:
        for key, row in view.prefix(TURNS, tenant_id):
            groups.setdefault(key_of(key, row), []).append(row)
    return groups


def usage_by_conversation(db: Database, tenant_id: str) -> list[dict]:
    groups = _group_turns(
        db, tenant_id, lambda key, row: (row.get("sdk"), key[1], row.get("provider"), row.get("model"))
    )
    out = [
        {
            "sdk": sdk,
            "conversation_id": conversation_id,
            "provider": provider,
            "model": model,
            "turns": len(rows),
            "input_tokens": sum(r.get("input_tokens", 0) for r in rows),
            "output_tokens": sum(r.get("output_tokens", 0) for r in rows),
            "total_tokens": sum(total_tokens(r) for r in rows),
            "cached_tokens": sum(r.get("cached_tokens") or 0 for r in rows),
            "tool_calls": sum(r.get("tool_calls") or 0 for r in rows),
        }
        for (sdk, conversation_id, provider, model), rows in groups.items()
    ]
    out.sort(key=lambda r: (_nones_last(r["sdk"]), _nones_last(r["conversation_id"])))
    return out


def totals_by_sdk(db: Database, tenant_id: str) -> list[dict]:
    groups = _group_turns(db, tenant_id, lambda key, row: (row.get("sdk"),))
    out = []
    for (sdk,), rows in groups.items():
        latencies = [r["latency_ms"] for r in rows if r.get("latency_ms") is not None]
        out.append(
            {
                "sdk": sdk,
                "turns": len(rows),
                "input_tokens": sum(r.get("input_tokens", 0) for r in rows),
                "output_tokens": sum(r.get("output_tokens", 0) for r in rows),
                "total_tokens": sum(total_tokens(r) for r in rows),
                "tool_calls": sum(r.get("tool_calls") or 0 for r in rows),
                "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
            }
        )
    out.sort(key=lambda r: _nones_last(r["sdk"]))
    return out


def totals_by_provider(db: Database, tenant_id: str) -> list[dict]:
    groups = _group_turns(db, tenant_id, lambda key, row: (row.get("provider"),))
    out = [
        {
            "provider": provider,
            "turns": len(rows),
            "input_tokens": sum(r.get("input_tokens", 0) for r in rows),
            "output_tokens": sum(r.get("output_tokens", 0) for r in rows),
            "total_tokens": sum(total_tokens(r) for r in rows),
        }
        for (provider,), rows in groups.items()
    ]
    out.sort(key=lambda r: _nones_last(r["provider"]))
    return out


def totals_by_model(db: Database, tenant_id: str) -> list[dict]:
    groups = _group_turns(db, tenant_id, lambda key, row: (row.get("provider"), row.get("model")))
    out = [
        {
            "provider": provider,
            "model": model,
            "turns": len(rows),
            "input_tokens": sum(r.get("input_tokens", 0) for r in rows),
            "output_tokens": sum(r.get("output_tokens", 0) for r in rows),
            "total_tokens": sum(total_tokens(r) for r in rows),
        }
        for (provider, model), rows in groups.items()
    ]
    out.sort(key=lambda r: r["total_tokens"], reverse=True)
    return out


def _priced_calls(view: ReadView, tenant_id: str) -> list[tuple[tuple, dict, float | None]]:
    """Every llm_calls row with its resolved USD cost — the old ``v_cost`` grain."""
    out = []
    for key, row in view.prefix(LLM_CALLS, tenant_id):
        price = resolve_price(row.get("provider"), row.get("model"), row["created_at"])
        cost = call_cost_usd(
            price,
            row.get("input_tokens", 0),
            row.get("output_tokens", 0),
            row.get("cached_tokens"),
            row.get("cache_write_tokens"),
        )
        out.append((key, row, cost))
    return out


def _sum_costs(costs: list[float | None]) -> float | None:
    """SQL ``SUM``: skip NULLs; all-NULL (or empty) sums to NULL."""
    known = [c for c in costs if c is not None]
    return sum(known) if known else None


def _cost_sort_key(row: dict) -> tuple[bool, float]:
    """``ORDER BY cost_usd DESC NULLS LAST``."""
    cost = row["cost_usd"]
    return (cost is None, -(cost or 0.0))


def cost_by_model(db: Database, tenant_id: str) -> list[dict]:
    """USD cost per model, from the per-call grain (llm_calls × pricing).

    ``cost_usd`` is None for models with no pricing row — shown rather than hidden, so a missing
    price is visible in the report instead of silently reading as $0.
    """
    groups: dict[tuple, list[tuple[dict, float | None]]] = {}
    with db.read() as view:
        for _key, row, cost in _priced_calls(view, tenant_id):
            groups.setdefault((row.get("provider"), row.get("model")), []).append((row, cost))
    out = [
        {
            "provider": provider,
            "model": model,
            "calls": len(entries),
            "input_tokens": sum(r.get("input_tokens", 0) for r, _ in entries),
            "output_tokens": sum(r.get("output_tokens", 0) for r, _ in entries),
            "cached_tokens": sum(r.get("cached_tokens") or 0 for r, _ in entries),
            "cost_usd": _sum_costs([c for _, c in entries]),
        }
        for (provider, model), entries in groups.items()
    ]
    out.sort(key=_cost_sort_key)
    return out


def cost_by_actor(db: Database, tenant_id: str) -> list[dict]:
    """USD cost per person who drove a turn (@nb/task/0055) — the split a conversation shared
    with ``write`` access needs, since its spend would otherwise all read as the owner's.

    ``actor_user_id`` is None for turns no person drove: the runner path, rows predating the
    field, and rows an erase has tombstoned (erasure deliberately drops the attribution — see
    ``retention.erase_conversation``). Those aggregate into a single None row rather than being
    hidden, so the tenant total here still matches ``cost_by_model``.

    The actor of a call is its turn's ``actor_user_id``, resolved like the old view's scalar
    subquery: the FIRST ``turns`` row (by key order) of the call's (conversation, turn_index).
    """
    groups: dict[str | None, list[tuple[dict, float | None]]] = {}
    actor_cache: dict[tuple[str, int], str | None] = {}
    with db.read() as view:
        for key, row, cost in _priced_calls(view, tenant_id):
            conversation_id, turn_index = key[1], key[2]
            cache_key = (conversation_id, turn_index)
            if cache_key not in actor_cache:
                first = view.prefix(TURNS, tenant_id, conversation_id, turn_index, limit=1)
                actor_cache[cache_key] = first[0][1].get("actor_user_id") if first else None
            groups.setdefault(actor_cache[cache_key], []).append((row, cost))
    out = [
        {
            "actor_user_id": actor,
            "calls": len(entries),
            "input_tokens": sum(r.get("input_tokens", 0) for r, _ in entries),
            "output_tokens": sum(r.get("output_tokens", 0) for r, _ in entries),
            "cached_tokens": sum(r.get("cached_tokens") or 0 for r, _ in entries),
            "cost_usd": _sum_costs([c for _, c in entries]),
        }
        for actor, entries in groups.items()
    ]
    out.sort(key=_cost_sort_key)
    return out


def conversation_stats(db: Database, tenant_id: str) -> list[dict]:
    with db.read() as view:
        conv_rows = view.prefix(CONVERSATIONS, tenant_id)
        msg_by_conv: dict[str, list[dict]] = {}
        for key, row in view.prefix(MESSAGES, tenant_id):
            msg_by_conv.setdefault(key[1], []).append(row)
        turns_by_conv: dict[str, list[dict]] = {}
        for key, row in view.prefix(TURNS, tenant_id):
            turns_by_conv.setdefault(key[1], []).append(row)
    out = []
    for key, conv in conv_rows:
        conversation_id = key[1]
        msgs = msg_by_conv.get(conversation_id, [])
        usg = turns_by_conv.get(conversation_id, [])
        last_activity = max((m["created_at"] for m in msgs), default=None)
        duration = round(((last_activity or conv["created_at"]) - conv["created_at"]).total_seconds())
        tool_calls = sum(t.get("tool_calls") or 0 for t in usg)
        out.append(
            {
                "conversation_id": conversation_id,
                "user_id": conv.get("user_id"),
                "sdk": conv.get("sdk"),
                "agent_id": conv.get("agent_id"),
                "status": conv.get("status"),
                "started_at": conv["created_at"],
                "duration_seconds": duration,
                "messages": len(msgs),
                "turns": len({m["turn_index"] for m in msgs}),
                "tool_calls": tool_calls,
                "used_tools": tool_calls > 0,
                "total_tokens": sum(total_tokens(t) for t in usg),
            }
        )
    out.sort(key=lambda r: r["started_at"])
    return out


def transcript(db: Database, tenant_id: str, conversation_id: str) -> list[dict]:
    with db.read() as view:
        rows = view.prefix(MESSAGES, tenant_id, conversation_id)
    return [
        {
            "seq": key[2],
            "turn_index": row["turn_index"],
            "agent_id": row.get("agent_id"),
            "role": row.get("role"),
            "model": row.get("model"),
            "provider": row.get("provider"),
            "text_content": row.get("text_content"),
        }
        for key, row in rows
    ]


# --------------------------------------------------------------------------------------
# Pretty printing (colour only on a TTY)
# --------------------------------------------------------------------------------------


def _color() -> bool:
    return sys.stdout.isatty()


def _c(text: object, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _color() else str(text)


def _int(v: object) -> str:
    return "-" if v is None else f"{int(v):,}"


def _usd(v: object) -> str:
    return "-" if v is None else f"${float(v):,.4f}"


def _dur(v: object) -> str:
    if v is None:
        return "-"
    s = int(v)
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m{sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


_RIGHT = {"num", "dur", "usd"}


def _table(rows: list[dict], cols: list[tuple[str, str, str]]) -> None:
    """cols = list of (key, header, kind); kind in {'text','num','dur','bool','usd'}."""

    def cell(value: object, kind: str) -> str:
        if kind == "num":
            return _int(value)
        if kind == "dur":
            return _dur(value)
        if kind == "usd":
            return _usd(value)
        if kind == "bool":
            return "✓" if value else "·"
        return "-" if value is None else str(value)

    body = [[cell(row.get(k), kind) for (k, _, kind) in cols] for row in rows]
    widths = [max([len(cols[i][1]), *[len(r[i]) for r in body]]) for i in range(len(cols))]

    def pad(text: str, i: int) -> str:
        return text.rjust(widths[i]) if cols[i][2] in _RIGHT else text.ljust(widths[i])

    print("  " + "  ".join(_c(pad(cols[i][1], i), "1;36") for i in range(len(cols))))
    print("  " + "  ".join(_c("─" * widths[i], "2") for i in range(len(cols))))
    for r in body:
        print("  " + "  ".join(pad(r[i], i) for i in range(len(cols))))


def _section(title: str) -> None:
    print("\n" + _c(f"▸ {title}", "1;35"))


def print_report(db: Database, tenant_id: str) -> None:
    """Human-readable token + activity report for a tenant, aggregated across every SDK."""
    bar = "═" * 68
    print(_c(bar, "36"))
    print(_c("  RAGBITS · conversation-history report", "1;36") + _c(f"    {datetime.now():%Y-%m-%d %H:%M}", "2"))
    print("  " + _c("tenant: ", "2") + tenant_id)
    print(_c(bar, "36"))

    ov = overview(db, tenant_id)
    if not ov["conversations"]:
        print("\n  (no data for this tenant — serve a conversation first)")
        return

    print()
    for key, label in [
        ("conversations", "conversations"),
        ("turns", "turns"),
        ("failed_turns", "failed turns"),
        ("messages", "messages"),
        ("total_tokens", "tokens"),
        ("tool_calls", "tool calls"),
        ("users", "users"),
        ("agents", "agents"),
        ("models", "models"),
    ]:
        print("  " + _c(f"{label:>13}", "2") + "  " + _c(_int(ov[key]), "1"))

    _section("By SDK")
    _table(
        totals_by_sdk(db, tenant_id),
        [
            ("sdk", "sdk", "text"),
            ("turns", "turns", "num"),
            ("input_tokens", "in", "num"),
            ("output_tokens", "out", "num"),
            ("total_tokens", "total", "num"),
            ("tool_calls", "tools", "num"),
            ("avg_latency_ms", "avg ms", "num"),
        ],
    )

    _section("By provider")
    _table(
        totals_by_provider(db, tenant_id),
        [
            ("provider", "provider", "text"),
            ("turns", "turns", "num"),
            ("input_tokens", "in", "num"),
            ("output_tokens", "out", "num"),
            ("total_tokens", "total", "num"),
        ],
    )

    _section("By model")
    _table(
        totals_by_model(db, tenant_id),
        [
            ("provider", "provider", "text"),
            ("model", "model", "text"),
            ("turns", "turns", "num"),
            ("input_tokens", "in", "num"),
            ("output_tokens", "out", "num"),
            ("total_tokens", "total", "num"),
        ],
    )

    _section("Cost by model (llm_calls × pricing)")
    _table(
        cost_by_model(db, tenant_id),
        [
            ("provider", "provider", "text"),
            ("model", "model", "text"),
            ("calls", "calls", "num"),
            ("input_tokens", "in", "num"),
            ("output_tokens", "out", "num"),
            ("cached_tokens", "cached", "num"),
            ("cost_usd", "cost", "usd"),
        ],
    )

    # Only worth a section when something is actually attributed. A deployment that predates
    # `turns.actor_user_id`, or one driven entirely by the runners (no principal in scope), would
    # otherwise get a section containing a single "unattributed" row saying nothing.
    by_actor = cost_by_actor(db, tenant_id)
    if any(row["actor_user_id"] is not None for row in by_actor):
        _section("Cost by writer")
        _table(
            # None is a real bucket, not missing data: runner-path turns, rows predating the
            # field, and rows an erase has scrubbed all land here. Naming it beats a bare "-".
            [{**row, "actor_user_id": row["actor_user_id"] or "(unattributed)"} for row in by_actor],
            [
                ("actor_user_id", "writer", "text"),
                ("calls", "calls", "num"),
                ("input_tokens", "in", "num"),
                ("output_tokens", "out", "num"),
                ("cached_tokens", "cached", "num"),
                ("cost_usd", "cost", "usd"),
            ],
        )

    _section("Per conversation")
    _table(
        conversation_stats(db, tenant_id),
        [
            ("user_id", "user", "text"),
            ("agent_id", "agent", "text"),
            ("sdk", "sdk", "text"),
            ("status", "status", "text"),
            ("duration_seconds", "time", "dur"),
            ("messages", "msgs", "num"),
            ("turns", "turns", "num"),
            ("tool_calls", "tools", "num"),
            ("used_tools", "used", "bool"),
            ("total_tokens", "tokens", "num"),
        ],
    )
