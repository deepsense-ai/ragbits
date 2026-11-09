"""The reference Slack app manifest in the how-to (``docs.old/how-to/channels/slack-app-manifest.yaml``)
is what ``rb2.slack.app_manifest()`` generates for the default app — the drift check: a change to
the generated manifest (an event subscribed, a scope, the agent view) fails here until the copy a
project without the console starts from says the same."""

from __future__ import annotations

from pathlib import Path

import yaml
from rb2.slack.account_link import DEFAULT_USER_SCOPES
from rb2.slack.manifest import DEFAULT_APP_NAME, app_manifest

REFERENCE = Path(__file__).resolve().parents[1] / "docs.old" / "how-to" / "channels" / "slack-app-manifest.yaml"
BASE = "https://ragbits.example.com/travel"


def _normalised(manifest: dict) -> dict:
    """Order is not meaning in a scope or an event list."""
    manifest = yaml.safe_load(yaml.safe_dump(manifest))
    scopes = manifest["oauth_config"]["scopes"]
    for kind in scopes:
        scopes[kind] = sorted(scopes[kind])
    events = manifest["settings"]["event_subscriptions"]
    events["bot_events"] = sorted(events["bot_events"])
    return manifest


def test_the_reference_manifest_is_the_generated_one(monkeypatch):
    monkeypatch.setenv("BASE_URL", BASE)
    reference = yaml.safe_load(REFERENCE.read_text(encoding="utf-8").replace("<BASE_URL>", BASE))
    generated = app_manifest(name=DEFAULT_APP_NAME, user_scopes=DEFAULT_USER_SCOPES)
    assert _normalised(reference) == _normalised(generated)
