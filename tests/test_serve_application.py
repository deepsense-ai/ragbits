"""``rb2.create_app()``: per-app agent registration and the UI config served at /api/config."""

from __future__ import annotations

import pytest
import rb2


def test_create_app_defaults():
    app = rb2.create_app()
    payload = app.ui.to_payload()
    assert payload["welcome"] == {"title": None, "message": None}
    assert payload["conversation_starters"] == []
    assert payload["themes"] == {"available": ["deepsense", "deepsense-dark", "deepsense-system", "default"], "default": "ragbits"}


def test_setters_shape_the_config_payload():
    app = (
        rb2.create_app()
        .set_welcome(title="Hi!", message="Ask away.")
        .set_conversation_starters(["one", "two"])
        .set_themes(["ragbits", "ragbits-dark"], default="ragbits-dark")
    )
    assert app.ui.to_payload() == {
        "title": None,
        "welcome": {"title": "Hi!", "message": "Ask away."},
        "conversation_starters": ["one", "two"],
        "themes": {"available": ["ragbits", "ragbits-dark"], "default": "ragbits-dark"},
        "supports_upload": False,
    }


def test_the_served_name_is_the_apps_own_or_the_one_it_is_published_under(monkeypatch):
    """One origin serves five agents behind the launcher, so the header has to be able to say
    *which* one this is. Unset, the name is the launcher's path segment — read off ``BASE_URL``,
    which the launcher already hands every agent, rather than out of a second setting that could
    disagree with it. A server that owns its origin publishes no name and the frontend keeps its
    own fallback."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8000/travel")
    assert rb2.create_app().ui.to_payload()["title"] == "Travel project"

    # Dressed for a header: separators become spaces and the name is capitalised.
    monkeypatch.setenv("BASE_URL", "http://localhost:8000/trip-concierge")
    assert rb2.create_app().ui.to_payload()["title"] == "Trip concierge project"

    # An app that names itself outranks where it happens to be served — and is left exactly as it
    # named itself, since a deployment that chose its own title has already decided how it reads.
    assert rb2.create_app(title="Trip concierge").ui.to_payload()["title"] == "Trip concierge"
    assert rb2.create_app().set_title("Trip concierge").ui.to_payload()["title"] == "Trip concierge"

    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    assert rb2.create_app().ui.to_payload()["title"] is None


def test_set_uploads_flags_the_config_payload():
    app = rb2.create_app()
    assert app.ui.to_payload()["supports_upload"] is False
    assert "upload_limits" not in app.ui.to_payload()  # nothing to pre-validate against when off
    assert app.set_uploads(True).ui.to_payload()["supports_upload"] is True


def test_uploads_publish_cores_limits_unless_the_application_narrows_them():
    """`ui.upload_limits` is the composer's one source of truth (ADR 0102): core's caps when the
    application set none, the application's when it did — the same object the request gate holds."""
    from rb2.core.artifacts import MAX_ATTACHMENT_BYTES, MAX_ATTACHMENT_COUNT, MAX_TOTAL_ATTACHMENT_BYTES

    app = rb2.create_app().set_uploads(True)
    assert app.ui.to_payload()["upload_limits"] == {
        "max_bytes": MAX_ATTACHMENT_BYTES,
        "max_count": MAX_ATTACHMENT_COUNT,
        "max_total_bytes": MAX_TOTAL_ATTACHMENT_BYTES,
        "allowed_mime_types": None,
    }

    app.set_uploads(True, max_bytes=10 * 1024 * 1024, max_count=5, allowed_mime_types=["image/png", "application/pdf"])
    assert app.ui.to_payload()["upload_limits"] == {
        "max_bytes": 10 * 1024 * 1024,
        "max_count": 5,
        "max_total_bytes": MAX_TOTAL_ATTACHMENT_BYTES,
        "allowed_mime_types": ["image/png", "application/pdf"],
    }
    # a bare re-enable — what an adapter does when it finds an upload handler — keeps them
    assert app.set_uploads(True).ui.to_payload()["upload_limits"]["max_count"] == 5
    # and the request gate is built from the very same values
    runtime_limits = app.fastapi(adapters={}, extensions={}).state.lifecycle.runtime.upload_limits
    assert runtime_limits.to_payload() == app.ui.to_payload()["upload_limits"]

    with pytest.raises(ValueError, match="below max_bytes"):
        app.set_uploads(True, max_bytes=50 * 1024 * 1024)


def test_create_app_kwargs_match_setters():
    app = rb2.create_app(
        welcome_title="Hi!",
        conversation_starters=["go"],
        themes=["default", "ragbits"],
    )
    payload = app.ui.to_payload()
    assert payload["welcome"] == {"title": "Hi!", "message": None}
    assert payload["conversation_starters"] == ["go"]
    assert payload["themes"] == {"available": ["default", "ragbits"], "default": "default"}


def test_set_themes_validates():
    app = rb2.create_app()
    with pytest.raises(ValueError, match="at least one theme"):
        app.set_themes([])
    with pytest.raises(ValueError, match="not in"):
        app.set_themes(["default"], default="ragbits")


def test_app_agent_registers_per_app_not_globally():
    app = rb2.create_app()

    @app.agent(name="mine")
    async def mine(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    assert set(app.agents()) == {"mine"}
    assert "mine" not in rb2.registered_agents()  # no process-global leakage

    with pytest.raises(ValueError, match="already registered"):

        @app.agent(name="mine")
        async def other(user_input, agui_history, agent_history, user_context, settings):
            yield  # pragma: no cover


def test_app_agent_registers_a_handler_and_chains():
    async def mine(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    app = rb2.create_app()
    assert app.agent(name="mine", handler=mine).set_title("Mine") is app
    assert app.agents()["mine"].fn is mine

    with pytest.raises(TypeError, match="not both"):
        app.agent(mine, name="other", handler=mine)


def _resolver(scopes=None):
    from rb2.connections import GOOGLE, OAuth2Resolver

    return OAuth2Resolver(provider=GOOGLE, scopes=scopes or ["s"])


def _connections():
    from rb2.connections import connections

    return connections()


def test_add_connection_registers_catalog():
    conns = _connections()
    resolver = _resolver(["https://www.googleapis.com/auth/calendar.events"])
    conns.add(
        "google-calendar",
        display_name="Google Calendar",
        description="calendar events",
        resolver=resolver,
    )
    catalog = conns.connections()
    assert set(catalog) == {"google-calendar"}
    spec = catalog["google-calendar"]
    assert spec.display_name == "Google Calendar"
    assert spec.resolver is resolver

    with pytest.raises(ValueError, match="already declared"):
        conns.add("google-calendar", display_name="dup", resolver=_resolver([]))


def test_connection_tools_registration_and_validation():
    conns = _connections()
    conns.add("google-calendar", display_name="Google Calendar", resolver=_resolver())

    @conns.tools("google-calendar")
    class CalendarTools:
        def __init__(self, access_token: str) -> None:
            self._token = access_token

    assert set(conns.connection_tool_classes()) == {"google-calendar"}

    with pytest.raises(ValueError, match="already registered"):
        conns.tools("google-calendar")(CalendarTools)


def test_connection_tools_for_undeclared_connection_fails_at_build():
    app = rb2.create_app()
    conns = _connections()

    @conns.tools("ghost")
    class Ghost:
        def __init__(self, access_token: str) -> None: ...

    app.use(conns)
    with pytest.raises(ValueError, match="undeclared connection"):
        app.fastapi()


def test_fastapi_fails_fast_on_misconfigured_resolver():
    """A resolver missing its config must be caught at build time, not the first time a user clicks
    Connect — a provider with no base-login fallback (unlike GOOGLE) has nothing to borrow creds
    from, so it's guaranteed to fail ``validate()`` when none are passed explicitly."""
    from rb2.connections import NormalizedToken, OAuth2ProviderConfig, OAuth2Resolver

    fake_provider = OAuth2ProviderConfig(
        name="fake",
        authorize_url="https://fake.example/authorize",
        token_url="https://fake.example/token",
        parse_token_response=lambda p: NormalizedToken(
            access_token="x", refresh_token=None, token_type="Bearer", expires_in=3600, scopes=[]
        ),
    )
    app = rb2.create_app()
    conns = _connections()
    conns.add("fake", display_name="Fake", resolver=OAuth2Resolver(provider=fake_provider, scopes=["s"]))
    app.use(conns)
    with pytest.raises(ValueError, match="failed validation"):
        app.fastapi()


def test_fastapi_builds_fine_when_resolver_validates(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    app = rb2.create_app()
    conns = _connections()
    conns.add("google-calendar", display_name="Google Calendar", resolver=_resolver())
    app.use(conns)
    app.fastapi()  # must not raise


def test_fastapi_builds_fine_for_non_validatable_resolver(monkeypatch):
    """StaticApiKeyResolver deliberately isn't Validatable — its env var may legitimately be set
    after the server starts, so an unset one must not block boot."""
    from rb2.connections import StaticApiKeyResolver

    monkeypatch.delenv("SOME_TOTALLY_UNSET_API_KEY_VAR", raising=False)
    app = rb2.create_app()
    conns = _connections()
    conns.add("maps", display_name="Maps", resolver=StaticApiKeyResolver(env_var="SOME_TOTALLY_UNSET_API_KEY_VAR"))
    app.use(conns)
    app.fastapi()  # must not raise


def test_api_config_serves_the_connections_catalog(db_conn, tenant, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    # Explicit, not relying on .env fallback: app.fastapi() now validates every declared connection's
    # resolver at build time, and this test shouldn't depend on whether the environment happens to
    # have real Google/OpenAI credentials configured (CI has neither).
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    app = rb2.create_app()
    conns = _connections()
    conns.add("google-calendar", display_name="Google Calendar", description="calendar events", resolver=_resolver())
    app.use(conns)

    with TestClient(app.fastapi(db=db_conn)) as client:
        config = client.get("/api/config").json()
    assert config["connections"]["available"] == [
        {"id": "google-calendar", "display_name": "Google Calendar", "description": "calendar events"}
    ]


def test_api_config_serves_the_ui_section(db_conn, tenant, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    app = rb2.create_app(welcome_title="Hello", conversation_starters=["start"])

    @app.agent(name="noop")
    async def noop(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    with TestClient(app.fastapi(db=db_conn)) as client:
        config = client.get("/api/config").json()
    assert config["ui"]["welcome"] == {"title": "Hello", "message": None}
    assert config["ui"]["conversation_starters"] == ["start"]
    assert config["ui"]["themes"]["default"] == "deepsense"
    # Derived from installed extensions that ship UI — none of the discovered set does yet here.
    assert isinstance(config["ui"]["plugins"], list)
    assert config["conversation_history"] is True  # the pre-existing flags are still there
