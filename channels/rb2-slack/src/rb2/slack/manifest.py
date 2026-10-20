"""The Slack app manifest for this deployment (ADR 0182): what *Create New App → From a manifest*
takes, with this server's URLs and the account link's user scopes filled in.

Every URL comes from ``BASE_URL`` (``config.py``), so the manifest is right for the server that
generates it and for no other.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

from rb2.config import base_url

from .config import connections_callback_url

#: Post replies; hear DMs and mentions; hear replies inside the bot's threads in public channels,
#: private channels and group DMs without a second mention; the assistant status line.
BOT_SCOPES = (
    "app_mentions:read",
    "channels:history",
    "groups:history",
    "mpim:history",
    "chat:write",
    "im:history",
    "assistant:write",
)

#: DMs, mentions, thread replies in public and private channels, group DMs.
BOT_EVENTS = ("app_mention", "message.channels", "message.groups", "message.im", "message.mpim")

#: The app's name when the main file names none.
DEFAULT_APP_NAME = "Ragbits agent"

#: Where Slack lists a workspace's apps, and creates one from a manifest passed in the query.
SLACK_APPS_URL = "https://api.slack.com/apps"


def events_url() -> str:
    """The Events API Request URL: the webhook the channel mounts."""
    return base_url().rstrip("/") + "/slack/events"


def app_manifest(*, name: str, user_scopes: Sequence[str]) -> dict[str, Any]:
    """The manifest for an app named ``name`` whose user token carries ``user_scopes``.

    Token rotation is off: the channel answers with the bot token it is given, and with rotation on
    that token expires after twelve hours. Slack does not let rotation be turned off again.
    """
    return {
        "display_information": {"name": name, "description": "Talk to this project's agent from Slack."},
        "features": {
            "bot_user": {"display_name": name, "always_online": True},
            "app_home": {"messages_tab_enabled": True, "messages_tab_read_only_enabled": False},
            "assistant_view": {
                "assistant_description": "Ask the project's agent anything — each thread is one conversation."
            },
        },
        "oauth_config": {
            "redirect_urls": [connections_callback_url()],
            "scopes": {"bot": list(BOT_SCOPES), "user": list(user_scopes)},
        },
        "settings": {
            "event_subscriptions": {"request_url": events_url(), "bot_events": list(BOT_EVENTS)},
            "org_deploy_enabled": False,
            "socket_mode_enabled": False,
            "token_rotation_enabled": False,
        },
    }


def create_app_url(manifest_json: str) -> str:
    """Slack's *Create New App* with ``manifest_json`` filled in — the operator picks the workspace."""
    return f"{SLACK_APPS_URL}?new_app=1&manifest_json={quote(manifest_json, safe='')}"
