from __future__ import annotations

import pytest
import rb2
import rb2.feedback
import rb2.permissions
import rb2.settings
from rb2.core.extension import ServerContext
from rb2.serve.configuration import ApplicationConfig


def resolve(app):
    return ApplicationConfig.resolve(
        application=app, extensions=None, adapters={}, erase_usage="tombstone", classify_inline=False
    ).extensions


FORM = {"type": "object", "properties": {"compact": {"type": "boolean", "default": False}}}


@pytest.mark.parametrize("feature", ["settings", "feedback"])
def test_factory_and_legacy_registration_resolve_equally(feature: str) -> None:
    legacy = rb2.create_app()
    modern = rb2.create_app()
    if feature == "settings":
        rb2.settings._register(legacy, form=FORM)
        modern.use(rb2.settings.settings(form=FORM))
    else:
        options = {"like": {"enabled": False}}
        rb2.feedback._register(legacy, config=options)
        modern.use(rb2.feedback.feedback(config=options))
    old = resolve(legacy)[feature]
    new = resolve(modern)[feature]
    assert old.config() == new.config()
    if feature == "settings":
        assert old.hooks.form == new.hooks.form


@pytest.mark.parametrize("feature", ["settings", "feedback"])
def test_conflicting_factory_and_legacy_registration_fail_before_database_open(feature: str) -> None:
    app = rb2.create_app()
    if feature == "settings":
        rb2.settings._register(app, form=FORM)
        app.use(rb2.settings.settings(form={"type": "object", "properties": {}}))
    else:
        rb2.feedback._register(app, config={"like": {"enabled": False}})
        app.use(rb2.feedback.feedback(config={"like": {"enabled": True}}))
    with pytest.raises(ValueError, match="Conflicting"):
        app.fastapi()


@pytest.mark.parametrize("feature", ["settings", "permissions", "feedback"])
def test_configured_factory_respects_disable(feature: str) -> None:
    app = rb2.create_app()
    factories = {
        "settings": lambda: rb2.settings.settings(form=FORM),
        "permissions": rb2.permissions.permissions,
        "feedback": rb2.feedback.feedback,
    }
    app.use(factories[feature]())
    app.disable(feature)
    assert feature not in resolve(app)


async def test_feedback_factory_and_register_deliver_each_sink_once(db) -> None:
    calls = []

    async def sink(request: object, principal: object) -> None:
        calls.append(request)

    app = rb2.create_app()
    app.use(rb2.feedback.feedback(sinks=[sink]))
    rb2.feedback._register(app, sink=sink)
    extension = resolve(app)["feedback"]
    ctx = ServerContext(extension_id="feedback", db=db, runtime=None, background_tasks=set())
    async with extension.lifespan(ctx) as state:
        assert list(state.sinks) == [sink]


def test_settings_factory_owns_its_form_snapshot() -> None:
    form = {"type": "object", "properties": {"compact": {"type": "boolean"}}}
    feature = rb2.settings.settings(form=form)
    form["properties"].clear()
    feature.configure(rb2.create_app())
    assert "compact" in feature.config()["form"]["properties"]
