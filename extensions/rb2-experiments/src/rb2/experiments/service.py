"""Saving experiments and counting what they did — the console's side of the extension."""

from __future__ import annotations

import uuid

from rb2.ext.record import CONVERSATIONS

from .assign import now
from .model import CONTRACT, Experiment, ExperimentInput
from .store import ASSIGNMENTS, EXPERIMENTS, EXPOSURES, MAX_EXPERIMENTS, MODULE

#: The most assignment or exposure rows one summary reads before it says it stopped.
SUMMARY_SCAN_LIMIT = 200_000


class ExperimentError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


def readable(row) -> bool:
    return row is not None and row.get("status") != "deleted" and row.get("replay_removed_at") is None


class ExperimentService:
    def __init__(self, db, runtime) -> None:
        self.db, self.runtime = db, runtime

    def agents(self) -> list[str]:
        try:
            return list(self.runtime.adapters)
        except (AttributeError, RuntimeError):
            return []

    async def describe(self) -> dict:
        rows = await self.db.aread(lambda view: [row for _, row in view.prefix(EXPERIMENTS)])
        rows.sort(key=lambda row: row["created_at"], reverse=True)
        return {"contract": CONTRACT, "agents": self.agents(), "experiments": rows}

    def _validate(self, experiment: ExperimentInput) -> None:
        agents = set(self.agents())
        named = {experiment.agent, *(variant.agent for variant in experiment.variants)}
        if agents and (unknown := named - agents):
            raise ExperimentError(422, f"Unknown agents: {', '.join(sorted(unknown))}")

    async def save(self, body: ExperimentInput, experiment_id: str | None = None) -> dict:
        self._validate(body)
        fresh = experiment_id is None
        experiment_id = experiment_id or uuid.uuid4().hex
        at = now()

        def write(txn):
            previous = txn.get(EXPERIMENTS, (experiment_id,))
            if not fresh and previous is None:
                raise ExperimentError(404, "Experiment not found")
            if fresh and len(txn.range(EXPERIMENTS, limit=MAX_EXPERIMENTS)) >= MAX_EXPERIMENTS:
                raise ExperimentError(409, f"At most {MAX_EXPERIMENTS} experiments are supported")
            if body.status == "running":
                for key, row in txn.prefix(EXPERIMENTS):
                    if key[0] != experiment_id and row["status"] == "running" and row["agent"] == body.agent:
                        raise ExperimentError(409, f"Experiment {row['name']!r} is already running on {body.agent!r}")
            started = (previous or {}).get("started_at")
            if body.status == "running" and (previous or {}).get("status") != "running":
                started = at
            row = Experiment(
                **body.model_dump(),
                id=experiment_id,
                created_at=(previous or {}).get("created_at", at),
                updated_at=at,
                started_at=started,
            ).model_dump(mode="json")
            txn.put(EXPERIMENTS, (experiment_id,), row)
            return row

        return await self.db.awrite(write, MODULE.module_id)

    async def delete(self, experiment_id: str) -> dict:
        """Remove the experiment and everything recorded about it — its assignments and exposures.
        Stop an experiment instead to keep its results in Analytics."""

        def write(txn):
            if txn.get(EXPERIMENTS, (experiment_id,)) is None:
                raise ExperimentError(404, "Experiment not found")
            txn.delete(EXPERIMENTS, (experiment_id,))
            for table, at in ((ASSIGNMENTS, 2), (EXPOSURES, None)):
                for key, row in txn.prefix(table):
                    owner = key[at] if at is not None else row.get("experiment_id")
                    if owner == experiment_id:
                        txn.delete(table, key)
            return {"deleted": True}

        return await self.db.awrite(write, MODULE.module_id)

    async def summary(self, experiment_id: str) -> dict:
        def read(view):
            row = view.get(EXPERIMENTS, (experiment_id,))
            if row is None:
                raise ExperimentError(404, "Experiment not found")
            experiment = Experiment.model_validate(row)
            users = {variant.id: 0 for variant in experiment.variants}
            conversations = dict(users)
            stray = 0
            assigned = view.range(ASSIGNMENTS, limit=SUMMARY_SCAN_LIMIT)
            exposed = view.range(EXPOSURES, limit=SUMMARY_SCAN_LIMIT)
            for key, assignment in assigned:
                if key[2] == experiment_id and assignment.get("variant") in users:
                    users[assignment["variant"]] += 1
            for key, exposure in exposed:
                if exposure.get("experiment_id") != experiment_id or not readable(view.get(CONVERSATIONS, key)):
                    continue
                if exposure.get("variant") in conversations:
                    conversations[exposure["variant"]] += 1
                else:
                    stray += 1  # a variant removed since
            return {
                "experiment": row,
                "variants": [
                    {"id": v.id, "agent": v.agent, "users": users[v.id], "conversations": conversations[v.id]}
                    for v in experiment.variants
                ],
                "unassigned_conversations": stray,
                "truncated": SUMMARY_SCAN_LIMIT in (len(assigned), len(exposed)),
            }

        return await self.db.aread(read)
