"""Core imports without any agent SDK or adapter installed.

The adapter seam ("core knows adapters, never SDKs") is enforced structurally: ``ragbits`` declares no
SDK dependency, and this test proves the whole core import graph — ``ragbits``, ``rb2.serve``,
``rb2.history`` — never reaches for an SDK or an adapter distribution. The workspace venv has them
all installed, so absence is simulated with an import-blocking finder in a fresh interpreter (the
same honest-proof pattern as ``test_annotations_optional``).
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

BLOCKED_PREFIXES = (
    # the three SDKs (and their client libs' top-level packages)
    "pydantic_ai",
    "agents",
    "claude_agent_sdk",
    "openai",
    "anthropic",
    "langgraph",
    "langchain_core",
    # ragbits v1: core is the v2 serving layer and must never reach back into v1
    "ragbits",
    # the auth capability: core resolves identity through rb2.serve.identity and the Extension
    # seam, never by importing a sign-in provider
    "rb2.auth",
    # adapter distributions — core must resolve them only through entry points, on demand
    "rb2.adapters.pydantic",
    "rb2.adapters.claude",
    "rb2.adapters.openai",
    "rb2.adapters.ragbits",
    "rb2.adapters.langgraph",
)


def test_core_imports_without_sdks_or_adapters():
    script = textwrap.dedent(
        f"""
        import sys
        import importlib.abc

        BLOCKED = {BLOCKED_PREFIXES!r}

        class _Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):
                if any(name == p or name.startswith(p + ".") for p in BLOCKED):
                    raise ImportError(name + " blocked: core must not import SDKs, adapters or auth")
                return None

        sys.meta_path.insert(0, _Block())

        import rb2
        import rb2.serve
        import rb2.core
        import rb2.history
        import rb2.demo
        assert not rb2.demo.build_adapters()
        import rb2.history.stores  # pure-Postgres codecs, no SDK
        import rb2.core.identity      # the seam itself must not reach for a provider
        import rb2.serve.identity     # nor the HTTP dependency over it
        import rb2.serve.launcher
        from rb2.core.registration import adapter_module

        # resolving a framework whose adapter can't import fails as ImportError, not a crash;
        # a framework with no entry point at all must fail with the actionable install hint
        try:
            adapter_module("pydantic_ai")
        except ImportError:
            pass
        else:
            raise SystemExit("adapter_module should not resolve a blocked adapter")
        try:
            adapter_module("no_such_framework")
        except ImportError as exc:
            assert "rb2.adapters" in str(exc), exc
        else:
            raise SystemExit("unknown framework should not resolve")
        print("CORE-CLEAN")
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "CORE-CLEAN" in result.stdout


def test_ragbits_adapter_boot_does_not_import_ragbits():
    """Loading the ``ragbits_chat`` extension must not drag upstream ragbits into a server that never uses it.

    The development workspace installs ``rb2-adapters-ragbits``, and
    ``discover_extensions()`` loads every installed ``rb2.extensions`` entry point at *every*
    server boot. An eager import in the adapter package's ``__init__`` would therefore pull ragbits
    — and LiteLLM behind it — into the import graph of servers that have nothing to do with v1.
    The package keeps every export lazy (PEP 562) to prevent that; this is the guard.
    """
    script = textwrap.dedent(
        """
        import sys
        from rb2.core.extension import discover_extensions

        extensions = discover_extensions()
        assert "ragbits_chat" in extensions, "the ragbits adapter's extension is not installed"

        # v1 ragbits is its own top-level package, ``ragbits``; v2 is ``rb2``.
        leaked = sorted(m for m in sys.modules if m == "ragbits" or m.startswith("ragbits."))
        if leaked:
            raise SystemExit("discovering extensions imported ragbits: " + ", ".join(leaked))
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


#: Every feature distribution that plugs into core. None of them authenticates anyone, so none of
#: them has any business importing the auth package.
EXTENSION_DISTRIBUTIONS = (
    "rb2.analytics",
    "rb2.annotations",
    "rb2.bugreports",
    "rb2.connections",
    "rb2.feedback",
    "rb2.settings",
    "rb2.skills",
    "rb2.adapters.pydantic",
)


def test_extensions_import_without_the_auth_package():
    """No extension may reach for ``rb2.auth`` to find out who is calling.

    This is the test that answers the question the seam was built for. Six distributions once
    imported ``rb2.auth`` for ``get_principal``, ``Principal`` and ``auth_disabled`` — none of
    them for Google OAuth2, which is all that package actually is. They read
    :mod:`rb2.serve.identity` now, and a seventh extension that copies the old habit turns this red
    instead of quietly deepening the coupling.

    ``rb2.auth`` is installed in this workspace, so its absence is simulated with an
    import-blocking finder in a fresh interpreter — the same honest-proof pattern as
    :func:`test_core_imports_without_sdks_or_adapters` above.
    """
    script = textwrap.dedent(
        f"""
        import importlib
        import importlib.abc
        import sys

        class _Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):
                if name == "rb2.auth" or name.startswith("rb2.auth."):
                    raise ImportError(
                        name + " blocked: an extension must resolve identity through rb2.serve.identity"
                    )
                return None

        sys.meta_path.insert(0, _Block())

        for distribution in {EXTENSION_DISTRIBUTIONS!r}:
            importlib.import_module(distribution)
        print("EXTENSIONS-CLEAN")
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "EXTENSIONS-CLEAN" in result.stdout


def test_a_server_boots_with_no_identity_extension_installed():
    """Uninstalling the auth package must leave a server that still starts.

    The seam is only real if the thing behind it is genuinely removable: no ``/api/auth/*`` routes,
    no ``auth/*`` tables, and conversation reads requiring launcher identity when no
    sign-in provider is installed — rather than an ImportError at boot.
    """
    script = textwrap.dedent(
        """
        import importlib.abc
        import sys

        class _Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):
                if name == "rb2.auth" or name.startswith("rb2.auth."):
                    # ModuleNotFoundError with `name` set is what an actually-uninstalled
                    # distribution raises, and it is what discover_extensions() skips a stale
                    # entry point on. Simulating "not installed" with anything else would test
                    # a failure mode uninstalling cannot produce.
                    raise ModuleNotFoundError(name + " blocked", name=name)
                return None

        sys.meta_path.insert(0, _Block())

        from fastapi.testclient import TestClient
        from rb2.serve.app import build_fastapi_app

        # The web channel serves /api/config and the SPA; identity is what is absent here.
        from rb2.web import WebChannel

        app = build_fastapi_app(adapters={}, extensions={"web": WebChannel().extension()})
        with TestClient(app) as client:
            # Without an identity extension the launcher still authenticates requests.
            assert client.get("/api/conversations").status_code == 401
            # The sharing routes are not here at all: they belong to rb2-shares, which this
            # pinned extension set does not install. They used to 401 from core.
            assert client.get("/api/conversations/shares", params={"conversation_id": "x"}).status_code == 404
            # The auth routes are gone with the package that contributed them.
            assert client.get("/api/auth/user").status_code == 404
            assert client.get("/api/config").json()["authentication"]["authority"] == "launcher"
        print("NO-IDENTITY-OK")
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "NO-IDENTITY-OK" in result.stdout


#: Top-level packages core is allowed to import at module scope, and why each is available.
#:
#: Every entry is either declared in ``core/rb2/pyproject.toml`` or guaranteed by something
#: that is. Adding a module-scope import of anything else means core needs a dependency it does
#: not declare — which works in this workspace (a sibling package supplies it) and fails for
#: anyone who installs ``ragbits`` on its own.
CORE_RUNTIME_IMPORTS = {
    # declared by ragbits
    "rb2.db": "rb2-db",
    "dotenv": "python-dotenv",
    "cryptography": "cryptography",
    "ag_ui": "ag-ui-protocol",
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "httpx": "httpx",
    # guaranteed by fastapi, which is declared
    "pydantic": "fastapi",
    "starlette": "fastapi",
}


def _module_scope_imports(path) -> set[str]:
    """Top-level packages this file imports *when it is loaded*.

    Only module-scope statements count, and ``if TYPE_CHECKING:`` blocks are skipped: neither a
    lazy import inside a function (how core reaches adapters) nor an annotation-only import can
    fail at install time, which is the failure this is looking for.
    """
    import ast

    tops: set[str] = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.If):
            continue  # `if TYPE_CHECKING:` and friends — not executed at import
        if isinstance(node, ast.Import):
            tops.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            tops.add(node.module.split(".")[0])
    return tops


def test_core_imports_nothing_it_does_not_declare():
    """Core must be installable on its own.

    The seam moved the launcher-token verifier into ``rb2.serve.launcher``, which imports
    ``cryptography`` at module scope — and core did not declare it. Nothing failed: ``rb2-auth``
    declared it, so the workspace venv had it, and even the import-blocking test above passed
    because it blocks ``rb2.auth`` and not the dependency ``rb2.auth`` was quietly supplying.
    A ``pip install rb2`` could not have booted.

    So this checks the declaration, not the environment: any module-scope import core gains has to
    be a package core (or something core declares) actually brings with it.
    """
    import pathlib
    import sys

    root = pathlib.Path(__file__).resolve().parent.parent / "core/rb2/src/rb2"
    assert root.is_dir(), root

    undeclared: dict[str, set[str]] = {}
    for path in sorted(root.rglob("*.py")):
        for top in _module_scope_imports(path):
            if top in sys.stdlib_module_names or top == "rb2" or top in CORE_RUNTIME_IMPORTS:
                continue
            undeclared.setdefault(top, set()).add(str(path.relative_to(root)))

    assert not undeclared, (
        "core imports these at module scope without rb2 declaring them (or CORE_RUNTIME_IMPORTS "
        f"vouching for them): { {k: sorted(v) for k, v in undeclared.items()} }. Add the "
        "dependency to core/rb2/pyproject.toml, make the import lazy, or record why it is "
        "already guaranteed."
    )

    # ...and the allowlist is not allowed to drift from the file it claims to mirror. Without
    # this the table above could vouch for a dependency nobody declares, which is the original
    # bug wearing a different hat. (Regex, not tomllib: this suite runs on 3.10.)
    import re

    pyproject = (root.parents[1] / "pyproject.toml").read_text()
    block = re.search(r"^dependencies = \[(.*?)^\]", pyproject, re.S | re.M)
    assert block, "could not find ragbits's dependencies block"
    declared = set(re.findall(r'"([A-Za-z0-9_.-]+)', block.group(1)))
    vouched = {dist for dist in CORE_RUNTIME_IMPORTS.values() if dist != "fastapi"} | {"fastapi"}
    missing = sorted(vouched - declared)
    assert not missing, (
        f"CORE_RUNTIME_IMPORTS names {missing} as core dependencies, but core/rb2/pyproject.toml does not declare them"
    )


def test_importing_the_serve_module_never_builds_an_app(tmp_path):
    """Importing ``rb2.serve.app`` must not construct a server.

    ``NoAuthProvider``'s origin refusal is exactly such an error, so it is what this test uses: with
    ``RAGBITS_AUTH_DISABLED`` set on a reachable ``http://`` origin the import must still succeed and
    only the explicit build may raise. A fresh interpreter, because the failure is import-time and
    this suite imported the module long ago under a benign environment.
    """
    env = {
        **os.environ,
        "RAGBITS_AUTH_DISABLED": "1",
        "BASE_URL": "http://staging.internal:8100",
        "RAGBITS_DB_PATH": str(tmp_path / "unused.redb"),
    }
    script = textwrap.dedent(
        """
        import sys

        from rb2.serve.app import build_fastapi_app   # must not raise

        assert not hasattr(sys.modules["rb2.serve.app"], "app"), (
            "importing rb2.serve.app built an app eagerly"
        )
        try:
            build_fastapi_app(adapters={})
        except RuntimeError as exc:
            assert "RAGBITS_AUTH_DISABLED" in str(exc), exc
        else:
            raise SystemExit("the escape hatch should refuse a reachable http:// origin")
        print("LAZY-APP-OK")
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "LAZY-APP-OK" in result.stdout


def test_native_workspace_excludes_v1_dependencies():
    """Check transitive dependencies as well as direct requirements, without installing them."""
    requirements = subprocess.check_output(
        [
            "uv",
            "export",
            "--frozen",
            "--package",
            "ragbits-workspace",
            "--no-dev",
            "--no-hashes",
            "--no-annotate",
            "--no-header",
        ],
        cwd=Path(__file__).resolve().parents[1],
        text=True,
    ).splitlines()
    assert "-e ./core/rb2" in requirements
    assert not any(
        line.startswith(("litellm==", "ragbits-core==", "ragbits-agents==", "ragbits-chat=="))
        or "rb2-adapters-ragbits" in line
        for line in requirements
    )
