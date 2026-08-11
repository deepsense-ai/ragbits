"""Snapshot vs journal: what each persistence shape actually writes and reads (@nb/adr/0006).

The snapshot path rewrites the FULL history blob every turn; the journal appends only the turn's
delta (plus a full checkpoint every K turns — compaction, divergence, migration). This bench
builds the same synthetic conversations as ``memory_snapshot_bench`` (its content constants are
imported so the two benches stay comparable) and reports, per depth:

- cumulative bytes WRITTEN over the whole session (the quadratic-vs-linear story),
- resident bytes on disk (honesty: the journal keeps superseded rows until retention runs,
  the snapshot deletes them per turn),
- with ``--db``: the read leg — journal ``materialize`` (scan + parse + concat + re-encode)
  vs snapshot blob get + decode, over real Postgres rows.

Run:  uv run python benchmarks/memory_journal_bench.py [--turns ...] [--checkpoint-every K] [--db]
"""

from __future__ import annotations

import argparse
import json
import statistics
import time

from memory_snapshot_bench import ASSISTANT_TEXT, TOOL_ARGS, TOOL_RESULT, USER_TEXT
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)


def openai_turn_chunk(i: int) -> list[dict]:
    items: list[dict] = [{"role": "user", "content": f"[turn {i}] {USER_TEXT}"}]
    if i % 3 == 0:
        items.append(
            {
                "id": f"fc_{i:08d}",
                "type": "function_call",
                "call_id": f"call_{i:08d}",
                "name": "get_weather",
                "arguments": TOOL_ARGS,
                "status": "completed",
            }
        )
        items.append({"type": "function_call_output", "call_id": f"call_{i:08d}", "output": TOOL_RESULT})
    items.append(
        {
            "id": f"msg_{i:08d}",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": f"[turn {i}] {ASSISTANT_TEXT}", "annotations": []}],
        }
    )
    return items


def pydantic_turn_chunk(i: int) -> list:
    msgs: list = [ModelRequest(parts=[UserPromptPart(content=f"[turn {i}] {USER_TEXT}")])]
    if i % 3 == 0:
        msgs.append(
            ModelResponse(
                parts=[ToolCallPart(tool_name="get_weather", args=TOOL_ARGS, tool_call_id=f"call_{i:08d}")],
                model_name="bench-model",
            )
        )
        msgs.append(
            ModelRequest(
                parts=[ToolReturnPart(tool_name="get_weather", content=TOOL_RESULT, tool_call_id=f"call_{i:08d}")]
            )
        )
    msgs.append(ModelResponse(parts=[TextPart(content=f"[turn {i}] {ASSISTANT_TEXT}")], model_name="bench-model"))
    return msgs


SDKS = {
    "openai_agents": (
        openai_turn_chunk,
        lambda chunk: json.dumps(chunk).encode(),
        lambda full: json.dumps(full).encode(),
    ),
    "pydantic_ai": (
        pydantic_turn_chunk,
        lambda chunk: bytes(ModelMessagesTypeAdapter.dump_json(chunk)),
        lambda full: bytes(ModelMessagesTypeAdapter.dump_json(full)),
    ),
}


def simulate(sdk: str, turns: int, checkpoint_every: int) -> dict:
    """Both persistence shapes over one synthetic conversation, counting every byte written."""
    turn_chunk, encode_chunk, encode_full = SDKS[sdk]
    full: list = []
    snapshot_written = 0
    journal_written = 0
    journal_resident = 0
    checkpoints = 0
    delta_payloads: list[bytes] = []  # what the journal actually stores (for the --db leg)
    for i in range(turns):
        chunk = turn_chunk(i)
        full.extend(chunk)
        full_blob = encode_full(full)
        snapshot_written += len(full_blob)  # snapshot: rewrite everything, every turn
        if checkpoint_every and i > 0 and i % checkpoint_every == 0:
            payload = full_blob  # checkpoint = full history (compaction/divergence stand-in)
            checkpoints += 1
        else:
            payload = encode_chunk(chunk)
        journal_written += len(payload)
        journal_resident += len(payload)
        delta_payloads.append(payload)
    return {
        "sdk": sdk,
        "turns": turns,
        "snapshot_written": snapshot_written,
        "snapshot_resident": len(full_blob),
        "journal_written": journal_written,
        "journal_resident": journal_resident,
        "checkpoints": checkpoints,
        "payloads": delta_payloads,
        "full_blob": full_blob,
    }


def _median_ms(fn, repeat: int) -> float:
    samples = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000)
    return statistics.median(samples)


def _file_bytes(db) -> int:
    """The database file's size — deltas around a write loop approximate that loop's on-disk
    bill (redb grows the file in pages and recycles free ones, so this is coarser than the old
    Postgres WAL-LSN delta, but comparable between the two write shapes)."""
    return db.path.stat().st_size


def measure_db(rows: list[dict], checkpoint_every: int, repeat: int) -> None:
    """The storage legs. Read: journal materialize vs one whole-blob get+decode. Write: per-turn
    journal append (delta, one durable commit per turn — like the real turn transaction) vs the
    retired snapshot discipline (write the FULL state as a new blob, delete the superseded
    generation, one commit per turn — reproduced here inline since the serve layer no longer has
    that path). Around each write loop, the database-file growth is the shape's on-disk bill.
    """
    from rb2.history.blobs import RedbBlobStore
    from rb2.history.db import open_database
    from rb2.history.memory_journal import MemoryJournalStore
    from rb2.history.tables import BLOBS, CORE, MEMORY_JOURNAL

    db = open_database()
    tenant = "bench-memory-journal"
    journal = MemoryJournalStore(db)
    blobs = RedbBlobStore(db)
    for row in rows:
        conversation = f"bench-{row['sdk']}-{row['turns']}"

        # -- journal write leg: append the turn's delta, commit per turn --------------------
        samples = []
        size_before = _file_bytes(db)
        for i, payload in enumerate(row["payloads"]):
            t0 = time.perf_counter()
            if checkpoint_every and i > 0 and i % checkpoint_every == 0:
                journal.append_checkpoint(tenant, conversation, payload)  # its own durable txn
            else:
                journal.append_entry(tenant, conversation, payload)
            samples.append((time.perf_counter() - t0) * 1000)
        row["journal_write_ms"] = statistics.median(samples)
        row["journal_wal"] = _file_bytes(db) - size_before

        # -- snapshot write leg: rewrite the full state, drop the old generation ------------
        turn_chunk, _, encode_full = SDKS[row["sdk"]]
        full: list = []
        samples = []
        old_ref: str | None = None
        size_before = _file_bytes(db)
        for i in range(row["turns"]):
            full.extend(turn_chunk(i))
            full_blob = encode_full(full)
            t0 = time.perf_counter()
            ref = blobs.put(full_blob, "application/json", tenant_id=tenant)
            if old_ref and old_ref != ref:
                with db.write_sync(CORE.module_id) as txn:
                    txn.delete(BLOBS, (tenant, old_ref))
            samples.append((time.perf_counter() - t0) * 1000)
            old_ref = ref
        row["snapshot_write_ms"] = statistics.median(samples)
        row["snapshot_wal"] = _file_bytes(db) - size_before

        # -- read leg ------------------------------------------------------------------------
        row["materialize_ms"] = _median_ms(lambda: journal.materialize(tenant, conversation), repeat)
        row["blob_get_ms"] = _median_ms(lambda: json.loads(blobs.get(old_ref, tenant_id=tenant)[0]), repeat)
    with db.write_sync(CORE.module_id) as txn:
        txn.delete_prefix(MEMORY_JOURNAL, tenant)
        txn.delete_prefix(BLOBS, tenant)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--turns", default="10,50,100,250,500,1000")
    parser.add_argument("--checkpoint-every", type=int, default=0, help="0 = never (pure append)")
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--db", action="store_true", help="also time the storage legs over the embedded database")
    args = parser.parse_args()
    turn_counts = [int(t) for t in args.turns.split(",")]

    rows = [simulate(sdk, n, args.checkpoint_every) for sdk in SDKS for n in turn_counts]
    if args.db:
        measure_db(rows, args.checkpoint_every, args.repeat)

    db_cols = " | wr snap | wr jrnl | disk snap | disk jrnl | rd jrnl | rd snap" if args.db else ""
    print(f"\ncheckpoint_every={args.checkpoint_every or 'never'}   (wr = median ms/turn, rd = median ms)")
    print(f"sdk           | turns | written snap | written jrnl | resident snap | resident jrnl | ckpts{db_cols}")
    print("-" * (95 + (65 if args.db else 0)))
    for r in rows:
        db_vals = (
            f" | {r['snapshot_write_ms']:5.1f}ms | {r['journal_write_ms']:5.1f}ms "
            f"| {r['snapshot_wal'] / 1048576:>6.1f}MB | {r['journal_wal'] / 1048576:>6.1f}MB "
            f"| {r['materialize_ms']:5.1f}ms | {r['blob_get_ms']:5.1f}ms"
            if args.db
            else ""
        )
        print(
            f"{r['sdk']:<13} | {r['turns']:>5} | {r['snapshot_written'] / 1048576:>9.1f} MB "
            f"| {r['journal_written'] / 1048576:>9.1f} MB | {r['snapshot_resident'] / 1024:>10.0f} KB "
            f"| {r['journal_resident'] / 1024:>10.0f} KB | {r['checkpoints']:>5}{db_vals}"
        )


if __name__ == "__main__":
    main()
