"""Bounded selection from the recorded wire log, in one database snapshot."""

from __future__ import annotations

import hashlib
import json
import threading
import time

from rb2.auth.tables import AUTH_SCHEMA, USERS
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS
from rb2.ext.record import AGUI_EVENTS, CONVERSATIONS, USER_MESSAGE_EVENT

from .model import Conversation, Filters, Message

SCAN_LIMIT = 10000
EVENT_LIMIT = 20000
TEXT_LIMIT = 1_000_000


def readable(row):
    return row is not None and row.get("status") != "deleted" and row.get("replay_removed_at") is None


def _property(account, path):
    value = account
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return False, None
        value = value[part]
    return True, value


def _matches(row, filters, view):
    if not readable(row):
        return False
    if filters.agent_id is not None and row.get("agent_id") != filters.agent_id:
        return False
    if filters.user_id is not None and row.get("user_id") != filters.user_id:
        return False
    annotations = (row.get("metadata") or {}).get("annotations") or {}
    for dimension, wanted in filters.annotations.items():
        labels = annotations.get(dimension) or {}
        current = [labels.get("main"), *(labels.get("additional") or [])]
        if not any(label in wanted for label in current):
            return False
    if filters.user_properties:
        # Only explicitly named fields are compared. The directory never leaves this read.
        account = view.get("auth/users", (row.get("user_id") or "",)) or {}
        for path, wanted in filters.user_properties.items():
            found, actual = _property(account, path)
            if not found or json.dumps(actual, sort_keys=True) != json.dumps(wanted, sort_keys=True):
                return False
    return True


def snapshot(view, tenant, conversation_id):
    lo, hi = keys.prefix_range(tenant, conversation_id)
    rows = view.range(AGUI_EVENTS, lo=lo, hi=hi, limit=EVENT_LIMIT + 1)
    if not rows or len(rows) > EVENT_LIMIT:
        return None
    messages = {}
    tools = {}
    text_size = 0
    last_message = None
    for key, row in rows:
        event = row.get("event") or {}
        kind = event.get("type", row.get("event_type"))
        if kind == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
            value = event.get("value") or {}
            text = value.get("content", "") if isinstance(value, dict) else str(value)
            if not isinstance(text, str):
                text = json.dumps(text)
            identity = value.get("message_id", f"user-{key[-1]}") if isinstance(value, dict) else key[-1]
            messages[("user", identity)] = ["user", text]
            text_size += len(text)
        elif kind in {"TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_CHUNK"}:
            identity = event.get("messageId", last_message)
            if identity is None:
                continue
            last_message = identity
            message = messages.setdefault(("assistant", identity), ["assistant", ""])
            if kind != "TEXT_MESSAGE_START":
                delta = event.get("delta") or ""
                message[1] += delta
                text_size += len(delta)
        elif kind == "TOOL_CALL_START":
            tools[event.get("toolCallId", key[-1])] = event.get("toolCallName", "")
        elif kind == "MESSAGES_SNAPSHOT":
            messages.clear()
            tools.clear()
            last_message = None
            text_size = 0
            for index, message in enumerate(event.get("messages") or []):
                role = message.get("role")
                text = message.get("content") or ""
                identity = message.get("id", f"snapshot-{index}")
                if role in {"user", "assistant"} and isinstance(text, str) and (text or role == "user"):
                    messages[(role, identity)] = [role, text]
                    text_size += len(text)
                    if role == "assistant":
                        last_message = identity
                if role == "assistant":
                    for call in message.get("toolCalls") or []:
                        tools[call.get("id", f"{identity}-tool")] = (call.get("function") or {}).get("name", "")
        if text_size > TEXT_LIMIT:
            return None
    return Conversation(tenant, conversation_id, tuple(Message(*m) for m in messages.values()), tuple(tools.values()))


def select(view, filters: Filters, stopped: threading.Event):
    """Hash-ranked percentage sample, capped after filtering; report every scan truncation."""
    selected = []
    scanned = eligible = skipped = 0
    lower = None
    deadline = time.monotonic() + 20
    truncated = False
    while True:
        rows = view.range(CONVERSATIONS, lo=lower, limit=128)
        if not rows:
            break
        for key, row in rows:
            if stopped.is_set():
                raise InterruptedError("Selection cancelled")
            if scanned >= SCAN_LIMIT or time.monotonic() >= deadline:
                truncated = True
                break
            scanned += 1
            if not _matches(row, filters, view):
                continue
            digest = hashlib.sha256(json.dumps([filters.sample_seed, *key]).encode()).digest()
            if int.from_bytes(digest[:8], "big") / 2**64 * 100 >= filters.sample_percent:
                continue
            conversation = snapshot(view, *key)
            if conversation is None:
                skipped += 1
                continue
            count = len(conversation.messages)
            if count < filters.min_messages or (filters.max_messages is not None and count > filters.max_messages):
                continue
            if not set(filters.tools).issubset(conversation.tools):
                continue
            eligible += 1
            # Keep only references; metric input is re-read immediately before evaluation.
            selected.append((digest, tuple(key), row.get("updated_at")))
            selected.sort()
            del selected[filters.max_conversations :]
        if truncated:
            break
        lower = keys.pack_key(*rows[-1][0]) + b"\x00"
    return [(key, revision) for _, key, revision in selected], {
        "scanned": scanned,
        "matched": eligible,
        "selected": len(selected),
        "skipped": skipped,
        "truncated": truncated,
        "capped": eligible > len(selected),
    }
