"""The Slack app manifest for this deployment: what *Create New App → From a manifest*
takes, with this server's URLs and the account link's user scopes filled in.

URLs come from the explicit Slack ``public_url`` or ``BASE_URL`` (``config.py``),
so the manifest describes the delivery address configured for this server.

The app is declared an agent in Slack's **agent messaging experience** (``features.agent_view``) —
the only one a new Slack app can choose — and subscribes to the agent-session events: the native
Stop (``agent_session_stopped``), session renames, the Messages tab being opened, and what the person
is viewing (``app_context_changed``, which also puts ``app_context`` on every DM message). The
legacy assistant experience (``assistant_view``) is generated only when asked for, for an existing
app that has not migrated: Slack does not let an app go back from ``agent_view``, so pasting the
default manifest into such an app is a one-way migration (``docs.slack.dev/ai/migrating-to-agent-
messaging``). Generating a manifest changes no Slack app; an operator applies it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal
from urllib.parse import quote

from rb2.ext.config import base_url

from .chunks import MAX_SUGGESTED_PROMPTS, SuggestedPrompt
from .config import connections_callback_url, validate_public_url

#: Post replies; hear DMs and mentions; hear replies inside the bot's threads in public channels,
#: private channels and group DMs without a second mention; the assistant status line; read files
#: attached to a message and attach a long answer as one; and tell what kind of
#: conversation a message came from (``conversations.info`` needs the ``*:read`` scope of its type —
#: an enabled location's name and type, the automatic policy's check that it is a channel).
BOT_SCOPES = (
    "app_mentions:read",
    "channels:history",
    "groups:history",
    "mpim:history",
    "chat:write",
    "im:history",
    "assistant:write",
    "files:read",
    "files:write",
    "channels:read",
    "groups:read",
    "mpim:read",
    "im:read",
    # Open the DM that tells someone who asked an operator that a channel is on.
    "im:write",
)

#: DMs, mentions, thread replies in public and private channels, group DMs.
BOT_EVENTS = ("app_mention", "message.channels", "message.groups", "message.im", "message.mpim")

#: The agent-session events (``events.py``): the native Stop and a person's rename work in either
#: experience; the Messages tab and the viewed context belong to ``agent_view``.
SESSION_EVENTS = ("agent_session_stopped", "agent_session_title_changed")
AGENT_VIEW_EVENTS = ("app_home_opened", "app_context_changed")

#: Which Slack messaging experience the manifest declares: ``agent`` (``agent_view``, the default and
#: the only one for a new app) or ``assistant`` (``assistant_view``, legacy — irreversible to leave).
MessagingExperience = Literal["agent", "assistant"]
MESSAGING_EXPERIENCES: tuple[MessagingExperience, ...] = ("agent", "assistant")

#: What the agent is, in the Slack app's agent settings (Slack allows 300 characters).
AGENT_DESCRIPTION = "Ask the project's agent anything — each thread is one conversation."

#: The app's name when the main file names none.
DEFAULT_APP_NAME = "Ragbits agent"

#: Where Slack lists a workspace's apps, and creates one from a manifest passed in the query.
SLACK_APPS_URL = "https://api.slack.com/apps"


def events_url(public_url: str | None = None) -> str:
    """The Events API Request URL: the webhook the channel mounts."""
    return (public_url or base_url()).rstrip("/") + "/slack/events"


def interactions_url(public_url: str | None = None) -> str:
    """The Interactivity Request URL: where Slack posts a button click."""
    return (public_url or base_url()).rstrip("/") + "/slack/interactions"


def app_manifest(
    *,
    name: str,
    public_url: str | None = None,
    callback_on_public_url: bool = False,
    user_scopes: Sequence[str],
    token_rotation: bool = False,
    bot_events: Sequence[str] = (),
    bot_scopes: Sequence[str] = (),
    experience: MessagingExperience = "agent",
    suggested_prompts: Sequence[SuggestedPrompt] = (),
) -> dict[str, Any]:
    """The manifest for an app named ``name`` whose user token carries ``user_scopes``, with the
    assistant's bot events and scopes plus ``bot_events`` and ``bot_scopes`` (the listeners').

    Token rotation is on only for a channel given a :class:`~rb2.slack.tokens.RotatingBotToken`: a
    static bot token expires twelve hours after rotation is turned on, and Slack does not let
    rotation be turned off again.

    ``experience`` picks ``agent_view`` (default) or the legacy ``assistant_view``; moving an app
    from the second to the first cannot be undone in Slack. ``suggested_prompts`` (at most four) are
    static prompts in the legacy experience only: under ``agent_view`` the channel sets them when a
    person opens the Messages tab, and Slack refuses that call (``static_prompts_configured``) for an
    app that also declares them.
    """
    public_url = validate_public_url(public_url)
    if experience not in MESSAGING_EXPERIENCES:
        raise ValueError(f"experience must be one of {MESSAGING_EXPERIENCES}, got {experience!r}")
    if len(suggested_prompts) > MAX_SUGGESTED_PROMPTS:
        raise ValueError(f"Slack offers at most {MAX_SUGGESTED_PROMPTS} suggested prompts")
    view: dict[str, Any]
    if experience == "agent":
        view = {"agent_view": {"agent_description": AGENT_DESCRIPTION}}
        events = [*BOT_EVENTS, *SESSION_EVENTS, *AGENT_VIEW_EVENTS]
    else:
        view = {"assistant_view": {"assistant_description": AGENT_DESCRIPTION}}
        events = [*BOT_EVENTS, *SESSION_EVENTS]
    if suggested_prompts and experience == "assistant":
        view["assistant_view"]["suggested_prompts"] = [prompt.payload() for prompt in suggested_prompts]
    return {
        "display_information": {"name": name, "description": "Talk to this project's agent from Slack."},
        "features": {
            "bot_user": {"display_name": name, "always_online": True},
            "app_home": {
                "home_tab_enabled": True,
                "messages_tab_enabled": True,
                "messages_tab_read_only_enabled": False,
            },
            **view,
        },
        "oauth_config": {
            "redirect_urls": [connections_callback_url(public_url if callback_on_public_url else None)],
            "scopes": {"bot": list(dict.fromkeys([*BOT_SCOPES, *bot_scopes])), "user": list(user_scopes)},
        },
        "settings": {
            "interactivity": {"is_enabled": True, "request_url": interactions_url(public_url)},
            "event_subscriptions": {
                "request_url": events_url(public_url),
                "bot_events": list(dict.fromkeys([*events, *bot_events])),
            },
            "org_deploy_enabled": False,
            "socket_mode_enabled": False,
            "token_rotation_enabled": token_rotation,
        },
    }


def create_app_url(manifest_json: str) -> str:
    """Slack's *Create New App* with ``manifest_json`` filled in — the operator picks the workspace."""
    return f"{SLACK_APPS_URL}?new_app=1&manifest_json={quote(manifest_json, safe='')}"
