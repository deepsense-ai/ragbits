"""Definitions, durable queue and conversation-scoped scores in the host record database."""

from rb2.db import ModuleHandle, Schema
from rb2.ext.record import CONVERSATIONS

from .model import TERMINAL
from .selection import readable

#: The extension id — its database module id and the id its state is published under (ADR 0256).
EXTENSION_ID = "evaluations"
MODULE = ModuleHandle(EXTENSION_ID)
DEFINITIONS = MODULE.table("definitions", key=("id",), replicate=False)
RUNS = MODULE.table("runs", key=("id",), replicate=False)
RESULTS = MODULE.table("results", key=("tenant", "conversation_id", "run_id"), replicate=False)
# Online definitions' latest scores (ADR 0271): `{definition, scores: [{metric_id, metric, value,
# passed, error}], scored_at, metric_versions, metric_scales, snapshot_at, definition_revision}` — the
# last four added by ADR 0287 (rows written before them lack them and read as unknown). Its key
# layout is read by other extensions' analytics (`rb2-experiments`), so it is a contract:
# (tenant, conversation_id, definition_id).
ONLINE = MODULE.table("online_scores", key=("tenant", "conversation_id", "definition_id"), replicate=False)
# Operator definitions and jobs belong to this host; replaying them on replicas would execute work twice.
SCHEMA = Schema(
    version=1, tables=[table.spec for table in (DEFINITIONS, RUNS, RESULTS, ONLINE) if table.spec is not None]
)


def erase_conversation(txn, tenant, conversation_id):
    return {
        RESULTS.name: txn.delete_prefix(RESULTS, tenant, conversation_id),
        ONLINE.name: txn.delete_prefix(ONLINE, tenant, conversation_id),
    }


def erase_tenant(txn, tenant):
    return {RESULTS.name: txn.delete_prefix(RESULTS, tenant), ONLINE.name: txn.delete_prefix(ONLINE, tenant)}


def finish(txn, run_id, status, finished_at, error=None):
    row = txn.get(RUNS, (run_id,))
    if row and row["status"] not in TERMINAL:
        row.update(status=status, finished_at=finished_at, error=error)
        txn.put(RUNS, (run_id,), row)
    return row


def record_result(txn, run_id, conversation, revision, scores, scored_at=None):
    run = txn.get(RUNS, (run_id,))
    if run is None or run["status"] != "running":
        return
    key = (conversation.tenant_id, conversation.conversation_id)
    row = txn.get(CONVERSATIONS, key)
    # Erasure and retention win even when a metric was already awaiting an external judge.
    if readable(row) and row.get("updated_at") == revision:
        txn.put(RESULTS, (*key, run_id), {"source_updated_at": revision, "scores": scores, "scored_at": scored_at})
    else:
        run["skipped"] += 1
    run["processed"] += 1
    txn.put(RUNS, (run_id,), run)
