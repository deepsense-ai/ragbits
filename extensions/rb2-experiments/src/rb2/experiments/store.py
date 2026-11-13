"""The experiments' tables in the record database, and how they follow an erase.

- ``experiments`` — ``(id,)`` → the saved experiment. Replicated: every runtime that admits a new
  conversation must see the same definition.
- ``assignments`` — ``(tenant, user_id, experiment_id)`` → ``{variant, source, assigned_at}``: the
  variant a user was put in, kept so later conversations land in the same one. About a person, not a
  conversation: it survives a conversation erase and goes with the tenant.
- ``exposures`` — ``(tenant, conversation_id)`` → ``{experiment_id, variant, agent, user_id,
  assigned_at}``: the assignment attempted before conversation admission. It does not prove the
  conversation was admitted or pinned to that agent. Goes with the conversation.

Definitions can contain operator-authored text, segment criteria and member identifiers. Tenant
erasure removes assignments and exposures, but does not rewrite segments in global definitions.
"""

from __future__ import annotations

from rb2.db import ModuleHandle, Schema

#: The extension id — its database module id and the id its state is published under (ADR 0256).
EXTENSION_ID = "experiments"
MODULE = ModuleHandle(EXTENSION_ID)
EXPERIMENTS = MODULE.table("experiments", key=("id",))
ASSIGNMENTS = MODULE.table("assignments", key=("tenant", "user_id", "experiment_id"))
EXPOSURES = MODULE.table("exposures", key=("tenant", "conversation_id"))
SCHEMA = Schema(version=1, tables=[table.spec for table in (EXPERIMENTS, ASSIGNMENTS, EXPOSURES) if table.spec])

#: The most experiments one project keeps.
MAX_EXPERIMENTS = 100


def erase_conversation(txn, tenant, conversation_id):
    return {EXPOSURES.name: int(txn.delete(EXPOSURES, (tenant, conversation_id)))}


def erase_tenant(txn, tenant):
    return {
        ASSIGNMENTS.name: txn.delete_prefix(ASSIGNMENTS, tenant),
        EXPOSURES.name: txn.delete_prefix(EXPOSURES, tenant),
    }
