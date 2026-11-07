"""Value conversion for the shared Rust analytics calculations shipped in this wheel.

Storage readers and pricing registries belong to callers. The bridge neither opens a database
nor retains a process-global pricing registry.
"""

from __future__ import annotations

import json
from dataclasses import is_dataclass
from datetime import datetime
from typing import Any

from ._native import analytics_calculate, analytics_scan


def _default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value):
        # Shallow on purpose: the registry crosses on every pricing call, and `asdict` deep-copies
        # each of its thousands of flat rows.
        return vars(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"unsupported analytics value: {type(value).__name__}")


def dumps(value: Any) -> str:
    return json.dumps(value, default=_default)


def annotation_record(record: dict) -> dict:
    """Keep calculation values; retain unsupported seen items as slots in dim_seen_count."""
    main = record.get("main")
    index = record.get("turn_index")
    return {
        "main": main if isinstance(main, str) else None,
        "additional": [label if isinstance(label, str) else None for label in record.get("additional") or ()],
        "seen": [label if isinstance(label, str) else None for label in record.get("seen") or ()],
        "version": str(record.get("version") or ""),
        "turn_index": index if isinstance(index, int) else 0,
    }


def calculate(operation: str, data: Any = None) -> Any:
    if operation == "labels":
        data = annotation_record(data)
    return json.loads(analytics_calculate(operation, dumps(data)))


def scan_pages(page, cancelled, *, options: dict) -> dict:
    return json.loads(analytics_scan(page, cancelled, dumps(options)))


SUBAGENT_EVENT = "ragbits.subagent"


#: A sub-run's lifecycle: the start names it (ADR 0246); the start and its end time it and say how it
#: ended (ADR 0251). Every other event of the run stays on this side of the seam.
_LIFECYCLE = ("RUN_STARTED", "RUN_FINISHED", "RUN_ERROR")


def _subagent_lifecycle(envelope: Any) -> dict | None:
    """A sub-agent envelope cut to the lifecycle event it carries, at any depth; every other one to None.

    What crosses is the run's id, the start's ``label``/``name``, the event type and its own
    ``timestamp`` — never the input, the text, tool arguments, the structured ``result`` or an
    error's ``message`` (ADR 0246, ADR 0251).
    """
    depth = 0
    while isinstance(envelope, dict) and isinstance(inner := envelope.get("event"), dict):
        kind = inner.get("type")
        if kind in _LIFECYCLE:
            event: dict = {"type": kind}
            stamp = inner.get("timestamp")
            if isinstance(stamp, int) and not isinstance(stamp, bool):
                event["timestamp"] = stamp
            run_id = envelope.get("runId")
            cut: dict = {"runId": run_id if isinstance(run_id, str) else None, "event": event}
            if kind == "RUN_STARTED":
                for field in ("label", "name"):
                    text = envelope.get(field)
                    cut[field] = text if isinstance(text, str) else None
            for _ in range(depth):
                cut = {"event": {"type": "CUSTOM", "name": SUBAGENT_EVENT, "value": cut}}
            return cut
        if kind != "CUSTOM" or inner.get("name") != SUBAGENT_EVENT:
            return None
        envelope = inner.get("value")
        depth += 1
    return None


def calculation_row(row: dict, *, table: str = "conversations") -> dict:
    """Project stored values onto calculation columns; opaque SDK payloads never cross the seam.

    Python's history codec returns datetime objects. A caller-built string is not a dated row,
    even if it happens to look like ISO 8601; the aggregate reader has its own wire date codec.
    """
    fields = {
        "conversations": ("sdk", "user_id", "status"),
        "turns": (
            "status",
            "provider",
            "model",
            "actor_user_id",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "total_tokens",
            "tool_calls",
            "latency_ms",
        ),
        "llm_calls": (
            "provider",
            "model",
            "purpose",
            "agent_id",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "cache_write_tokens",
            "cost_usd",
        ),
        "agui_events": ("turn_index", "event_type"),
    }[table]
    out = {key: row[key] for key in fields if key in row}
    metadata = row.get("metadata")
    if table == "conversations" and isinstance(metadata, dict):
        annotations = metadata.get("annotations")
        if isinstance(annotations, dict):
            out["metadata"] = {
                "annotations": {
                    dimension: annotation_record(record)
                    for dimension, record in annotations.items()
                    if isinstance(record, dict)
                }
            }
    event = row.get("event")
    if table == "agui_events" and isinstance(event, dict):
        # The fact counts only the start marker, custom-event name, or subagent labels: a SUBAGENTS
        # card's rows, a tool display that names the call it runs under (ADR 0174), or a declared
        # sub-agent's run start, nested ones included (ADR 0246) — and, for the per-run grain, that
        # run's end and the lifecycle events' own times (ADR 0251).
        projected = {}
        if row.get("event_type") == "CUSTOM":
            projected = {"name": event.get("name")}
            value = event.get("value")
            parent = value.get("parentToolCallId") if isinstance(value, dict) else None
            if event.get("name") == "ragbits.tool_display" and parent:
                projected["value"] = {"label": value.get("label"), "parentToolCallId": parent}
            elif event.get("name") == SUBAGENT_EVENT:
                envelope = _subagent_lifecycle(value)
                if envelope is not None:
                    projected["value"] = envelope
        elif row.get("event_type") == "ACTIVITY_SNAPSHOT":
            projected = {"activityType": event.get("activityType")}
            if event.get("activityType") == "SUBAGENTS":
                content = event.get("content")
                entries = content.get("subagents") if isinstance(content, dict) else None
                if isinstance(entries, list):
                    projected["content"] = {
                        "subagents": [
                            {"label": entry.get("label")} if isinstance(entry, dict) else None for entry in entries
                        ]
                    }
        out["event"] = projected
    at = row.get("created_at")
    out["created_at"] = at if isinstance(at, datetime) else None
    return out


def raw_rows(rows: list, *, table: str) -> list[dict]:
    return [{"key": key, "value": calculation_row(row, table=table)} for key, row in rows]


def pricing_row(row: dict) -> dict:
    """Pricing never needs annotations, events, or opaque SDK values."""
    out = {
        key: row[key]
        for key in (
            "sdk",
            "provider",
            "model",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "cache_write_tokens",
            "reported_cost_usd",
        )
        if key in row
    }
    at = row.get("created_at")
    out["created_at"] = at if isinstance(at, datetime) else None
    return out
