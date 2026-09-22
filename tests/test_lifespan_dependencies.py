from contextlib import AsyncExitStack, asynccontextmanager

import pytest
from rb2.core.extension import Extension
from rb2.serve.app import build_fastapi_app
from rb2.serve.lifecycle import ordered_lifespans


@pytest.mark.parametrize("failure", [None, "start", "stop"])
async def test_lifespan_dependencies_unwind_on_every_exit(db, failure):
    events = []

    @asynccontextmanager
    async def provider(app):
        events.append("provider start")
        try:
            yield
        finally:
            events.append("provider stop")

    @asynccontextmanager
    async def consumer(app):
        async with AsyncExitStack() as stack:
            stack.callback(events.append, "consumer stop")
            events.append("consumer start")
            if failure == "start":
                raise RuntimeError("start failed")
            yield
            if failure == "stop":
                raise RuntimeError("stop failed")

    app = build_fastapi_app(
        db=db,
        adapters={},
        extensions={
            "a_consumer": Extension(id="a_consumer", lifespan=consumer, lifespan_after=("z_provider",)),
            "z_provider": Extension(id="z_provider", lifespan=provider),
        },
    )
    if failure:
        with pytest.raises(RuntimeError, match=f"{failure} failed"):
            async with app.router.lifespan_context(app):
                pass
    else:
        async with app.router.lifespan_context(app):
            assert events == ["provider start", "consumer start"]
    assert events == ["provider start", "consumer start", "consumer stop", "provider stop"]


@pytest.mark.parametrize("dependency", ["missing", "no_lifespan", "consumer"])
async def test_invalid_lifespan_dependencies_fail_before_opening_a_database(dependency):
    opened = []

    @asynccontextmanager
    async def lifespan(app):
        yield

    app = build_fastapi_app(
        adapters={},
        db_factory=lambda: opened.append(True),
        extensions={
            "consumer": Extension(id="consumer", lifespan=lifespan, lifespan_after=(dependency,)),
            "no_lifespan": Extension(id="no_lifespan"),
        },
    )
    with pytest.raises(ValueError, match="lifespan"):
        async with app.router.lifespan_context(app):
            pass
    assert opened == []


def test_independent_lifespans_keep_id_order():
    async def lifespan(app):
        pass

    features = {key: Extension(id=key, lifespan=lifespan) for key in ("z", "a", "m")}
    assert [feature.id for feature in ordered_lifespans(features)] == ["a", "m", "z"]
