"""Every installed extension and channel conforms to the mechanism's rules (ADR 0257).

One parametrised case per entry point, so a new extension is checked the moment it is installed —
the rules themselves live in ``rb2.ext.testing.conformance``.
"""

from __future__ import annotations

import pytest
from rb2.ext import Extension, ExtensionSource
from rb2.ext.testing import conformance, installed_factories

INSTALLED = installed_factories()


def _channel_extension(factory):
    """A channel entry point may build a channel configuration (``WebChannel``) rather than an
    extension; its extension is what conformance reads."""
    built = factory()
    if isinstance(built, (Extension, ExtensionSource)):
        return built
    return built.extension()


@pytest.mark.parametrize(("group", "name", "factory"), INSTALLED, ids=[f"{g}:{n}" for g, n, _ in INSTALLED])
def test_installed_entry_point_conforms(group, name, factory):
    target = factory if group == "rb2.extensions" else (lambda: _channel_extension(factory))
    assert conformance(target, entry_point=name) == []


def test_every_shipped_extension_is_checked():
    names = {name for group, name, _ in INSTALLED if group == "rb2.extensions"}
    assert {"connections", "memory", "skills", "feedback", "shares"} <= names
    assert {name for group, name, _ in INSTALLED if group == "rb2.channels"} >= {"web", "slack"}
