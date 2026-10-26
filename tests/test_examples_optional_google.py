"""Every example that calls Google optional must actually start without it.

Four of the five did not. They declared the connection unconditionally, and the framework validates
each declared connection at boot — so `uv run examples/<x>/server.py` with no GOOGLE_CLIENT_ID died
with `connection 'google-calendar' failed validation` before serving anything, while the file's own
comment called the capability optional.

This is a source-shape test rather than a boot test on purpose: booting five servers costs a minute
and needs free ports, and the defect is structural — the declaration sitting at module scope instead
of behind the configured check. Reading the source catches it in milliseconds and points at the line.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"

#: Examples that declare a Google connection and document it as optional.
OPTIONAL_GOOGLE = ["pydantic_travel", "openai_travel", "claude_travel", "trip_concierge"]


def _app_file(name: str) -> Path:
    """The file that builds the example's application: `server.py`, or the `agent.py` it imports."""
    server = EXAMPLES / name / "server.py"
    return server if "create_app()" in server.read_text() else EXAMPLES / name / "agent.py"


def _module(name: str) -> ast.Module:
    return ast.parse(_app_file(name).read_text())


def _calls_at_module_scope(tree: ast.Module, func: str) -> bool:
    """Whether `func(...)` is called from a top-level statement — i.e. unconditionally at import."""
    for node in tree.body:
        if isinstance(node, ast.If | ast.Try):
            continue  # guarded: that is the shape we want
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call):
                target = inner.func
                name = getattr(target, "id", None) or getattr(target, "attr", None)
                if name == func:
                    return True
    return False


@pytest.mark.parametrize("example", OPTIONAL_GOOGLE)
def test_the_google_connection_is_declared_only_when_google_is_configured(example):
    """`connections()` must not run at import: the boot-time validation it feeds is what refuses to
    start a server whose declared OAuth2 resolver has no client_id/client_secret."""
    tree = _module(example)

    assert not _calls_at_module_scope(tree, "connections"), (
        f"{example}/{_app_file(example).name} declares its connection catalog unconditionally, so the server cannot "
        "start without GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET — guard it with `if GOOGLE_CONFIGURED:`"
    )


@pytest.mark.parametrize("example", OPTIONAL_GOOGLE)
def test_the_example_checks_whether_google_is_configured(example):
    """The other half: guarding on something that is not the credentials would pass the check above
    while still failing at boot."""
    source = _app_file(example).read_text()

    assert "google_client_id()" in source and "google_client_secret()" in source, (
        f"{example}/{_app_file(example).name} must decide on the real credentials "
        "(rb2.connections.config.google_client_id / google_client_secret), since those are what "
        "the resolver validates against"
    )


@pytest.mark.parametrize("example", OPTIONAL_GOOGLE)
def test_the_credentials_come_from_the_connections_package(example):
    """A *connection*'s credentials are the connections package's, not the sign-in package's.

    These examples read `google_client_id`/`google_client_secret` to decide whether to declare a
    Google **Calendar connection** — nothing to do with signing a user in. Borrowing the accessor
    from `rb2.auth` is what made half the workspace depend on a Google OAuth2 sign-in package it
    never called, which the identity seam exists to undo (ADR 0039); `rb2.connections.config`
    owns these now. The examples are the shipped reference, so an example that reaches back into
    `rb2.auth` for them teaches the habit the seam removed.
    """
    imports = {
        f"{node.module}.{alias.name}"
        for node in ast.walk(_module(example))
        if isinstance(node, ast.ImportFrom) and node.module
        for alias in node.names
    }
    borrowed = sorted(i for i in imports if i.startswith("rb2.auth.") and "google_client" in i)

    assert not borrowed, (
        f"{example}/{_app_file(example).name} imports {borrowed} — a connection's client credentials come from "
        "rb2.connections.config, not from the sign-in package"
    )


def test_every_name_an_example_imports_from_a_ragbits_package_exists():
    """The shape tests above never import an example, so a `from ragbits_x import name` naming something
    the package does not export slipped through once (`rb2.slack.slack_client_credentials`) and
    surfaced as an ImportError at `mise run dev`. Resolve every such import for real."""
    import importlib

    missing: list[str] = []
    for server in sorted(EXAMPLES.glob("*/server.py")):
        for node in ast.walk(ast.parse(server.read_text())):
            if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
                continue
            if node.module.split(".")[0] not in ("rb2", *_RAGBITS_DISTRIBUTIONS):
                continue
            module = importlib.import_module(node.module)
            for alias in node.names:
                if not hasattr(module, alias.name):
                    missing.append(f"{server.parent.name}: from {node.module} import {alias.name}")
    assert missing == []


#: First-party import packages an example may import from (the workspace's distributions).
_RAGBITS_DISTRIBUTIONS = (
    "rb2.auth",
    "rb2.connections",
    "rb2.slack",
    "rb2.shares",
    "rb2.feedback",
    "rb2.settings",
    "rb2.bugreports",
    "rb2.otel",
    "rb2.annotations",
    "rb2.analytics",
    "rb2.adapters.pydantic",
    "rb2.adapters.claude",
    "rb2.adapters.openai",
    "rb2.adapters.ragbits",
    "rb2.db",
)
