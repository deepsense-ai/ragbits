"""Core imports without any agent SDK or adapter installed.

The adapter seam ("core knows adapters, never SDKs") is enforced structurally: ``ragbits`` declares no
SDK dependency, and this test proves the whole core import graph — ``ragbits``, ``rb2.serve``,
``rb2.history`` — never reaches for an SDK or an adapter distribution. The workspace venv has them
all installed, so absence is simulated with an import-blocking finder in a fresh interpreter (the
same honest-proof pattern as ``test_annotations_optional``).
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

BLOCKED_PREFIXES = (
    # the three SDKs (and their client libs' top-level packages)
    "pydantic_ai",
    "agents",
    "claude_agent_sdk",
    "openai",
    "anthropic",
    # adapter distributions — core must resolve them only through entry points, on demand
    "rb2.adapters.pydantic",
    "rb2.adapters.claude",
    "rb2.adapters.openai",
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
                    raise ImportError(name + " blocked: core must not import SDKs or adapters")
                return None

        sys.meta_path.insert(0, _Block())

        import rb2
        import rb2.serve
        import rb2.history
        import rb2.history.stores  # pure-Postgres codecs, no SDK
        from rb2.serve.registration import adapter_module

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
