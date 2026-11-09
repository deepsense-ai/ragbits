"""The app's Home tab: where the agent works for *this* person, and as whom (ADR 0213).

Published with ``views.publish`` when a person opens the tab (``app_home_opened``, ``tab: home``),
built fresh each time from what is true now — never cached, so a link revoked or a membership left
since shows at once:

- **You** — whether their Slack account is linked to a ragbits account (the identity seam's answer, not
  the channel's), and whether that account may use the agent from Slack; their DMs run as them.
- **Where I work** — the enabled locations this person is in, and only those: membership is Slack's
  answer to ``users.conversations`` for them (a private channel is listed only where the bot is in it
  too), intersected with the enabled locations here. A location they are not in — however public — is not
  named, and when Slack cannot answer, no location is listed at all: the tab fails closed.
- per location, its name and which of its connections its next turn reaches, by display name — never a
  credential, a role, a grant, or anything of a person's own.
"""

from __future__ import annotations

import logging
from typing import Any

from rb2.ext.channel import AgentRuntime
from rb2.ext.identity import Absent, Rejected, Resolved

from .account_link import PROVIDER, slack_subject
from .blocks import escape_mrkdwn
from .config import SlackSettings, connect_url, project_url
from .i18n import branded
from .locations import location_principal
from .private import ASK_EVERY_TIME
from .store import ThreadStore

logger = logging.getLogger("serve")

#: How many locations, and pages of Slack's membership answer, the tab reads at most — 40 sections
#: and the frame stay well under the Home tab's 100 blocks, and each section's names under 3,000
#: characters (at most 12 names of at most 80).
MAX_LOCATIONS = 40
_NAMES = 12
_NAME = 80
_MEMBERSHIP_PAGES = 10
_TYPES = "public_channel,private_channel,mpim"


async def memberships(client: Any, user_id: str) -> set[str] | None:
    """The conversations Slack says ``user_id`` is in — ``None`` when it cannot say (a missing scope,
    an error): the caller lists nothing then."""
    found: set[str] = set()
    cursor: str | None = None
    try:
        for _ in range(_MEMBERSHIP_PAGES):
            answer = await client.web.users_conversations(
                user=user_id, types=_TYPES, exclude_archived=True, limit=200, cursor=cursor
            )
            for channel in answer.get("channels") or []:
                if isinstance(channel, dict) and isinstance(channel.get("id"), str):
                    found.add(channel["id"])
            cursor = ((answer.get("response_metadata") or {}).get("next_cursor")) or None
            if not cursor:
                return found
    except Exception as exc:
        logger.info("Slack: users.conversations for %s failed: %s", user_id, exc)
        return None
    return found  # more than the pages read: what was read, still only what Slack said


async def home_view(
    runtime: AgentRuntime, store: ThreadStore, settings: SlackSettings, client: Any, user_id: str
) -> dict:
    """The Home tab for ``user_id``, as of now."""
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": "Where I can help you"}}]
    blocks.extend(await _you(runtime, store, settings, user_id))
    blocks.append({"type": "divider"})
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Channels where I'm on*"}})
    blocks.extend(await _locations(runtime, store, settings, client, user_id))
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        "In a channel I use that channel's own access. When an answer needs yours, I ask you "
                        "alone first, and show you the answer before anything is posted. "
                        if settings.private_follow_ups
                        else "In a channel I use that channel's own access, never anyone's personal accounts. "
                    )
                    + "An administrator decides what each channel may reach.",
                }
            ],
        }
    )
    return {"type": "home", "blocks": blocks}


async def _you(runtime: AgentRuntime, store: ThreadStore, settings: SlackSettings, user_id: str) -> list[dict]:
    url = project_url()
    outcome = await runtime.principal_for_identity(PROVIDER, slack_subject(settings.team_id, user_id))
    match outcome:
        case Resolved(principal=principal) if not principal.is_service_account:
            allowed = True
            if settings.required_scope and not principal.anonymous:
                held = await runtime.held_scopes(principal)
                allowed = held is not None and settings.required_scope in held
            text = (
                "*You* — your Slack account is connected to {app}. In our direct messages I use your own "
                "{app} access: your connections, history and memory."
                if allowed
                else "*You* — your Slack account is connected to {app}, but your {app} account doesn't have Slack "
                f"access yet ({settings.required_scope}). An administrator can add it."
            )
            blocks = [_section(text), _link("Open {app}", url)]
            if allowed and settings.private_follow_ups:
                blocks.extend(await _personal_access(store, principal))
            return blocks
        case Rejected(status_code=403):
            return [_section("*You* — your {app} access has been deactivated. An administrator can restore it.")]
        case Absent() | Resolved():
            return [
                _section(
                    "*You* — your Slack account isn't connected to {app} yet, so I can't help in a direct message. "
                    "In channels where I'm on, you can use me without connecting."
                ),
                _link("Connect Slack", connect_url()),
            ]
        case _:
            return [_section("*You* — I can't check your {app} account right now. Open this tab again in a moment.")]


async def _locations(
    runtime: AgentRuntime, store: ThreadStore, settings: SlackSettings, client: Any, user_id: str
) -> list[dict]:
    enabled = await store.list_locations(settings.team_id)
    if not enabled:
        return [_context("I'm not on in any channel yet.")]
    member_of = await memberships(client, user_id)
    if member_of is None:
        return [_context("I couldn't check which channels you're in, so none are listed. Open this tab again later.")]
    rows: list[dict] = []
    for location in enabled:
        if location.channel_id not in member_of:
            continue  # never named to someone who is not in it
        principal = await location_principal(runtime, store, location.team_id, location.channel_id)
        if not hasattr(principal, "user_id"):
            continue  # disabled, removed or unresolvable: not a location they can use now
        reach = await _reach(runtime, principal)
        label = f"<#{location.channel_id}>"
        names = ", ".join(escape_mrkdwn(_clip(name, _NAME)) for name in reach[:_NAMES]) or "no connected services"
        if len(reach) > _NAMES:
            names += f" and {len(reach) - _NAMES} more"
        rows.append(_row(f"{label} — {names}"))
        if len(rows) >= MAX_LOCATIONS:
            break
    return rows or [_context("I'm not on in any channel you're in.")]


async def _reach(runtime: AgentRuntime, principal: Any) -> list[str]:
    """The display names of the connections a location's next turn reaches — nothing else about them."""
    catalog = next(
        (
            candidate
            for candidate in [
                *getattr(runtime, "extension_states", {}).values(),
                *(getattr(extension, "source", None) for extension in runtime.extensions.values()),
            ]
            if callable(getattr(candidate, "service_account_connections", None))
        ),
        None,
    )
    if catalog is None:
        return []
    try:
        listed = await catalog.service_account_connections(
            runtime.db,
            tenant_id=principal.tenant_key,
            account_id=principal.user_id,
            scopes=await runtime.held_scopes(principal),
            exclude=("slack",),
        )
    except Exception:
        logger.warning("Slack: reading a location's connections for the Home tab failed", exc_info=True)
        return []
    return sorted(str(entry["name"]) for entry in listed if entry.get("effective"))


async def _personal_access(store: ThreadStore, principal: Any) -> list[dict]:
    """The person's choice about their own access in channels (ADR 0227), and the way back to being asked."""
    if not await store.always_allows(principal.tenant_key, principal.user_id):
        return [
            _context(
                "*Your access in channels* — I ask you each time an answer needs it. Choose *Always allow with "
                "review* on one of those prompts to stop being asked."
            )
        ]
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": "Ask me every time"},
        "action_id": ASK_EVERY_TIME,
    }
    return [
        _section(
            "*Your access in channels* — always allowed, with review: when an answer in a channel needs your own "
            "access, I answer as you and show only you the answer before anything is posted."
        ),
        {"type": "actions", "elements": [button]},
    ]


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _section(text: str) -> dict:
    """The tab's own wording, under the application's name; what it lists goes in :func:`_row`."""
    return _row(branded(text))


def _row(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _context(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": branded(text)}]}


def _link(label: str, url: str) -> dict:
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": branded(label)},
        "url": url,
        "action_id": HOME_LINK,
    }
    return {"type": "actions", "elements": [button]}


#: A link button's ``action_id`` — Slack still posts its click, which nothing needs to act on.
HOME_LINK = "ragbits_slack_home_link"


__all__ = ["home_view", "memberships"]
