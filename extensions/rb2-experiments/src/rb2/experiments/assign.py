"""Which variant a user is in, and the agent-assignment contributor that acts on it (ADR 0268/0269).

**Enrolment is decided live, the variant is remembered.** Each first contact re-reads the running
experiment and re-checks the segment, so removing someone from a segment or stopping the experiment
takes effect on their next new conversation. The variant itself is drawn once — from a stable hash
of experiment, tenant and user, against the weights at that moment — and stored, so a later weight
change moves only users who were never drawn, never someone mid-experiment. A pinned member always
gets the pinned variant.

Only people are enrolled: an anonymous principal and a service account keep the requested agent.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone

from rb2.ext import AgentRequest

from .model import Experiment
from .store import ASSIGNMENTS, EXPERIMENTS, EXPOSURES, MODULE

logger = logging.getLogger("serve")

#: The directory table a user-property criterion is read from (``rb2-auth``'s accounts).
USERS_TABLE = "auth/users"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def bucket(*parts: str) -> float:
    """A stable number in ``[0, 1)`` for these parts."""
    digest = hashlib.sha256(json.dumps(parts).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _property(account: dict, path: str) -> tuple[bool, object]:
    value: object = account
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return False, None
        value = value[part]
    return True, value


def _same(a: object, b: object) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def enrolment(experiment: Experiment, tenant: str, user_id: str, roles, account: dict | None) -> str | None:
    """How this user is enrolled — ``"pinned"``, ``"listed"`` or ``"segment"`` — or ``None``."""
    segment = experiment.segment
    if user_id in segment.members:
        return "pinned"
    if user_id in segment.users:
        return "listed"
    if segment.users and not segment.has_criteria:
        return None
    if segment.roles and not set(segment.roles) & set(roles or ()):
        return None
    if segment.user_properties:
        if account is None:
            return None
        for path, wanted in segment.user_properties.items():
            found, actual = _property(account, path)
            if not found or not _same(actual, wanted):
                return None
    if bucket(experiment.id, "traffic", tenant, user_id) * 100 >= segment.traffic_percent:
        return None
    return "segment"


def draw(experiment: Experiment, tenant: str, user_id: str) -> str:
    """The variant a newly enrolled user gets, by weight."""
    total = sum(v.weight for v in experiment.variants)
    point = bucket(experiment.id, "variant", tenant, user_id) * total
    for variant in experiment.variants:
        point -= variant.weight
        if point < 0 and variant.weight > 0:
            return variant.id
    return next(v.id for v in reversed(experiment.variants) if v.weight > 0)


def running_for(view, agent: str) -> Experiment | None:
    """The running experiment on this base agent (at most one is allowed to run)."""
    for _, row in view.prefix(EXPERIMENTS):
        if row.get("status") == "running" and row.get("agent") == agent:
            return Experiment.model_validate(row)
    return None


class ExperimentAssignment:
    """The ``agent_assignment`` policy part: pin an enrolled user's new conversation to their
    variant's agent and record the exposure."""

    async def assign(self, db, request: AgentRequest) -> str | None:
        principal = request.principal
        if principal.anonymous or principal.is_service_account or not principal.user_id:
            return None
        tenant, user_id = request.tenant_id, principal.user_id

        def read(view):
            experiment = running_for(view, request.requested)
            if experiment is None:
                return None, None, None
            # Without an account directory a property criterion matches nobody (`enrolment`).
            wanted = experiment.segment.user_properties and USERS_TABLE in db.specs
            account = (view.get(USERS_TABLE, (user_id,)) or {}) if wanted else None
            stored = view.get(ASSIGNMENTS, (tenant, user_id, experiment.id))
            return experiment, account, stored

        experiment, account, stored = await db.aread(read)
        if experiment is None:
            return None
        source = enrolment(experiment, tenant, user_id, principal.roles, account)
        if source is None:
            return None
        if source == "pinned":
            variant_id = experiment.segment.members[user_id]
        elif stored and experiment.variant(stored.get("variant", "")) is not None:
            variant_id, source = stored["variant"], stored.get("source", source)
        else:
            variant_id = draw(experiment, tenant, user_id)
        variant = experiment.variant(variant_id)
        if variant is None or variant.agent not in request.agents:
            logger.warning("experiment %s variant %s names an unregistered agent", experiment.id, variant_id)
            return None
        at = now()

        def write(txn):
            # Re-read inside the write: a stop that landed after the read wins.
            current = txn.get(EXPERIMENTS, (experiment.id,))
            if current is None or current.get("status") != "running":
                return False
            previous = txn.get(ASSIGNMENTS, (tenant, user_id, experiment.id))
            if previous is None or previous.get("variant") != variant_id:
                txn.put(
                    ASSIGNMENTS,
                    (tenant, user_id, experiment.id),
                    {"variant": variant_id, "source": source, "assigned_at": at},
                )
            txn.put(
                EXPOSURES,
                (tenant, request.conversation_id),
                {
                    "experiment_id": experiment.id,
                    "variant": variant_id,
                    "agent": variant.agent,
                    "user_id": user_id,
                    "assigned_at": at,
                },
            )
            return True

        if not await db.awrite(write, MODULE.module_id):
            return None
        return variant.agent
