"""Measure the snapshot-memory round-trip cost of the two snapshot-shaped adapters (issue #34).

Both the OpenAI Agents and Pydantic AI adapters persist agent memory as one blob holding the FULL
conversation history, re-encoded whole after every turn and re-parsed whole before the next one
(see the NOTE in ``rb2-adapters-openai/.../adapter.py``). This harness quantifies that
trade-off without any network or SDK agent run: it builds synthetic native histories of increasing
turn counts in each SDK's exact wire shape and times the exact serialization calls the adapters
use —

- OpenAI Agents:  ``json.dumps(items).encode()``  /  ``json.loads(blob)``
- Pydantic AI:    ``ModelMessagesTypeAdapter.dump_json(msgs)``  /  ``...validate_json(blob)``

With ``--db`` it also times the storage leg (``RecordBlobStore.put``/``get``) so the full
per-turn memory overhead (encode + write, read + decode) is visible. Run:

    uv run python benchmarks/memory_snapshot_bench.py [--turns 10,50,100,250,500,1000] [--db]

A "turn" is one user message + one assistant reply, with a tool call + tool result on every third
turn — roughly the weather-demo conversation shape. Reported times are medians of --repeat runs.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time

from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

USER_TEXT = "Could you check the weather for my trip and compare it with what you said before? " * 2
ASSISTANT_TEXT = (
    "Here is what I found for your destination: conditions look stable through the week, with "
    "daytime temperatures around 18-21C and a light north-westerly breeze. Compared to the "
    "earlier forecast the rain risk dropped noticeably, so outdoor plans should be safe. "
) * 3
TOOL_ARGS = json.dumps({"city": "Warsaw", "units": "metric", "days": 5})
TOOL_RESULT = json.dumps({"daily": [{"t_max": 21, "t_min": 12, "rain_mm": 0.4, "wind_kmh": 14}] * 5})


def openai_history(turns: int) -> list[dict]:
    """Input-item dicts in the Responses-API shape ``result.to_input_list()`` produces."""
    items: list[dict] = []
    for i in range(turns):
        items.append({"role": "user", "content": f"[turn {i}] {USER_TEXT}"})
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


def pydantic_history(turns: int) -> list:
    """``ModelMessage`` objects as ``result.all_messages()`` would accumulate them."""
    msgs: list = []
    for i in range(turns):
        msgs.append(ModelRequest(parts=[UserPromptPart(content=f"[turn {i}] {USER_TEXT}")]))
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


def _median_ms(fn, repeat: int) -> float:
    samples = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000)
    return statistics.median(samples)


def measure_sdk(name: str, build, encode, decode, turn_counts: list[int], repeat: int) -> list[dict]:
    rows = []
    for n in turn_counts:
        history = build(n)
        blob = encode(history)
        rows.append(
            {
                "sdk": name,
                "turns": n,
                "bytes": len(blob),
                "encode_ms": _median_ms(lambda: encode(history), repeat),
                "decode_ms": _median_ms(lambda: decode(blob), repeat),
            }
        )
    return rows


def measure_db(rows: list[dict], build_blob, repeat: int) -> None:
    """Time the storage leg for each row's turn count: content-addressed put of a fresh payload
    (salted per repetition — a repeated identical put would dedupe into a no-op) and get."""
    from rb2.history.blobs import RecordBlobStore
    from rb2.history.db import open_database
    from rb2.history.tables import BLOBS, CORE

    db = open_database()
    tenant = "bench-memory-snapshot"
    blobs = RecordBlobStore(db)
    for row in rows:
        payload = build_blob(row["turns"])
        put_samples, get_samples = [], []
        for r in range(repeat):
            salted = payload + f" /*{r}*/".encode()
            t0 = time.perf_counter()
            ref = blobs.put(salted, "application/json", tenant_id=tenant)  # commits durably
            put_samples.append((time.perf_counter() - t0) * 1000)
            t0 = time.perf_counter()
            blobs.get(ref, tenant_id=tenant)
            get_samples.append((time.perf_counter() - t0) * 1000)
        row["put_ms"] = statistics.median(put_samples)
        row["get_ms"] = statistics.median(get_samples)
    with db.write_sync(CORE.module_id) as txn:
        txn.delete_prefix(BLOBS, tenant)


def print_report(rows: list[dict], with_db: bool) -> None:
    db_cols = " | put ms | get ms" if with_db else ""
    print(f"\nsdk           | turns |   KB   | encode ms | decode ms{db_cols}")
    print("-" * (58 + (18 if with_db else 0)))
    for r in rows:
        db_vals = f" | {r['put_ms']:6.1f} | {r['get_ms']:6.1f}" if with_db else ""
        print(
            f"{r['sdk']:<13} | {r['turns']:>5} | {r['bytes'] / 1024:>6.0f} "
            f"| {r['encode_ms']:>9.2f} | {r['decode_ms']:>9.2f}{db_vals}"
        )
    # The per-turn numbers above are the cost AT depth n; a whole session pays them at every
    # depth 1..n, so the session total grows quadratically. Integrate to make that visible.
    print("\ncumulative over a whole session (sum of per-turn round-trips at depth 1..n):")
    for sdk in dict.fromkeys(r["sdk"] for r in rows):
        sdk_rows = sorted((r for r in rows if r["sdk"] == sdk), key=lambda r: r["turns"])
        deepest = sdk_rows[-1]
        per_turn = (deepest["encode_ms"] + deepest["decode_ms"]) / deepest["turns"]  # ~linear slope
        n = deepest["turns"]
        total_ms = per_turn * n * (n + 1) / 2
        total_mb = (deepest["bytes"] / deepest["turns"]) * n * (n + 1) / 2 / 1024 / 1024
        print(
            f"  {sdk:<13} {n} turns -> ~{total_ms / 1000:.1f}s total CPU on (de)serialization, "
            f"~{total_mb:.0f} MB written to the blob store"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--turns", default="10,50,100,250,500,1000", help="comma-separated turn counts")
    parser.add_argument("--repeat", type=int, default=5, help="samples per measurement (median reported)")
    parser.add_argument("--db", action="store_true", help="also time RecordBlobStore put/get per payload")
    args = parser.parse_args()
    turn_counts = [int(t) for t in args.turns.split(",")]

    rows = measure_sdk(
        "openai_agents",
        openai_history,
        lambda h: json.dumps(h).encode(),
        json.loads,
        turn_counts,
        args.repeat,
    )
    rows += measure_sdk(
        "pydantic_ai",
        pydantic_history,
        ModelMessagesTypeAdapter.dump_json,
        ModelMessagesTypeAdapter.validate_json,
        turn_counts,
        args.repeat,
    )
    if args.db:
        measure_db(
            [r for r in rows if r["sdk"] == "openai_agents"],
            lambda n: json.dumps(openai_history(n)).encode(),
            args.repeat,
        )
        measure_db(
            [r for r in rows if r["sdk"] == "pydantic_ai"],
            lambda n: bytes(ModelMessagesTypeAdapter.dump_json(pydantic_history(n))),
            args.repeat,
        )
    print_report(rows, with_db=args.db)


if __name__ == "__main__":
    main()
