"""Types named in public signatures are importable, and those signatures resolve.

A public method whose annotation names a type only a private module defines cannot be
annotated against by a caller, and ``typing.get_type_hints`` on it raises ``NameError`` when the
name was imported under ``TYPE_CHECKING``. These tests pin both halves for the application
object, and that resolving them did not cost ``import rb2`` its laziness or tie ``rb2.web``
back to ``rb2.serve``.
"""

from __future__ import annotations

import inspect
import subprocess
import sys
import textwrap
import typing

import pytest
import rb2
import rb2.adapter
import rb2.ext.channel
import rb2.serve
from rb2.core.background import TaskWork
from rb2.core.extension import ExtensionRoster, RestPlacement
from rb2.core.persistence import PersistencePolicy, TurnRecord
from rb2.core.registration import Registration
from rb2.core.runtime import AgentRuntime, TurnHandle
from rb2.history.memory_journal import PayloadCipher
from rb2.serve.application import Disabled, FeatureEntry, FeatureFlagged, InDebug, RagbitsApp
from rb2.serve.mounts import LifespanFactory, Mount, StaticSite


@pytest.mark.parametrize(
    ("namespace", "name", "expected"),
    [
        (rb2, "FeatureEntry", FeatureEntry),
        (rb2, "Disabled", Disabled),
        (rb2, "FeatureFlagged", FeatureFlagged),
        (rb2, "InDebug", InDebug),
        (rb2, "Registration", Registration),
        (rb2, "ExtensionRoster", ExtensionRoster),
        (rb2, "RestPlacement", RestPlacement),
        (rb2, "PersistencePolicy", PersistencePolicy),
        (rb2, "TurnRecord", TurnRecord),
        (rb2, "PayloadCipher", PayloadCipher),
        (rb2, "TaskWork", TaskWork),
        (rb2.adapter, "ExtensionRoster", ExtensionRoster),
        (rb2.ext.channel, "TurnHandle", TurnHandle),
        (rb2.serve, "Mount", Mount),
        (rb2.serve, "StaticSite", StaticSite),
        (rb2.serve, "LifespanFactory", LifespanFactory),
    ],
)
def test_signature_types_are_exported(namespace, name, expected):
    assert name in namespace.__all__
    assert getattr(namespace, name) is expected


def _public_methods(cls: type) -> list[tuple[str, typing.Any]]:
    return [(name, member) for name, member in inspect.getmembers(cls, inspect.isfunction) if not name.startswith("_")]


@pytest.mark.parametrize(("name", "method"), _public_methods(RagbitsApp))
def test_every_public_ragbits_app_method_resolves(name, method):
    typing.get_type_hints(method, include_extras=True)


@pytest.mark.parametrize("function", [rb2.disabled, rb2.behind_feature_flag, rb2.in_debug, rb2.create_app])
def test_application_functions_resolve(function):
    typing.get_type_hints(function, include_extras=True)


def test_resolved_hints_name_the_exported_types():
    options = typing.get_type_hints(rb2.ServeOptions)
    assert typing.get_args(options["persistence_policy"])[0] is rb2.PersistencePolicy
    assert typing.get_args(options["memory_cipher"])[0] is rb2.PayloadCipher
    fastapi_hints = typing.get_type_hints(RagbitsApp.fastapi)
    assert typing.get_args(fastapi_hints["persistence_policy"])[0] is rb2.PersistencePolicy
    assert typing.get_args(typing.get_args(fastapi_hints["rosters"])[0])[1] is rb2.ExtensionRoster
    configure_hints = typing.get_type_hints(RagbitsApp.configure)
    assert typing.get_args(configure_hints["features"])[0] == rb2.FeatureEntry
    assert typing.get_type_hints(RagbitsApp.agents)["return"] == dict[str, rb2.Registration]
    assert typing.get_type_hints(AgentRuntime.run_turn)["return"] is rb2.ext.channel.TurnHandle


def _fresh(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", textwrap.dedent(script)], capture_output=True, text=True)


def test_root_package_stays_lazy():
    result = _fresh(
        """
        import sys
        import rb2

        loaded = [name for name in ("fastapi", "rb2.serve", "rb2.web") if name in sys.modules]
        assert not loaded, loaded
        rb2.FeatureEntry, rb2.PersistencePolicy, rb2.Registration
        print("LAZY-OK")
        """
    )
    assert result.returncode == 0, result.stderr
    assert "LAZY-OK" in result.stdout


@pytest.mark.parametrize("first", ["rb2.web", "rb2.serve", "rb2.serve.application"])
def test_either_import_order_resolves(first):
    """``rb2.serve.application`` names ``WebChannel`` at runtime; ``rb2.web`` must not re-enter it."""
    result = _fresh(
        f"""
        import importlib
        import sys
        import typing

        importlib.import_module({first!r})
        if {first!r} == "rb2.web":
            assert "rb2.serve.application" not in sys.modules
        from rb2.core.extension import Extension
        from rb2.serve.application import RagbitsApp
        from rb2.web import WebChannel

        assert typing.get_type_hints(RagbitsApp.channels)["return"] == dict[str, WebChannel | Extension]
        print("ORDER-OK")
        """
    )
    assert result.returncode == 0, result.stderr
    assert "ORDER-OK" in result.stdout
