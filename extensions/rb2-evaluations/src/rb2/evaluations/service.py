"""A bounded durable queue, driven only during the host's extension lifespan."""

from __future__ import annotations

import asyncio
import math
import re
import threading
import uuid
from datetime import datetime, timezone

from rb2.ext.record import CONVERSATIONS

from .model import CONTRACT, TERMINAL, Definition, Metric, MetricError, Score
from .online import OnlineScorer
from .selection import readable, select, snapshot
from .store import DEFINITIONS, MODULE, ONLINE, RESULTS, RUNS, finish, record_result

#: Built-in measurements: id -> (title, scale_min, scale_max). Every one is version "1".
BUILTINS = {
    "message_count": ("Message count", 0.0, None),
    "tool_call_count": ("Tool call count", 0.0, None),
    "assistant_contains": ("Assistant contains text (0 or 1)", 0.0, 1.0),
}
INSIGHTS_CONTRACT = "ragbits.insights.v1"
OUT_OF_SCALE = "Metric returned a value outside its scale"


def now():
    return datetime.now(timezone.utc).isoformat()


class EvaluationError(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status, self.detail = status, detail


class EvaluationService:
    def __init__(self, db, metrics=(), *, concurrency=2, max_queued=20, metric_timeout=60):
        if (
            not 1 <= concurrency <= 8
            or not 1 <= max_queued <= 100
            or not math.isfinite(metric_timeout)
            or metric_timeout <= 0
        ):
            raise ValueError("Invalid evaluation queue limits")
        self.metrics = {}
        for metric in metrics:
            if not isinstance(metric, Metric) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", metric.id):
                raise ValueError("Invalid metric registration")
            if metric.id in BUILTINS or metric.id in self.metrics or not callable(metric.measure):
                raise ValueError("Metric ids must be unique and measurements callable")
            if not metric.version or len(metric.version) > 128:
                raise ValueError("Metric version must be 1-128 characters")
            low, high = metric.scale_min, metric.scale_max
            if any(b is not None and not math.isfinite(b) for b in (low, high)) or (
                low is not None and high is not None and high < low
            ):
                raise ValueError("Metric scale must be finite with minimum at most maximum")
            if metric.judge is not None and metric.judge.budget > metric_timeout:
                raise ValueError(f"Judge {metric.id} may take longer than metric_timeout ({metric_timeout:g} s)")
            self.metrics[metric.id] = metric
        self.db, self.concurrency, self.max_queued, self.metric_timeout = db, concurrency, max_queued, metric_timeout
        self.accepting = False
        self.workers = []
        self.active = {}
        self.callbacks = set()
        self.wake = asyncio.Event()
        self.online = OnlineScorer(self)

    def version_of(self, metric_id):
        return self.metrics[metric_id].version if metric_id in self.metrics else "1"

    def scale_of(self, metric_id):
        """``[scale_min, scale_max]`` of a registered or built-in metric (either may be ``None``)."""
        if metric_id in BUILTINS:
            return list(BUILTINS[metric_id][1:])
        metric = self.metrics.get(metric_id)
        return [metric.scale_min, metric.scale_max] if metric else [None, None]

    async def write(self, body):
        return await self.db.awrite(body, MODULE.module_id)

    def catalogue(self):
        """Every selectable metric with its version, scale and — for a judge — read-only configuration."""
        metrics = [
            {"id": key, "title": title, "version": "1", "kind": "builtin", "scale_min": low, "scale_max": high}
            for key, (title, low, high) in BUILTINS.items()
        ]
        for m in self.metrics.values():
            entry = {
                "id": m.id,
                "title": m.title,
                "version": m.version,
                "kind": "llm_judge" if m.judge is not None else "custom",
                "scale_min": m.scale_min,
                "scale_max": m.scale_max,
                "description": m.description,
            }
            if m.judge is not None:
                entry["judge"] = m.judge.describe()
            metrics.append(entry)
        return metrics

    async def describe(self):
        catalogue = self.catalogue()
        return {
            "contract": CONTRACT,
            "metrics": catalogue,
            "limits": {
                "concurrency": self.concurrency,
                "max_queued": self.max_queued,
                "metric_timeout": self.metric_timeout,
            },
            "online": self.online.coverage(),
            "insights": await self.readiness(catalogue),
        }

    async def readiness(self, catalogue=None):
        """The ``ragbits.insights.v1`` readiness block (contract §4): configured, has data, or neither."""
        catalogue = catalogue if catalogue is not None else self.catalogue()

        def read(view):
            definitions = [row for _, row in view.prefix(DEFINITIONS)]
            scored = bool(view.range(RESULTS, limit=1)) or bool(view.range(ONLINE, limit=1))
            return definitions, scored

        definitions, scored = await self.db.aread(read)
        checks = []
        for metric in catalogue:
            detail = (metric.get("judge") or {}).get("detail")
            check = {"id": f"metric.{metric['id']}", "label": metric["title"], "ok": detail is None}
            if detail is not None:
                check["detail"] = detail
            checks.append(check)
        usable = sum(check["ok"] for check in checks)
        online = sum(1 for row in definitions if row.get("online"))
        if not definitions:
            state, summary = "unconfigured", f"{usable} metrics available, no evaluation saved"
            action = {"label": "Create an evaluation", "route": "evaluations", "permission": "admin:evaluations:manage"}
        elif not scored:
            state, summary = "no_data", f"{len(definitions)} evaluations saved ({online} online), no scores yet"
            action = {"label": "Queue a run", "route": "evaluations", "permission": "admin:evaluations:run"}
        else:
            state, summary = "ready", f"{len(definitions)} evaluations ({online} online), {usable} metrics available"
            action = None
        return {
            "contract": INSIGHTS_CONTRACT,
            "state": state,
            "summary": summary,
            "checks": checks,
            "next_action": action,
        }

    def score(self, spec, value):
        """A finished measurement as a stored score: finite, inside its scale, judged against bounds."""
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
            raise ValueError("Metric must return a finite number")
        low, high = self.scale_of(spec.metric)
        if (low is not None and value < low) or (high is not None and value > high):
            raise MetricError(OUT_OF_SCALE)
        passed = (
            None
            if spec.minimum is None and spec.maximum is None
            else (spec.minimum is None or value >= spec.minimum) and (spec.maximum is None or value <= spec.maximum)
        )
        return Score(metric_id=spec.id, value=value, passed=passed).model_dump(mode="json")

    @staticmethod
    def failure(spec, exc):
        """A failed measurement: ``value=None`` and a bounded description — never judge text."""
        error = str(exc)[:200] if isinstance(exc, MetricError) else f"Metric raised {type(exc).__name__}"
        return Score(metric_id=spec.id, error=error).model_dump(mode="json")

    def validate(self, definition):
        if definition.filters.user_properties and "auth/users" not in self.db.specs:
            raise EvaluationError(422, "User-property filters require the account directory")
        unknown = {m.metric for m in definition.metrics} - (BUILTINS.keys() | self.metrics.keys())
        if unknown:
            raise EvaluationError(422, "Definition uses an unregistered metric")

    async def definitions(self):
        return await self.db.aread(lambda v: [row for _, row in v.prefix(DEFINITIONS)])

    async def save(self, definition: Definition, definition_id=None):
        self.validate(definition)
        fresh = definition_id is None
        definition_id = definition_id or uuid.uuid4().hex
        row = {"id": definition_id, **definition.model_dump(mode="json"), "updated_at": now()}

        def write(txn):
            if not fresh and txn.get(DEFINITIONS, (definition_id,)) is None:
                raise EvaluationError(404, "Evaluation definition not found")
            if fresh and len(txn.range(DEFINITIONS, limit=100)) >= 100:
                raise EvaluationError(409, "At most 100 evaluation definitions are supported")
            txn.put(DEFINITIONS, (definition_id,), row)
            return row

        return await self.write(write)

    async def submit(self, definition_id):
        if not self.accepting:
            raise EvaluationError(503, "Evaluation queue is stopping")

        occupied = set(self.active)

        def write(txn):
            saved = txn.get(DEFINITIONS, (definition_id,))
            if saved is None:
                raise EvaluationError(404, "Evaluation definition not found")
            definition = Definition.model_validate({k: v for k, v in saved.items() if k not in {"id", "updated_at"}})
            self.validate(definition)
            runs = [row for _, row in txn.prefix(RUNS)]
            pending = {r["id"] for r in runs if r["status"] not in TERMINAL}
            if len(pending | occupied) >= self.max_queued + self.concurrency:
                raise EvaluationError(429, "Evaluation queue is full")
            # Bounded operator history; referenced scores go with their run.
            old = sorted(
                (r for r in runs if r["status"] in TERMINAL and r["id"] not in occupied), key=lambda r: r["created_at"]
            )
            remove = {r["id"] for r in old[: max(0, len(old) - 99)]}
            for run_id in remove:
                txn.delete(RUNS, (run_id,))
            if remove:
                for key, _ in txn.prefix(RESULTS):
                    if key[-1] in remove:
                        txn.delete(RESULTS, key)
            run = {
                "id": uuid.uuid4().hex,
                "definition_id": definition_id,
                "definition_revision": saved.get("updated_at"),
                "definition": definition.model_dump(mode="json"),
                "status": "queued",
                "created_at": now(),
                "finished_at": None,
                "processed": 0,
                "skipped": 0,
                "selection": None,
                "error": None,
                "metric_versions": {
                    m.metric: self.metrics[m.metric].version if m.metric in self.metrics else "1"
                    for m in definition.metrics
                },
                "metric_scales": {m.metric: self.scale_of(m.metric) for m in definition.metrics},
            }
            txn.put(RUNS, (run["id"],), run)
            return run

        # Workers also wake periodically: a disconnected submit cannot strand a committed row.
        run = await self.write(write)
        self.wake.set()
        return run

    async def recent(self):
        return await self.db.aread(
            lambda v: sorted([r for _, r in v.prefix(RUNS)], key=lambda r: r["created_at"], reverse=True)[:100]
        )

    async def get(self, run_id):
        def read(view):
            run = view.get(RUNS, (run_id,))
            if run is None:
                raise EvaluationError(404, "Evaluation run not found")
            results = [
                {"tenant_id": key[0], "conversation_id": key[1], **row}
                for key, row in view.prefix(RESULTS)
                if key[-1] == run_id and readable(view.get(CONVERSATIONS, key[:2]))
            ]
            return {**run, "results": results}

        return await self.db.aread(read)

    async def cancel(self, run_id):
        run = await self.write(lambda txn: finish(txn, run_id, "cancelled", now()))
        if run is None:
            raise EvaluationError(404, "Evaluation run not found")
        if task := self.active.get(run_id):
            task.cancel()
        return run

    async def start(self):
        if self.accepting:
            raise RuntimeError("Evaluation service already started")

        def recover(txn):
            for key, row in txn.prefix(RUNS):
                if row["status"] == "running":
                    finish(txn, key[0], "error", now(), "Interrupted by host restart")

        await self.write(recover)
        self.accepting = True
        self.workers = [asyncio.create_task(self._worker()) for _ in range(self.concurrency)]
        self.online.start()

    async def stop(self):
        self.accepting = False
        await self.online.stop()
        for task in [*self.workers, *self.active.values(), *self.callbacks]:
            task.cancel()
        if self.workers:
            await asyncio.wait(self.workers, timeout=5)

        # Scores already committed survive; queued rows resume on restart.
        def interrupt(txn):
            for key, row in txn.prefix(RUNS):
                if row["status"] == "running":
                    finish(txn, key[0], "error", now(), "Interrupted by host shutdown")

        await self.write(interrupt)

    async def _worker(self):
        while self.accepting:

            def claim(txn):
                rows = sorted(
                    (r for _, r in txn.prefix(RUNS) if r["status"] == "queued"), key=lambda r: r["created_at"]
                )
                if not rows:
                    return None
                run = rows[0]
                run["status"] = "running"
                txn.put(RUNS, (run["id"],), run)
                return run

            run = await self.write(claim)
            if run is None:
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), 1)
                except asyncio.TimeoutError:
                    pass
                continue
            if not self.accepting:
                return
            task = asyncio.create_task(self._execute(run))
            self.active[run["id"]] = task
            try:
                await task
            except asyncio.CancelledError:
                if not self.accepting:
                    raise
            finally:
                self.active.pop(run["id"], None)

    async def _measure(self, spec, conversation):
        if spec.metric == "message_count":
            return len(conversation.messages)
        if spec.metric == "tool_call_count":
            return len(conversation.tools)
        if spec.metric == "assistant_contains":
            return int(
                any(spec.text.casefold() in m.text.casefold() for m in conversation.messages if m.role == "assistant")
            )
        return await self.metrics[spec.metric].measure(conversation)

    async def _execute(self, run):
        run_id = run["id"]
        stopped = threading.Event()
        callback = None

        async def running():
            if not self.accepting:
                return False
            current = await self.db.aread(lambda view: view.get(RUNS, (run_id,)))
            return current is not None and current["status"] == "running"

        try:
            if not await running():
                return
            definition = Definition.model_validate(run["definition"])
            self.validate(definition)
            versions = {
                m.metric: self.metrics[m.metric].version if m.metric in self.metrics else "1"
                for m in definition.metrics
            }
            if versions != run["metric_versions"]:
                raise ValueError("Registered metric version changed")
            selected, selection = await self.db.aread(lambda v: select(v, definition.filters, stopped))

            def save_selection(txn):
                current = txn.get(RUNS, (run_id,))
                if current["status"] == "running":
                    current["selection"] = selection
                    txn.put(RUNS, (run_id,), current)

            await self.write(save_selection)
            for key, selected_revision in selected:

                def read(view):
                    row = view.get(CONVERSATIONS, key)
                    if not readable(row) or row.get("updated_at") != selected_revision:
                        return None, None
                    return snapshot(view, *key), row.get("updated_at")

                conversation, revision = await self.db.aread(read)
                if conversation is None:

                    def skip(txn):
                        current = txn.get(RUNS, (run_id,))
                        if current["status"] == "running":
                            current["skipped"] += 1
                            current["processed"] += 1
                            txn.put(RUNS, (run_id,), current)

                    await self.write(skip)
                    continue
                scores = []
                for spec in definition.metrics:
                    if not await running():
                        return
                    callback = asyncio.create_task(self._measure(spec, conversation))
                    self.callbacks.add(callback)

                    def completed(task):
                        self.callbacks.discard(task)
                        if not task.cancelled():
                            task.exception()  # Retrieve even a late exception after shutdown.

                    callback.add_done_callback(completed)
                    try:
                        done, _ = await asyncio.wait({callback}, timeout=self.metric_timeout)
                        if not done:
                            # End promptly; retain the worker slot until the cancelled callback ends.
                            callback.cancel()
                            await self.write(lambda txn: finish(txn, run_id, "error", now(), "Metric timed out"))
                            await asyncio.gather(callback, return_exceptions=True)
                            return
                        score = self.score(spec, callback.result())
                    except Exception as exc:
                        score = self.failure(spec, exc)
                    scores.append(score)
                await self.write(lambda txn: record_result(txn, run_id, conversation, revision, scores, now()))
            await self.write(lambda txn: finish(txn, run_id, "completed", now()))
        except asyncio.CancelledError:
            stopped.set()
            if self.accepting:
                await self.write(lambda txn: finish(txn, run_id, "error", now(), "Evaluation interrupted"))
            if callback is not None and not callback.done():
                callback.cancel()
                # Do not free capacity for a callback that ignores cancellation. Shutdown cancels
                # this wait too; the callback holds no database reference from this module.
                if self.accepting:
                    await asyncio.gather(callback, return_exceptions=True)
            raise
        except Exception as exc:
            error = f"Evaluation raised {type(exc).__name__}"
            if self.accepting:
                await self.write(lambda txn: finish(txn, run_id, "error", now(), error))
        finally:
            stopped.set()
