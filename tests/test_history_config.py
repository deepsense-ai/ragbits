"""Pure tests for the env-reader modules ``history.config`` and ``core.config`` (no DB, no network).

Every reader is ``os.getenv`` plus a clamp or a fallback, so each gets: unset → documented default,
an explicit valid value, a malformed value → default, and the clamp edges.
"""

from __future__ import annotations

from pathlib import Path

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
    every layer, and `history.config` re-exports them (@nb/adr/0045)."""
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
