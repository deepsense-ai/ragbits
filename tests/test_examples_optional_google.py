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
OPTIONAL_GOOGLE = ["pydantic_travel", "openai_travel", "claude_travel", "ragbits_travel", "trip_concierge"]


def _module(name: str) -> ast.Module:
    return ast.parse((EXAMPLES / name / "server.py").read_text())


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
        f"{example}/server.py declares its connection catalog unconditionally, so the server cannot "
        "start without GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET — guard it with `if GOOGLE_CONFIGURED:`"
    )


@pytest.mark.parametrize("example", OPTIONAL_GOOGLE)
def test_the_example_checks_whether_google_is_configured(example):
    """The other half: guarding on something that is not the credentials would pass the check above
    while still failing at boot."""
    source = (EXAMPLES / example / "server.py").read_text()

    assert "google_client_id()" in source and "google_client_secret()" in source, (
        f"{example}/server.py must decide on the real credentials "
        "(rb2.connections.config.google_client_id / google_client_secret), since those are what "
        "the resolver validates against"
    )


@pytest.mark.parametrize("example", OPTIONAL_GOOGLE)
def test_the_credentials_come_from_the_connections_package(example):
    """A *connection*'s credentials are the connections package's, not the sign-in package's.

    These examples read `google_client_id`/`google_client_secret` to decide whether to declare a
    Google **Calendar connection** — nothing to do with signing a user in. Borrowing the accessor
    from `rb2.auth` is what made half the workspace depend on a Google OAuth2 sign-in package it
    never called, which the identity seam exists to undo (@nb/task/0059); `rb2.connections.config`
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
        f"{example}/server.py imports {borrowed} — a connection's client credentials come from "
        "rb2.connections.config, not from the sign-in package"
    )
