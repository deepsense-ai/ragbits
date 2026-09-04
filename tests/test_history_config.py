"""Pure tests for the env-reader modules ``history.config`` and ``core.config`` (no DB, no network).

Every reader is ``os.getenv`` plus a clamp or a fallback, so each gets: unset → documented default,
an explicit valid value, a malformed value → default, and the clamp edges.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

import pytest
from rb2 import config as ragbits_config
from rb2.core import config as serve_config
from rb2.core.registration import clear_registry, init_agent
from rb2.history import config as history_config

HISTORY_VARS = (
    "RAGBITS_TENANT_ID",
    "RAGBITS_INSTANCE_ID",
    "RAGBITS_REPLICATION_DRAIN_INTERVAL_S",
    "RAGBITS_CONVERSATION_LEASE_TTL_S",
    "RAGBITS_REPLICATION_SHUTDOWN_DRAIN_S",
    "RAGBITS_EVICTION_IDLE_DAYS",
    "RAGBITS_EVICTION_SWEEP_INTERVAL_S",
)
SERVE_VARS = ("AGUI_AGENT", "RAGBITS_FRONTEND_DIST", "AGUI_HOST", "AGUI_PORT", "AGUI_UDS", "RAGBITS_MAX_REQUEST_BYTES")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test from a bare environment and skip the ``.env`` lookup — ``load_env`` memoizes on
    the module global, so a real ``.env`` at the repo root would otherwise leak values into the defaults.

    The global lives in :mod:`rb2.config` now: env loading and the tenancy defaults are shared by
    every layer, and `history.config` re-exports them (ADR 0039)."""
    for name in HISTORY_VARS + SERVE_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ragbits_config, "_ENV_LOADED", True)


# --- load_env -------------------------------------------------------------------------------------


def test_load_env_runs_dotenv_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(ragbits_config, "load_dotenv", lambda override: calls.append(override))
    monkeypatch.setattr(ragbits_config, "_ENV_LOADED", False)

    # Reached through history.config's re-export, which is how most of the tree still calls it.
    history_config.load_env()
    history_config.load_env()

    assert calls == [False]  # one call, shell-exported values win over the file
    assert ragbits_config._ENV_LOADED is True


# --- history.config: strings ----------------------------------------------------------------------


def test_default_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    assert history_config.default_tenant() == "demo-tenant"
    monkeypatch.setenv("RAGBITS_TENANT_ID", "acme")
    assert history_config.default_tenant() == "acme"


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, "local"), ("", "local"), ("   ", "local"), (" agent-7 ", "agent-7")]
)
def test_instance_id(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: str) -> None:
    if raw is not None:
        monkeypatch.setenv("RAGBITS_INSTANCE_ID", raw)
    assert history_config.instance_id() == expected


# --- history.config: _float_env and the clamped readers -------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, 1.5), ("", 1.5), ("  ", 1.5), ("2.25", 2.25), (" 3 ", 3.0), ("abc", 1.5)]
)
def test_float_env(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float) -> None:
    if raw is not None:
        monkeypatch.setenv("X_FLOAT", raw)
    else:
        monkeypatch.delenv("X_FLOAT", raising=False)
    assert history_config._float_env("X_FLOAT", 1.5) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 5.0), ("2.5", 2.5), ("0", 0.1), ("-4", 0.1), ("nope", 5.0)],
)
def test_replication_drain_interval_s(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float) -> None:
    if raw is not None:
        monkeypatch.setenv("RAGBITS_REPLICATION_DRAIN_INTERVAL_S", raw)
    assert history_config.replication_drain_interval_s() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 120), ("45", 45), ("45.9", 45), ("0", 1), ("-10", 1), ("99999", 3600), ("later", 120)],
)
def test_conversation_lease_ttl_s(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: int) -> None:
    if raw is not None:
        monkeypatch.setenv("RAGBITS_CONVERSATION_LEASE_TTL_S", raw)
    value = history_config.conversation_lease_ttl_s()
    assert value == expected
    assert isinstance(value, int)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 20.0), ("7.5", 7.5), ("0", 0.0), ("-1", 0.0), ("soon", 20.0)],
)
def test_replication_shutdown_drain_s(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float) -> None:
    if raw is not None:
        monkeypatch.setenv("RAGBITS_REPLICATION_SHUTDOWN_DRAIN_S", raw)
    assert history_config.replication_shutdown_drain_s() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 300.0), ("60", 60.0), ("1", 1.0), ("0.01", 1.0), ("-5", 1.0), ("often", 300.0)],
)
def test_eviction_sweep_interval_s(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float) -> None:
    if raw is not None:
        monkeypatch.setenv("RAGBITS_EVICTION_SWEEP_INTERVAL_S", raw)
    assert history_config.eviction_sweep_interval_s() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("", None), ("   ", None), ("never", None), ("0", 0.0), ("0.5", 0.5), ("14", 14.0), ("-3", 0.0)],
)
def test_eviction_idle_days(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None) -> None:
    if raw is not None:
        monkeypatch.setenv("RAGBITS_EVICTION_IDLE_DAYS", raw)
    assert history_config.eviction_idle_days() == expected


# --- serve.config ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [(None, 10, False), ("42", 42, False), ("1", 1, False), ("0", 10, True), ("-3", 10, True), ("ten", 10, True)],
)
def test_int_env(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str | None, expected: int, warns: bool
) -> None:
    if raw is not None:
        monkeypatch.setenv("X_INT", raw)
    else:
        monkeypatch.delenv("X_INT", raising=False)
    with caplog.at_level("WARNING", logger="serve"):
        assert serve_config._int_env("X_INT", 10, minimum=1) == expected
    assert ("ignoring malformed X_INT" in caplog.text) is warns


def test_max_request_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    assert serve_config.max_request_bytes() == serve_config.DEFAULT_MAX_REQUEST_BYTES
    monkeypatch.setenv("RAGBITS_MAX_REQUEST_BYTES", "1024")
    assert serve_config.max_request_bytes() == 1024


@pytest.fixture
def empty_registry() -> None:
    clear_registry()
    yield
    clear_registry()


def test_default_agent_env_wins(monkeypatch: pytest.MonkeyPatch, empty_registry: None) -> None:
    init_agent(lambda: None, name="registered_one")
    monkeypatch.setenv("AGUI_AGENT", "claude_agent")
    assert serve_config.default_agent() == "claude_agent"


def test_default_agent_first_registration(empty_registry: None) -> None:
    init_agent(lambda: None, name="first")
    init_agent(lambda: None, name="second")
    assert serve_config.default_agent() == "first"


def test_default_agent_demo_fallback(empty_registry: None) -> None:
    assert serve_config.default_agent() == "pydantic_ai"


def test_default_frontend_dir_unset() -> None:
    assert serve_config.default_frontend_dir() is None


def test_default_frontend_dir_empty_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_FRONTEND_DIST", "")
    assert serve_config.default_frontend_dir() is None


def test_default_frontend_dir_without_index_is_ignored(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    monkeypatch.setenv("RAGBITS_FRONTEND_DIST", str(tmp_path))
    with caplog.at_level("WARNING", logger="serve"):
        assert serve_config.default_frontend_dir() is None
    assert "ignoring RAGBITS_FRONTEND_DIST" in caplog.text
    assert "no index.html" in caplog.text


def test_default_frontend_dir_built(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html></html>")
    monkeypatch.setenv("RAGBITS_FRONTEND_DIST", str(tmp_path))
    assert serve_config.default_frontend_dir() == tmp_path


def test_serve_host(monkeypatch: pytest.MonkeyPatch) -> None:
    assert serve_config.serve_host() == "127.0.0.1"
    monkeypatch.setenv("AGUI_HOST", "0.0.0.0")
    assert serve_config.serve_host() == "0.0.0.0"


def test_serve_port(monkeypatch: pytest.MonkeyPatch) -> None:
    assert serve_config.serve_port() == 8100
    monkeypatch.setenv("AGUI_PORT", "9000")
    assert serve_config.serve_port() == 9000


def test_serve_port_malformed_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unlike the history readers, the port has no fallback: a typo fails boot loudly.
    monkeypatch.setenv("AGUI_PORT", "eighty")
    with pytest.raises(ValueError):
        serve_config.serve_port()


@pytest.mark.parametrize(("raw", "expected"), [(None, None), ("", None), ("/run/ragbits.sock", "/run/ragbits.sock")])
def test_serve_uds(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: str | None) -> None:
    if raw is not None:
        monkeypatch.setenv("AGUI_UDS", raw)
    assert serve_config.serve_uds() == expected


def test_shutdown_budget_bounds_uvicorn_only_when_the_environment_states_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The contract puts the exit bound in the environment because only the environment knows it
    (contract/agent-image/v1.md, "The process"). Absent, the server keeps uvicorn's own default —
    this reader must not invent a deadline nobody asked for."""
    monkeypatch.delenv("RAGBITS_SHUTDOWN_BUDGET_S", raising=False)
    assert serve_config.serve_shutdown_kwargs() == {}

    monkeypatch.setenv("RAGBITS_SHUTDOWN_BUDGET_S", "25")
    assert serve_config.serve_shutdown_kwargs() == {"timeout_graceful_shutdown": 25}


def test_a_malformed_shutdown_budget_is_no_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo must not become a deadline: an unreadable value reads as absent, loudly in the log."""
    monkeypatch.setenv("RAGBITS_SHUTDOWN_BUDGET_S", "thirty")
    assert serve_config.serve_shutdown_kwargs() == {}


def test_sse_heartbeat_defaults_on_and_zero_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    """The heartbeat is on by default — a laptop run never notices it, a deployment always needs
    it (idle hops kill silent streams) — and ``0`` is the documented off switch."""
    monkeypatch.delenv("RAGBITS_SSE_HEARTBEAT_S", raising=False)
    assert serve_config.sse_heartbeat_s() == 20.0

    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "5")
    assert serve_config.sse_heartbeat_s() == 5.0

    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "0")
    assert serve_config.sse_heartbeat_s() == 0.0


def test_a_malformed_heartbeat_interval_keeps_the_safe_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unlike the shutdown budget (absent means absent), the safe answer here is the default ON:
    a typo must not silently strip a deployment of the thing keeping its streams alive."""
    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "often")
    assert serve_config.sse_heartbeat_s() == 20.0

    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "-3")
    assert serve_config.sse_heartbeat_s() == 0.0, "negative reads as the off switch, not as a default"


def test_serve_bind_kwargs_defaults_to_tcp() -> None:
    assert serve_config.serve_bind_kwargs() == {"host": "127.0.0.1", "port": 8100}


def test_serve_bind_kwargs_explicit_args_win(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGUI_HOST", "10.0.0.1")
    monkeypatch.setenv("AGUI_PORT", "9000")
    assert serve_config.serve_bind_kwargs(host="0.0.0.0", port=8080) == {"host": "0.0.0.0", "port": 8080}
    # Partial explicit args fill the rest from the environment.
    assert serve_config.serve_bind_kwargs(port=8080) == {"host": "10.0.0.1", "port": 8080}
    assert serve_config.serve_bind_kwargs(host="0.0.0.0") == {"host": "0.0.0.0", "port": 9000}


def test_serve_bind_kwargs_env_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGUI_UDS", "/run/ragbits.sock")
    assert serve_config.serve_bind_kwargs() == {"uds": "/run/ragbits.sock"}
    # An explicit host/port opts out of the environment's socket.
    assert serve_config.serve_bind_kwargs(host="0.0.0.0", port=8080) == {"host": "0.0.0.0", "port": 8080}


def test_serve_bind_kwargs_explicit_socket_wins_over_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGUI_UDS", "/run/env.sock")
    assert serve_config.serve_bind_kwargs(host="0.0.0.0", port=8080, uds="/run/explicit.sock") == {
        "uds": "/run/explicit.sock"
    }


# --- the remaining plain readers -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reader", "var", "default"),
    [
        (history_config.openai_agents_model, "OPENAI_AGENTS_MODEL", "gpt-4o-mini"),
        (history_config.claude_agent_model, "CLAUDE_AGENT_MODEL", "claude-haiku-4-5"),
        (history_config.pydantic_ai_model, "PYDANTIC_AI_MODEL", "openai:gpt-4o-mini"),
    ],
)
def test_model_defaults(monkeypatch: pytest.MonkeyPatch, reader, var: str, default: str) -> None:
    monkeypatch.delenv(var, raising=False)
    assert reader() == default
    monkeypatch.setenv(var, "custom-model")
    assert reader() == "custom-model"


@pytest.mark.parametrize(
    ("url", "token", "expected"),
    [
        (None, None, None),
        ("http://agg:8000/", None, None),
        (None, "tok", None),
        ("  ", "tok", None),
        ("http://agg:8000/", "tok", ("http://agg:8000", "tok")),
        (" http://agg:8000 ", " tok ", ("http://agg:8000", "tok")),
    ],
)
def test_aggregate_target(monkeypatch: pytest.MonkeyPatch, url: str | None, token: str | None, expected) -> None:
    for var, value in (("RAGBITS_AGGREGATE_URL", url), ("RAGBITS_AGGREGATE_TOKEN", token)):
        if value is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, value)
    assert history_config.aggregate_target() == expected


def test_pending_share_ttl_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAGBITS_PENDING_SHARE_TTL_DAYS", raising=False)
    assert serve_config.pending_share_ttl_days() == serve_config.DEFAULT_PENDING_SHARE_TTL_DAYS
    monkeypatch.setenv("RAGBITS_PENDING_SHARE_TTL_DAYS", "7")
    assert serve_config.pending_share_ttl_days() == 7


def test_allowed_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGUI_ALLOWED_ORIGINS", raising=False)
    assert serve_config.allowed_origins() == ["http://localhost:5173", "http://localhost:5175"]
    assert serve_config.cors_origins_defaulted() is True
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", " https://a.example ,, https://b.example ")
    assert serve_config.allowed_origins() == ["https://a.example", "https://b.example"]
    assert serve_config.cors_origins_defaulted() is False
    # An empty value is an answer — "nothing calls me cross-origin" — not the default (ADR 0052).
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    assert serve_config.allowed_origins() == []
    assert serve_config.cors_origins_defaulted() is False


@pytest.mark.parametrize(
    ("base_url", "is_local", "is_insecure"),
    [
        # the default bind, and the localhost family a browser exempts from Secure-cookie rules
        (None, True, False),
        ("http://localhost:5173", True, False),
        ("http://127.0.0.1:8100/travel", True, False),
        ("http://[::1]:8100", True, False),
        ("https://localhost:8100", True, False),
        # the whole loopback range, not .1 alone: a browser trusts all of 127.0.0.0/8, and a server
        # bound to .2 is no more reachable from elsewhere than one bound to .1
        ("http://127.0.0.2:8100", True, False),
        ("http://127.1.2.3:8100", True, False),
        # a deployment: local is False either way, insecure only over plain HTTP
        ("http://staging.internal:8100", False, True),
        ("https://app.example.com", False, False),
        # every interface is not the loopback interface, and a LAN address is reachable by the LAN
        ("http://0.0.0.0:8100", False, True),
        ("http://192.168.1.10:8100", False, True),
        ("http://10.0.0.7:8100", False, True),
        ("http://172.16.0.9:8100", False, True),
        # a lookalike host is not the local one
        ("http://localhost.evil.example", False, True),
        ("http://127.0.0.1.evil.example", False, True),
    ],
)
def test_base_url_locality_and_cookie_safety_are_two_questions(
    monkeypatch: pytest.MonkeyPatch, base_url: str | None, is_local: bool, is_insecure: bool
) -> None:
    """``base_url_is_local`` asks who can reach the server (the CORS guard's question, ADR 0052);
    ``base_url_is_insecure`` asks whether a cookie is safe here (the no-auth hatch's, ADR 0039).
    An ``https://`` deployment separates them: reachable by anyone, but fine for a cookie."""
    for var in ("BASE_URL", "AGUI_HOST", "AGUI_PORT"):
        monkeypatch.delenv(var, raising=False)
    if base_url is not None:
        monkeypatch.setenv("BASE_URL", base_url)

    assert serve_config.base_url_is_local() is is_local
    assert ragbits_config.base_url_is_insecure() is is_insecure


# --- one question, two implementations -----------------------------------------------------------


def test_the_two_locality_judgements_agree() -> None:
    """The launcher asks this same question in Rust, about the chat URL it hands an agent.

    They are coupled in one direction that hurts: the launcher deciding "local" where this side
    decides "not local" exports no ``AGUI_ALLOWED_ORIGINS`` to an agent that then refuses to boot on
    the defaulted allowlist. Rather than restate the cases and hope they stay in step, this reads the
    launcher's own tables and runs them through the Python predicate — so deleting or narrowing a
    case on that side is what fails here, which is the point.
    """
    source = (Path(__file__).resolve().parents[1] / "launcher/ragbits/src/config.rs").read_text()

    def urls(const: str) -> list[str]:
        block = re.search(rf"const {const}: \[&str; \d+\] = \[(.*?)\];", source, re.S)
        assert block is not None, f"{const} is gone from launcher/ragbits/src/config.rs"
        found = re.findall(r'"([^"]+)"', block.group(1))
        assert found, f"{const} is empty"
        return found

    for url in urls("LOCAL_CHAT_URLS"):
        assert ragbits_config._host_is_local(urlparse(url).hostname or "") is True, url
    for url in urls("REACHABLE_CHAT_URLS"):
        assert ragbits_config._host_is_local(urlparse(url).hostname or "") is False, url
