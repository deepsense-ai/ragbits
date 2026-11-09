"""The feedback extension's sink seam: ``register``, config overrides, and best-effort fan-out.

Sinks are outlets, not stores — the invariants worth pinning are exactly the ones that would
regress silently: a failing sink is swallowed (the rating was already stored; failing the request
afterwards would be a lie), and two apps in one process never see each other's registrations.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

from rb2.feedback import (
    FeedbackRequest,
    FeedbackState,
    _run_sinks,  # the swallow itself lives here
    extension,
    notify_sinks,
    register,
)


def _request() -> FeedbackRequest:
    return FeedbackRequest(conversation_id="c1", message_id="m1", rating="up")


def _app() -> Any:
    """A minimal stand-in: ``register`` only needs an attribute host, ``notify_sinks`` a ``.state``."""
    return SimpleNamespace(state=SimpleNamespace())


def _configured_extension(app: Any):
    ext = extension()
    ext.configure(app)
    return ext


# ---- failure swallowing ----


async def test_failing_sink_is_swallowed_and_later_sinks_still_run(caplog):
    heard: list[str] = []

    async def broken(request: FeedbackRequest, principal: Any) -> None:
        raise RuntimeError("downstream is on fire")

    async def working(request: FeedbackRequest, principal: Any) -> None:
        heard.append(request.message_id)

    with caplog.at_level(logging.ERROR, logger="serve"):
        await _run_sinks([broken, working], _request(), principal=None)

    assert heard == ["m1"]  # the failure neither propagated nor starved the next sink
    assert any("feedback sink" in r.message and "m1" in r.message for r in caplog.records)


async def test_notify_sinks_never_raises_through_the_caller():
    app = _app()

    async def broken(request: FeedbackRequest, principal: Any) -> None:
        raise RuntimeError("boom")

    app.state.background_tasks = set()
    app.state.extension_states = {
        "feedback": FeedbackState(sinks=(broken,), background_tasks=app.state.background_tasks)
    }
    notify_sinks(app, _request(), principal=None)  # must not raise
    (task,) = app.state.background_tasks
    await task
    assert task.exception() is None


async def test_notify_sinks_tracks_task_on_app_state():
    app = _app()
    done = asyncio.Event()

    async def sink(request: FeedbackRequest, principal: Any) -> None:
        done.set()

    app.state.background_tasks = set()
    app.state.extension_states = {"feedback": FeedbackState(sinks=(sink,), background_tasks=app.state.background_tasks)}
    notify_sinks(app, _request(), principal=None)
    assert len(app.state.background_tasks) == 1  # held strongly until completion
    await asyncio.wait_for(done.wait(), timeout=2)
    await asyncio.gather(*app.state.background_tasks)
    await asyncio.sleep(0)  # done-callbacks run on the next loop tick, after the awaiter resumes
    assert not app.state.background_tasks  # done-callback discards it


async def test_notify_sinks_is_a_noop_without_sinks():
    app = _app()  # no feedback_sinks, no background_tasks
    notify_sinks(app, _request(), principal=None)
    assert getattr(app.state, "background_tasks", None) is None


# ---- per-app isolation ----


def test_two_apps_do_not_share_sinks_or_config():
    app_a, app_b = _app(), _app()

    async def sink_a(request: FeedbackRequest, principal: Any) -> None: ...

    register(app_a, sink=sink_a, config={"like": {"enabled": False}})
    register(app_b, config={"categories": ["other"]})

    config_a = _configured_extension(app_a).config()
    config_b = _configured_extension(app_b).config()

    assert config_a["like"]["enabled"] is False
    assert config_b["like"]["enabled"] is True  # A's override never leaked into B
    assert config_b["categories"] == ["other"]
    assert config_a["categories"] != ["other"]

    assert getattr(app_a, "_ragbits_feedback_registrations")["sinks"] == [sink_a]
    assert getattr(app_b, "_ragbits_feedback_registrations", {"sinks": []})["sinks"] == []


async def test_each_apps_lifespan_publishes_only_its_own_sinks():
    app_a, app_b = _app(), _app()
    heard: list[str] = []

    async def sink_a(request: FeedbackRequest, principal: Any) -> None:
        heard.append("a")

    register(app_a, sink=sink_a)

    for app in (app_a, app_b):
        app.state.background_tasks = set()
        ext = _configured_extension(app)
        async with ext.lifespan(app) as state:
            app.state.extension_states = {"feedback": state}  # the registry core fills from the lifespan

    assert list(app_a.state.extension_states["feedback"].sinks) == [sink_a]
    assert list(app_b.state.extension_states["feedback"].sinks) == []

    notify_sinks(app_b, _request(), principal=None)
    assert not app_b.state.background_tasks  # nothing to fan out
    notify_sinks(app_a, _request(), principal=None)
    await asyncio.gather(*app_a.state.background_tasks)
    assert heard == ["a"]


# ---- config overrides: documented one-level partial merge ----


def test_nested_override_keeps_sibling_keys():
    app = _app()
    register(app, config={"like": {"enabled": False}})
    config = _configured_extension(app).config()
    assert config["like"] == {"enabled": False, "form": None}  # form survived the partial override
    assert config["dislike"] == {"enabled": True, "form": None}
    assert config["categories"]  # defaults untouched


def test_successive_registers_compose_one_level_deep():
    app = _app()
    register(app, config={"dislike": {"form": {"fields": []}}})
    register(app, config={"dislike": {"enabled": False}})
    config = _configured_extension(app).config()
    assert config["dislike"] == {"enabled": False, "form": {"fields": []}}


def test_non_dict_override_replaces_wholesale():
    app = _app()
    register(app, config={"categories": ["custom"]})
    config = _configured_extension(app).config()
    assert config["categories"] == ["custom"]
