"""``rb2.create_app()``: per-app agent registration, the app's channels and the web
channel's UI payload served at /api/config."""

from __future__ import annotations

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.core.channel import Channel
from rb2.core.extension import Extension
from rb2.serve.welcome import ADD_CHANNEL_COMMAND
from rb2.web import WebChannel


def web_app() -> rb2.RagbitsApp:
    return rb2.create_app().add_channel(WebChannel())


def ui_payload(app: rb2.RagbitsApp) -> dict:
    """What the app's web channel serves as ``/api/config["ui"]`` (before the derived plugins)."""
    web = app.channel("web")
    web.configure(app)
    return web.ui_payload()


def test_web_channel_defaults():
    payload = ui_payload(web_app())
    assert payload["welcome"] == {"title": None, "message": None}
    assert payload["conversation_starters"] == []
    assert payload["themes"] == {
        "available": ["deepsense", "deepsense-dark", "deepsense-system", "default"],
        "default": "deepsense",
    }


def test_web_channel_setters_shape_the_config_payload():
    app = rb2.create_app().add_channel(
        WebChannel()
        .set_welcome(title="Hi!", message="Ask away.")
        .set_conversation_starters(["one", "two"])
        .set_themes(["ragbits", "ragbits-dark"], default="ragbits-dark")
    )
    assert ui_payload(app) == {
        "title": None,
        "logo_url": None,
        "welcome": {"title": "Hi!", "message": "Ask away."},
        "conversation_starters": ["one", "two"],
        "themes": {"available": ["ragbits", "ragbits-dark"], "default": "ragbits-dark"},
        "supports_upload": False,
        "console_url": "/admin/",
    }


def test_the_logo_is_the_channels_and_refuses_an_empty_url():
    """A product mark is branding the stock host app renders without a fork, so it rides the UI
    payload beside the title. An empty string would draw a broken image; ``None`` is how to say
    "no mark", so the empty one is refused rather than published."""
    web = WebChannel().set_logo("brand/logo.svg")
    app = rb2.create_app().add_channel(web)
    assert ui_payload(app)["logo_url"] == "brand/logo.svg"
    assert (
        ui_payload(rb2.create_app().add_channel(WebChannel().set_logo("brand/logo.svg").set_logo(None)))["logo_url"]
        is None
    )
    with pytest.raises(ValueError, match="pass None"):
        WebChannel().set_logo("  ")


def test_the_served_name_is_the_apps_own_or_the_one_it_is_published_under(monkeypatch):
    """One origin serves five agents behind the launcher, so the header has to be able to say
    *which* one this is. Unset, the name is the launcher's path segment — read off ``BASE_URL``,
    which the launcher already hands every agent, rather than out of a second setting that could
    disagree with it. A server that owns its origin publishes no name and the frontend keeps its
    own fallback."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8000/travel")
    assert ui_payload(web_app())["title"] == "Travel project"

    # Dressed for a header: separators become spaces and the name is capitalised.
    monkeypatch.setenv("BASE_URL", "http://localhost:8000/trip-concierge")
    assert ui_payload(web_app())["title"] == "Trip concierge project"

    # An app that names itself outranks where it happens to be served — and is left exactly as it
    # named itself, since a deployment that chose its own title has already decided how it reads.
    app = web_app()
    app.channel("web").set_title("Trip concierge")
    assert ui_payload(app)["title"] == "Trip concierge"

    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    assert ui_payload(web_app())["title"] is None


def test_set_uploads_flags_the_config_payload():
    app = web_app()
    assert ui_payload(app)["supports_upload"] is False
    assert "upload_limits" not in ui_payload(app)  # nothing to pre-validate against when off
    assert app.set_uploads(True).uploads_enabled() is True
    assert ui_payload(app)["supports_upload"] is True


def test_uploads_publish_cores_limits_unless_the_application_narrows_them():
    """`ui.upload_limits` is the composer's one source of truth: core's caps when the
    application set none, the application's when it did — the same object the request gate holds.
    The caps stay the application's: the web channel publishes them, it does not own them."""
    from rb2.core.artifacts import MAX_ATTACHMENT_BYTES, MAX_ATTACHMENT_COUNT, MAX_TOTAL_ATTACHMENT_BYTES

    app = web_app().set_uploads(True)
    assert ui_payload(app)["upload_limits"] == {
        "max_bytes": MAX_ATTACHMENT_BYTES,
        "max_count": MAX_ATTACHMENT_COUNT,
        "max_total_bytes": MAX_TOTAL_ATTACHMENT_BYTES,
        "allowed_mime_types": None,
    }

    app.set_uploads(True, max_bytes=10 * 1024 * 1024, max_count=5, allowed_mime_types=["image/png", "application/pdf"])
    assert ui_payload(app)["upload_limits"] == {
        "max_bytes": 10 * 1024 * 1024,
        "max_count": 5,
        "max_total_bytes": MAX_TOTAL_ATTACHMENT_BYTES,
        "allowed_mime_types": ["image/png", "application/pdf"],
    }
    # a bare re-enable — what an adapter does when it finds an upload handler — keeps them
    assert ui_payload(app.set_uploads(True))["upload_limits"]["max_count"] == 5
    # and the request gate is built from the very same values, with no web channel in the build
    runtime_limits = app.fastapi(adapters={}, extensions={}).state.lifecycle.runtime.upload_limits
    assert runtime_limits.to_payload() == ui_payload(app)["upload_limits"]

    with pytest.raises(ValueError, match="below max_bytes"):
        app.set_uploads(True, max_bytes=50 * 1024 * 1024)


def test_set_themes_validates():
    web = WebChannel()
    with pytest.raises(ValueError, match="at least one theme"):
        web.set_themes([])
    with pytest.raises(ValueError, match="not in"):
        web.set_themes(["default"], default="ragbits")


# --- channels ---------------------------------------------------------------------


def test_add_channel_chains_and_channel_reads_the_same_object_back():
    web = WebChannel().set_title("Travel")
    app = rb2.create_app()
    assert app.add_channel(web) is app
    assert app.channel("web") is web
    assert app.channels() == {"web": web}
    # Still live once added: a setter called later is what the server serves.
    app.channel("web").set_conversation_starters(["go"])
    assert ui_payload(app)["conversation_starters"] == ["go"]


def test_no_channel_is_on_unless_added():
    """Nothing is on by default: no web channel answers until the main file adds one, and nothing
    discovers it."""
    app = rb2.create_app()
    assert app.channels() == {}
    with pytest.raises(KeyError, match=r"add_channel\(WebChannel\(\)"):
        app.channel("web")
    assert "web" not in {f.id for f in app.inspect_features().features}


def test_an_app_with_no_channel_serves_agui_and_a_welcome_screen(monkeypatch):
    """Zero channels is allowed, not a boot error: AG-UI is the common interface and stays, and `/`
    says what is running instead of 404ing — the console when the launcher handed its URL down,
    the docs, and how to add a channel."""
    monkeypatch.setenv("RAGBITS_CONSOLE_URL", "http://localhost:8000/admin/")
    client = TestClient(rb2.create_app().fastapi(adapters={}, extensions={}))
    page = client.get("/")
    assert page.status_code == 200
    assert 'href="http://localhost:8000/admin/"' in page.text
    assert "Add a channel" in page.text and "add_channel(" in page.text
    assert ADD_CHANNEL_COMMAND.split(" ", 1)[0] in page.text  # the coding-agent command
    assert client.get("/api/config").status_code == 404  # the web channel's, not added
    assert client.post("/agui", content=b"{}").status_code != 404  # served without any channel

    monkeypatch.delenv("RAGBITS_CONSOLE_URL")
    assert (
        "RAGBITS_CONSOLE_URL</code> is unset"
        in TestClient(rb2.create_app().fastapi(adapters={}, extensions={})).get("/").text
    )


def test_a_channel_replaces_the_welcome_screen():
    client = TestClient(web_app().fastapi(adapters={}, extensions={"web": WebChannel().extension()}))
    assert client.get("/").status_code == 404  # headless: no dist, and no welcome screen either
    assert client.get("/api/config").status_code == 200


def test_the_environment_configures_no_channel(tmp_path, monkeypatch):
    """No env fallback: a dist or console URL in the environment reaches the web channel
    only when the main file passes it."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>launcher's</body></html>")
    monkeypatch.setenv("RAGBITS_FRONTEND_DIST", str(dist))
    monkeypatch.setenv("RAGBITS_CONSOLE_URL", "http://localhost:8000/admin/")

    web = WebChannel().set_frontend(tmp_path / "mine").set_frontend(None)  # None joins the chain
    assert web.frontend_dir is None
    app = rb2.create_app().add_channel(web)
    client = TestClient(app.fastapi(adapters={}, extensions={"web": web.extension()}))
    assert client.get("/").status_code == 404  # headless, the environment's dist ignored
    assert client.get("/api/config").json()["ui"]["console_url"] == "/admin/"  # the default, not the env's

    passed = WebChannel().set_frontend(dist)
    application = rb2.create_app().set_console_url("http://localhost:8000/admin/").add_channel(passed)
    client = TestClient(application.fastapi(adapters={}, extensions={"web": passed.extension()}))
    assert "launcher's" in client.get("/").text
    assert client.get("/api/config").json()["ui"]["console_url"] == "http://localhost:8000/admin/"


def test_another_channel_is_an_extension_with_a_channel_part():
    def mount(runtime, http_app):
        http_app.add_api_route("/hooks/inbound", lambda: {"ok": True}, methods=["POST"])

    inbound = Extension(id="inbound", channel=Channel(mount=mount))
    app = rb2.create_app().add_channel(inbound).add_channel(WebChannel())
    assert app.channel("inbound") is inbound
    assert list(app.channels()) == ["inbound", "web"]

    # Installed by the app's own resolution, beside the discovered extensions.
    client = TestClient(app.fastapi(adapters={}))
    assert client.post("/hooks/inbound").json() == {"ok": True}


def test_add_channel_refuses_what_is_not_a_channel_or_already_added():
    with pytest.raises(ValueError, match="contributes no channel"):
        rb2.create_app().add_channel(Extension(id="plain"))
    with pytest.raises(TypeError, match="WebChannel or a serve Extension"):
        rb2.create_app().add_channel(object())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="no installed channel 'nope'"):
        rb2.create_app().add_channel("nope")
    with pytest.raises(KeyError, match="no channel 'slack'"):
        rb2.create_app().channel("slack")
    with pytest.raises(ValueError, match=r"already added.*app.channel\('web'\)"):
        web_app().add_channel(WebChannel())


def test_use_keeps_the_channel_registry_in_step():
    app = web_app()
    app.use(WebChannel().extension())
    with pytest.raises(TypeError, match="bare Extension"):
        app.channel("web")
    assert isinstance(app.channels()["web"], Extension)


def test_the_app_wide_ui_setters_are_gone():
    """Removed, not deprecated: the web channel is configured through WebChannel only."""
    for name in ("set_title", "set_welcome", "set_conversation_starters", "set_themes"):
        assert not hasattr(rb2.RagbitsApp, name)
    assert not hasattr(rb2.RagbitsApp, "set_frontend") and not hasattr(rb2.RagbitsApp, "frontend_dir")
    assert not hasattr(rb2.create_app(), "ui")
    with pytest.raises(TypeError):
        rb2.create_app(title="Travel")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        rb2.RagbitsApp(ui=rb2.UIConfig())  # type: ignore[call-arg]


def test_app_agent_registers_per_app_not_globally():
    app = rb2.create_app()

    @app.agent(name="mine")
    async def mine(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    assert set(app.agents()) == {"mine"}
    assert "mine" not in rb2.create_app().agents()  # no process-global leakage

    with pytest.raises(ValueError, match="already registered"):

        @app.agent(name="mine")
        async def other(user_input, agui_history, agent_history, user_context, settings):
            yield  # pragma: no cover


def test_app_agent_registers_a_handler_and_chains():
    async def mine(user_input, agui_history, agent_history, user_context, settings):
        yield  # pragma: no cover

    app = rb2.create_app()
    assert app.agent(name="mine", handler=mine).add_channel(WebChannel().set_title("Mine")) is app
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
    app = web_app()  # /api/config is the web channel's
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
    app = rb2.create_app().add_channel(WebChannel().set_welcome(title="Hello").set_conversation_starters(["start"]))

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


# --- UI configuration validation: constructor and setters agree --------------------------------


def test_ui_config_defaults_are_unchanged():
    ui = rb2.UIConfig()
    assert ui.themes == ["deepsense", "deepsense-dark", "deepsense-system", "default"]
    assert ui.default_theme == "deepsense"
    assert ui.to_payload()["themes"] == {"available": ui.themes, "default": "deepsense"}


@pytest.mark.parametrize("starters", ["hello", b"hello", {"hello"}, 3])
def test_a_bare_string_of_starters_is_refused_everywhere(starters):
    with pytest.raises(TypeError, match="sequence of strings"):
        rb2.UIConfig(conversation_starters=starters)
    web = WebChannel().set_conversation_starters(["Hi"])
    with pytest.raises(TypeError, match="sequence of strings"):
        web.set_conversation_starters(starters)
    assert web.ui.conversation_starters == ["Hi"]


@pytest.mark.parametrize(
    ("themes", "default", "error", "message"),
    [
        ("deepsense", None, TypeError, "sequence of strings"),
        ([], None, ValueError, "at least one theme"),
        (["deepsense", " "], None, ValueError, r"themes\[1\]"),
        (["deepsense", 1], None, TypeError, r"themes\[1\]"),
        (["deepsense"], "ragbits", ValueError, "not in"),
        (["deepsense"], 1, TypeError, "default"),
    ],
)
def test_invalid_themes_fail_alike_in_the_constructor_and_the_setter(themes, default, error, message):
    with pytest.raises(error, match=message):
        rb2.UIConfig(themes=themes, default_theme=default)
    web = WebChannel()
    with pytest.raises(error, match=message):
        web.set_themes(themes, default=default)
    assert web.ui.themes == ["deepsense", "deepsense-dark", "deepsense-system", "default"]
    assert web.ui.default_theme == "deepsense"


def test_the_constructor_copies_sequences_and_defaults_to_the_first_theme():
    themes = ("acme", "acme-dark")
    starters = ("one", "two")
    ui = rb2.UIConfig(themes=themes, conversation_starters=starters)
    assert ui.themes == ["acme", "acme-dark"] and ui.default_theme == "acme"
    assert ui.conversation_starters == ["one", "two"]
    payload = ui_payload(rb2.create_app().add_channel(WebChannel(ui=ui)))
    assert payload["conversation_starters"] == ["one", "two"]
    assert payload["themes"] == {"available": ["acme", "acme-dark"], "default": "acme"}


@pytest.mark.parametrize(("logo", "error"), [("  ", ValueError), (3, TypeError)])
def test_an_invalid_logo_is_refused_everywhere(logo, error):
    with pytest.raises(error):
        rb2.UIConfig(logo_url=logo)
    web = WebChannel().set_logo("brand/logo.svg")
    with pytest.raises(error):
        web.set_logo(logo)
    assert web.ui.logo_url == "brand/logo.svg"


def test_text_fields_must_be_strings():
    with pytest.raises(TypeError, match="title"):
        rb2.UIConfig(title=3)
    with pytest.raises(TypeError, match="welcome_message"):
        rb2.UIConfig(welcome_message=["hi"])
    web = WebChannel().set_welcome(title="Hello", message="There")
    with pytest.raises(TypeError, match="message"):
        web.set_welcome(title="Other", message=3)
    assert (web.ui.welcome_title, web.ui.welcome_message) == ("Hello", "There")
    with pytest.raises(TypeError, match="title"):
        web.set_title(3)


def test_web_channel_requires_a_ui_config():
    with pytest.raises(TypeError, match="UIConfig"):
        WebChannel(ui={"themes": ["deepsense"]})


def test_a_field_assigned_after_construction_is_checked_when_serialized():
    web = WebChannel()
    web.ui.conversation_starters = "hello"
    with pytest.raises(TypeError, match="sequence of strings"):
        web.ui_payload()
    web.ui.conversation_starters = []
    web.ui.default_theme = "missing"
    with pytest.raises(ValueError, match="not in"):
        web.ui_payload()
