"""A Pi session file as ragbits agent memory: the journal holds the entries, a turn runs on a copy.

A Pi session is a JSONL file: a ``session`` header line, then entries — messages, model and
thinking-level changes, compactions — each with an ``id`` and a ``parentId``. Pi only ever appends
to it (a compaction is an appended entry, a branch is an entry whose parent is not the last one),
which is exactly the journal's shape (ADR 0015). So the adapter is ``JOURNALLED`` (ADR 0249):

- the conversation's memory is the JSON array of the session's lines, header first;
- before a turn, :func:`write_session` materialises that array as a real session file — the
  *working copy* — and Pi runs on it with ``--session <path>``;
- after the turn, :func:`read_session` reads the file back and :func:`turn_outcome` cuts what Pi
  appended into one journal entry.

The working copy is never read as memory on its own: a file left over from an earlier turn, an
erased conversation or another process is overwritten (or deleted, for a new conversation) before Pi
sees it. That is what keeps the journal the conversation's only memory source, and what makes a
conversation resume on a restarted server, another machine, or after the scratch directory was
wiped.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from rb2.core.adapter import AdapterCut, MemoryOutcome, MemoryStamp, NoMemory, NoMemoryReason, Rewritten

logger = logging.getLogger("serve")

Entries = list[dict[str, Any]]


def load_entries(memory: bytes | None) -> Entries:
    """The stored memory as session lines; ``[]`` for a fresh conversation."""
    if not memory:
        return []
    entries = json.loads(memory)
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def session_id(entries: Entries) -> str | None:
    """The Pi session id, read off the header line."""
    if entries and entries[0].get("type") == "session":
        return entries[0].get("id")
    return None


def write_session(path: Path, entries: Entries, cwd: str | os.PathLike[str]) -> None:
    """Materialise ``entries`` as the session file Pi will run on, or clear the way for a new one.

    The header's ``cwd`` is rewritten to the directory this turn's Pi runs in: Pi opens a session in
    the directory its header names, so a header left pointing at an earlier turn's scratch directory
    would put the tools somewhere that no longer exists. Only the copy is rewritten — the journal
    keeps the header as it was first written, and :func:`turn_outcome` never compares it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if not entries:
        # A new conversation: Pi creates the file (and the session id) at this path. A file still
        # here is stale — never let Pi resume from something the journal does not hold.
        path.unlink(missing_ok=True)
        return
    header = {**entries[0], "cwd": str(Path(cwd).resolve())} if entries[0].get("type") == "session" else entries[0]
    lines = [header, *entries[1:]]
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in lines), encoding="utf-8")
    tmp.replace(path)


def read_session(path: Path) -> Entries:
    """The session file's lines; ``[]`` when Pi never wrote it (it writes on the first message)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    entries: Entries = []
    for line in text.split("\n"):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            # Pi appends a line per entry; only a torn last line (a crash mid-write) can fail to parse.
            logger.warning("skipping an unparseable line in Pi session %s", path)
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _same_entries(prior: Entries, current: Entries) -> bool:
    """Whether ``current`` still begins with ``prior`` — compared by entry id, header excluded."""
    if len(current) < len(prior):
        return False
    return all(a.get("id") == b.get("id") for a, b in zip(prior[1:], current[1 : len(prior)]))


def turn_outcome(prior: Entries, current: Entries, stamp: MemoryStamp) -> MemoryOutcome:
    """The journal write for a turn that left the working copy at ``current``.

    Pi only appends, so the normal answer is an :class:`~rb2.core.adapter.AdapterCut` whose one
    entry is the appended lines. ``full`` keeps the *stored* header (not the copy's rewritten
    ``cwd``) so the head-race checkpoint is the same history the entries describe. Should the copy
    ever stop beginning with what was loaded — a Pi that rewrote its file — the whole copy is written
    as a checkpoint instead, which is correct for any producer.
    """
    if not current:
        return NoMemory(reason=NoMemoryReason.NOTHING_RAN) if not prior else _cut(prior, [], stamp)
    if not prior:
        return _cut([], current, stamp)
    if _same_entries(prior, current):
        return _cut(prior, current[len(prior) :], stamp)
    logger.warning("Pi session no longer begins with the stored entries — writing a checkpoint")
    return Rewritten(full=json.dumps(current).encode(), stamp=stamp)


def _cut(prior: Entries, delta: Entries, stamp: MemoryStamp) -> AdapterCut:
    full = [*prior, *delta]
    return AdapterCut(full=json.dumps(full).encode(), entries=(json.dumps(delta).encode(),), stamp=stamp)


def interrupted_entries(prior: Entries, current: Entries) -> Entries:
    """What a cancelled turn keeps: the loaded entries plus this turn's lines up to its user message.

    ADR 0013: a cancelled turn never stores its reply, but the user's message was delivered and
    replays, so the next turn must see it. Everything Pi appended before that message — a model or
    thinking-level change, the header of a new session — rides along, because the message's
    ``parentId`` chain runs through it. Nothing after it does: not the partial reply, not a tool call
    that completed before the stop.
    """
    if prior and not _same_entries(prior, current):
        return prior
    start = len(prior)
    for index in range(start, len(current)):
        entry = current[index]
        message = entry.get("message") if entry.get("type") == "message" else None
        if isinstance(message, dict) and message.get("role") == "user":
            return [*prior, *current[start : index + 1]]
    return prior
