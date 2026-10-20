"""Other listeners on the same Slack app: an application's own bots beside the assistant (ADR 0178).

One Slack app has one Events API URL and one Interactivity URL, so a deployment that wants more than
the assistant from its Slack app — a bot that watches a channel, reacts to an emoji, posts a
proposal with Approve / Decline buttons — hangs it on the channel rather than on a second app::

    class Standup(Listener):
        actions = {"standup_approve": approve}

        def claims(self, event):
            return event.get("type") == "app_mention" and "standup" in event.get("text", "")

        async def handle(self, envelope, slack):
            ...

    app.add_channel(slack(signing_secret=..., bot_token=..., team_id=..., listeners=[Standup()]))

A listener is handed **every** event of the trusted workspace — once, however often Slack retries it
(the retry guard keyed by ``event_id``) — together with the channel's Slack client, which asks the
channel's token provider on every call. ``claims(event)`` takes an event away from the assistant: a
mention a listener claims is not answered as a question. ``actions`` maps the ``action_id`` of a
button the listener posted to what a click on it does; the channel's own ids (``ragbits_slack_*``) are
reserved, and two listeners naming one id is refused at the call. ``bot_events`` and ``bot_scopes``,
when a listener has them, name what it needs beyond the assistant's (``reaction_added`` and
``reactions:read``, say) — the generated app manifest asks for those too. Everything a listener does runs
on the channel's tasks, after Slack was acknowledged, and its failures are logged, never shown.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from slack_sdk.web.async_client import AsyncWebClient

#: What a click on a listener's button does: the interaction payload, the clicked action, and the
#: channel's Slack client.
ActionHandler = Callable[[Mapping[str, Any], Mapping[str, Any], AsyncWebClient], Awaitable[None]]

#: The prefix of the channel's own action ids — not a listener's to use.
RESERVED_ACTION_PREFIX = "ragbits_slack_"


@runtime_checkable
class SlackListener(Protocol):
    """Something besides the assistant that hears the channel's Slack app."""

    actions: Mapping[str, ActionHandler]

    def claims(self, event: Mapping[str, Any]) -> bool:
        """Whether this event is the listener's alone — the assistant does not answer it. Called on
        the request, so it must be quick and must not do I/O."""
        ...

    async def handle(self, envelope: Mapping[str, Any], slack: AsyncWebClient) -> None:
        """One ``event_callback`` envelope (``envelope["event"]`` is the event)."""
        ...


class Listener:
    """A :class:`SlackListener` that claims nothing, handles nothing and has no buttons — subclass
    and override what the bot needs."""

    actions: Mapping[str, ActionHandler] = {}
    #: Bot events and scopes the listener needs beyond the assistant's, added to the app manifest.
    bot_events: Sequence[str] = ()
    bot_scopes: Sequence[str] = ()

    def claims(self, event: Mapping[str, Any]) -> bool:
        return False

    async def handle(self, envelope: Mapping[str, Any], slack: AsyncWebClient) -> None:
        return None


def listener_needs(listeners: Sequence[SlackListener]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The bot events and scopes every listener asks for, in order, without repeats."""
    events = [event for listener in listeners for event in getattr(listener, "bot_events", ())]
    scopes = [scope for listener in listeners for scope in getattr(listener, "bot_scopes", ())]
    return tuple(dict.fromkeys(events)), tuple(dict.fromkeys(scopes))


def action_table(listeners: Sequence[SlackListener]) -> dict[str, ActionHandler]:
    """Every listener's actions in one table, refusing a reserved id and an id two listeners name."""
    table: dict[str, ActionHandler] = {}
    for listener in listeners:
        if not isinstance(listener, SlackListener):
            raise ValueError(f"{listener!r} is not a SlackListener (claims, handle and actions)")
        for action_id, handler in dict(listener.actions).items():
            if action_id.startswith(RESERVED_ACTION_PREFIX):
                raise ValueError(f"action id {action_id!r} is reserved for the Slack channel's own buttons")
            if action_id in table:
                raise ValueError(f"two Slack listeners handle the action id {action_id!r}")
            table[action_id] = handler
    return table


__all__ = ["RESERVED_ACTION_PREFIX", "ActionHandler", "Listener", "SlackListener", "action_table", "listener_needs"]
