"""``ragbits history reprice``: stamp ``llm_calls`` rows with the cost the store would give them today.

A call is priced once, when its row is written (ADR 0124); readers only sum. Two kinds of row are
therefore behind: those written before the stamp existed, which carry no ``cost_usd`` at all, and
those stamped unpriced because the registry did not list their model at the time. Both are what
this command visits by default — a priced row is left as it was, since re-pricing a figure already
reported is exactly what write-time pricing exists to prevent. ``all_rows`` re-stamps every row
from the registry of today, for the operator who has corrected a price and means it to apply
backwards: an explicit, logged decision, never a side effect of a read.

Rows are stamped one conversation at a time, in that conversation's own write transaction, so the
change reaches the aggregate the way any other change to the conversation does (ADR 0033).
The initial scan selects conversations only; the write transaction rereads the surviving calls
and their current stamps, so an intervening erase or correction cannot be undone (ADR 0041).
"""

from __future__ import annotations

from dataclasses import dataclass

from rb2.db import Context, Database

from .pricing import price_calls
from .tables import CORE, LLM_CALLS


@dataclass(frozen=True)
class RepriceReport:
    """What one pass did: rows it looked at, rows it stamped with a cost, rows it left unpriced."""

    visited: int
    stamped: int
    unpriced: int


def reprice(db: Database, tenant_id: str, *, all_rows: bool = False) -> RepriceReport:
    """Stamp the tenant's ``llm_calls`` rows that carry no cost — or every row, with ``all_rows``."""
    with db.read() as view:
        conversations = {
            key[1] for key, row in view.prefix(LLM_CALLS, tenant_id) if all_rows or row.get("cost_usd") is None
        }
    visited = stamped = 0
    for conversation_id in sorted(conversations):
        with db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            rows = [
                (key, row)
                for key, row in txn.prefix(LLM_CALLS, tenant_id, conversation_id)
                if all_rows or row.get("cost_usd") is None
            ]
            stamps = price_calls([row for _, row in rows])
            for (key, row), (cost_usd, price_ref) in zip(rows, stamps, strict=True):
                txn.put(LLM_CALLS, key, {**row, "cost_usd": cost_usd, "price_ref": price_ref})
                visited += 1
                stamped += cost_usd is not None
    return RepriceReport(visited=visited, stamped=stamped, unpriced=visited - stamped)
