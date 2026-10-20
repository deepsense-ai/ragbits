"""``rb2.slack`` — the Slack channel: a project's agent, reachable from Slack (ADR 0034, ADR 0175).

The second :class:`~rb2.core.channel.Channel` after the web one. Like every channel it is off
until the main file adds it (ADR 0168) — there is no entry point — and it is configured by what the
main file passes, never by the environment::

    app.add_channel(
        slack(
            signing_secret=os.environ["SLACK_SIGNING_SECRET"],
            bot_token=os.environ["SLACK_BOT_TOKEN"],
            team_id=os.environ["SLACK_TEAM_ID"],
        )
    )

It owns what assumes Slack:

- ``POST /slack/events`` — Slack's Events API webhook (``mount``): the request signature, the
  ``url_verification`` handshake, the message-level retry guard, and the acknowledgement Slack
  requires within three seconds — after which the message is handled on a task of the channel's
  own, never on the request;
- ``start`` — the channel's long-lived task: learns the bot's own user id, sweeps the retry guard,
  and on shutdown drains the handler tasks still in flight while the database is still open;
- the **account link** as a connection (``account_link.py``), by which a signed-in person proves
  which Slack user they are, so a message can be resolved to a principal through the identity seam
  (``runtime.principal_for_identity``, ADR 0174) — the channel vouches for nothing.

A turn is started like any other: a ``RunAgentInput`` handed to ``runtime.run_turn`` — AG-UI is the
language every channel speaks to the runtime, as ``/agui`` speaks it for HTTP clients — and stamped
with the channel id ``slack``, so an agent may serve Slack with a handler of its own
(``app.agent(name=..., channel="slack", handler=...)``, ADR 0171). The channel reaches the agent
only through the :class:`~rb2.core.runtime.AgentRuntime` it is handed.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from rb2.core.channel import Channel, ChannelDescription, ChannelEndpoint, ChannelFact, ChannelFile, ChannelLink
from rb2.core.config import max_request_bytes
from rb2.core.extension import Extension
from rb2.core.runtime import AgentRuntime

from .account_link import (
    CONNECTION_ID,
    DEFAULT_USER_SCOPES,
    LINK_USER_SCOPES,
    PROVIDER,
    SlackAccountLink,
    attach_runtime,
    declare_connection,
    declared_links,
    slack_subject,
)
from .client import SdkSlackClient, SlackApiUnsupported, SlackClient
from .config import SlackSettings, connections_callback_url, project_url
from .events import InboundMessage, inbound_message, verify_signature
from .handler import MessageHandler
from .manifest import BOT_EVENTS, BOT_SCOPES, DEFAULT_APP_NAME, SLACK_APPS_URL, app_manifest, create_app_url, events_url
from .store import EXTENSION_ID, SCHEMA, Thread, ThreadStore, erase_conversation, erase_tenant
from .user_tools import SlackUserTools

logger = logging.getLogger("serve")

#: What handles one addressed message, off the request: the runtime, the channel's store, the Slack
#: client, the settings and the message. The default is :class:`~rb2.slack.handler.MessageHandler`;
#: a test hands in a recorder.
Handler = Callable[[AgentRuntime, ThreadStore, SlackClient, SlackSettings, InboundMessage], Awaitable[None]]

#: Slack retries a delivery it did not hear back about; this header tells it not to for one we did
#: hear and chose to answer with 200 — a duplicate, an ignored event, a message we are handling.
_NO_RETRY = {"X-Slack-No-Retry": "1"}

#: How long the channel waits for in-flight handlers at shutdown before cancelling them — inside the
#: instance's shutdown budget (ADR 0055), so the runtime's own SIGTERM teardown still has room.
DRAIN_GRACE_S = 10.0
_SWEEP_INTERVAL_S = 3600.0
_AUTH_TEST_BACKOFF_S = (1.0, 2.0, 5.0, 15.0, 60.0)


@dataclass
class SlackChannel:
    """The channel's state: its settings, how it builds a Slack client, and what handles a message.

    ``settings`` is ``None`` while the Slack app does not exist yet (ADR 0182): the channel then
    mounts and runs nothing, and only describes itself — the manifest to create the app from, and
    the credentials it still needs."""

    settings: SlackSettings | None
    client_factory: Callable[[str], SlackClient] = SdkSlackClient
    handler: Handler | None = None
    #: The Slack app's name in the generated manifest.
    app_name: str = DEFAULT_APP_NAME
    _client: SlackClient | None = field(default=None, init=False, repr=False)
    _default_handler: Handler | None = field(default=None, init=False, repr=False)
    _bot_user_id: str | None = field(default=None, init=False, repr=False)
    _inflight: set[asyncio.Task] = field(default_factory=set, init=False, repr=False)

    def channel(self) -> Channel:
        # A channel waiting for its Slack app has nothing to run: a start part that returned at once
        # would read as a channel that stopped.
        start = self.start if self.settings is not None else None
        return Channel(mount=self.mount, start=start, describe=self.describe)

    def extension(self) -> Extension:
        """The channel as the extension ``add_channel`` installs: its part, its tables, and the erase
        hooks that keep a Slack thread from outliving its conversation."""
        return Extension(
            id=EXTENSION_ID,
            schema=SCHEMA,
            on_erase=erase_conversation,
            on_tenant_erase=erase_tenant,
            channel=self.channel(),
        )

    @property
    def bot_user_id(self) -> str | None:
        return self._bot_user_id

    @property
    def _live(self) -> SlackSettings:
        """The settings of a channel that mounted — only a configured one does."""
        if self.settings is None:
            raise RuntimeError("the Slack channel has no Slack app configured")
        return self.settings

    # --- the channel parts --------------------------------------------------------------------------

    def mount(self, runtime: AgentRuntime, app: FastAPI) -> None:
        """Register the webhook, and hand the runtime and the channel's workspace to every account
        link declared on the connection catalog — the only way a person can link, so a server with
        none is worth a line. The link's connection scope becomes the gate every message is held
        to (ADR 0143): one administrator grant opens both. A channel waiting for its Slack app
        mounts nothing."""
        if self.settings is None:
            logger.info("Slack channel added without its Slack app — serving nothing until it is configured")
            return
        links = attach_runtime(runtime, self.settings)
        if not links:
            logger.info(
                "Slack channel mounted with no account link on the connection catalog — "
                "nobody can link a Slack account here (see rb2.slack.declare_connection)"
            )
        scopes = {spec.required_scope for spec in links}
        if len(scopes) > 1:
            # Two catalogs gating the link differently would leave no one answer to "who may write
            # from Slack" — refuse the boot rather than pick one, or worse, gate on neither.
            gates = sorted(map(str, scopes))
            raise ValueError(f"the Slack account link is declared more than once with different gates: {gates}")
        self.settings = replace(self.settings, required_scope=scopes.pop() if scopes else None)
        app.include_router(self.router(runtime))

    def router(self, runtime: AgentRuntime) -> APIRouter:
        router = APIRouter()

        @router.post("/slack/events")
        async def events(request: Request) -> Response:
            body = await _read_body(request)
            if not verify_signature(
                self._live.signing_secret,
                body,
                request.headers.get("x-slack-request-timestamp"),
                request.headers.get("x-slack-signature"),
            ):
                # Slack is the caller on this route, and this is its credential failing — 401, the
                # same answer a bad bearer gets, and nothing is read from the body.
                raise HTTPException(status_code=401, detail="invalid Slack signature")
            try:
                envelope = json.loads(body)
            except ValueError:
                raise HTTPException(status_code=400, detail="malformed event payload") from None
            if not isinstance(envelope, dict):
                raise HTTPException(status_code=400, detail="malformed event payload")
            if envelope.get("type") == "url_verification":
                logger.info("Slack: Request URL verification answered")
                return JSONResponse({"challenge": envelope.get("challenge", "")})
            msg = inbound_message(envelope, team_id=self._live.team_id, bot_user_id=self._bot_user_id)
            event = envelope.get("event") or {}
            what = f"{envelope.get('type')}/{event.get('type')}" + (
                f"+{event['subtype']}" if event.get("subtype") else ""
            )
            where = f"team={envelope.get('team_id')} channel={event.get('channel')} type={event.get('channel_type')}"
            if msg is None:
                # One line per ignored event, because "the bot did not answer" is otherwise
                # indistinguishable from "Slack never delivered": which filter said no is the whole
                # diagnosis (another workspace, a subtype, the bot itself, a channel message that
                # did not name it — see `inbound_message`).
                logger.info("Slack: ignored %s (%s, user=%s)", what, where, event.get("user"))
                return Response(status_code=200, headers=_NO_RETRY)
            if not await ThreadStore(runtime.db).first_sight(msg.team_id, msg.channel_id, msg.ts):
                logger.info("Slack: duplicate %s ts=%s (%s) — already handled", what, msg.ts, where)
                return Response(status_code=200, headers=_NO_RETRY)
            # Acknowledged before anything runs: the turn takes longer than Slack's three seconds.
            logger.info(
                "Slack: handling %s ts=%s thread=%s (%s, user=%s)", what, msg.ts, msg.thread_ts, where, msg.user_id
            )
            self._spawn(self._handle(runtime, msg))
            return Response(status_code=200, headers=_NO_RETRY)

        return router

    async def start(self, runtime: AgentRuntime) -> None:
        """The channel's task for the server's lifetime: learn who the bot is (so its own posts and
        its mention can be recognised), keep the retry guard small, and — on cancellation — finish
        the messages still being handled while the database is still open."""
        try:
            await self._learn_bot_user_id()
            while True:
                await asyncio.sleep(_SWEEP_INTERVAL_S)
                try:
                    await ThreadStore(runtime.db).sweep_seen()
                except Exception:
                    logger.exception("Slack channel: sweeping the retry guard failed")
        finally:
            await self.drain()

    async def describe(self, runtime: AgentRuntime) -> ChannelDescription:
        """This channel on the console's Channels page (ADR 0182): the credentials it holds (as set
        or not), the account link, the URLs Slack must be told, and the manifest to create the app
        from — with Slack's *Create New App* prefilled with it."""
        settings = self.settings
        links = declared_links(runtime)
        # The declared link's scopes, or the ones `declare_connection` would ask for: an app created
        # before the link is declared still lets people link once it is.
        user_scopes = next(
            (spec.resolver.user_scopes for spec in links if isinstance(spec.resolver, SlackAccountLink)),
            tuple(dict.fromkeys([*LINK_USER_SCOPES, *DEFAULT_USER_SCOPES])),
        )
        manifest = json.dumps(app_manifest(name=self.app_name, user_scopes=user_scopes), indent=2)
        problems = []
        if settings is None:
            problems.append(
                "No Slack app is configured: create it from the manifest below, then pass its signing secret, "
                "bot token and workspace id to slack(...) and restart."
            )
        elif self._bot_user_id is None:
            problems.append("The bot is not identified yet: auth.test has not answered — check the bot token.")
        if not links:
            problems.append(
                "No account link is declared, so nobody can link a Slack account and no message is answered "
                "— declare it with rb2.slack.declare_connection."
            )
        if not events_url().startswith("https://"):
            problems.append(f"Slack calls HTTPS URLs only, and BASE_URL gives {events_url()} — run behind a tunnel.")
        gate = next((spec.required_scope for spec in links), None)
        facts = [
            ChannelFact("Workspace", settings.team_id if settings else None, "The one workspace the channel trusts."),
            ChannelFact.credential("Signing secret", settings.signing_secret if settings else None),
            ChannelFact.credential("Bot token", settings.bot_token if settings else None),
            ChannelFact("Bot user", self._bot_user_id, "Learned from auth.test when the channel starts."),
            ChannelFact("Agent", (settings.agent if settings else None) or "the server's default"),
            ChannelFact(
                "Account link",
                (f"declared, gated on {gate}" if gate else "declared, open to anyone signed in") if links else None,
            ),
            ChannelFact("User scopes", ", ".join(user_scopes) or None, "The Slack connection's user token."),
        ]
        endpoints = (
            ChannelEndpoint("Events Request URL", events_url(), "Event Subscriptions → Request URL."),
            ChannelEndpoint("OAuth redirect URL", connections_callback_url(), "OAuth & Permissions → Redirect URLs."),
        )
        return ChannelDescription(
            title="Slack",
            summary="A project's agent in Slack: mentions, DMs and threads, each thread one conversation.",
            facts=tuple(facts),
            endpoints=endpoints,
            files=(
                ChannelFile(
                    "Slack app manifest",
                    "slack-app-manifest.json",
                    manifest,
                    "application/json",
                    "Create New App → From a manifest, or Features → App Manifest of an existing app.",
                ),
            ),
            links=(
                ChannelLink(
                    "Create the Slack app", create_app_url(manifest), "Opens Slack with this manifest filled in."
                ),
                ChannelLink("Your Slack apps", SLACK_APPS_URL),
            ),
            problems=tuple(problems),
        )

    async def drain(self, *, grace_s: float = DRAIN_GRACE_S) -> None:
        """Wait for in-flight handlers up to ``grace_s``, then cancel what is left."""
        pending = {task for task in self._inflight if not task.done()}
        if not pending:
            return
        _done, still_pending = await asyncio.wait(pending, timeout=grace_s)
        for task in still_pending:
            task.cancel()
        if still_pending:
            await asyncio.gather(*still_pending, return_exceptions=True)

    # --- the machinery ------------------------------------------------------------------------------

    def _spawn(self, coro: Awaitable[None]) -> asyncio.Task:
        # Strong refs: asyncio only weakly references scheduled tasks (the same reason the runtime
        # keeps `_inflight_runs`), and `drain` needs the set to know what to wait for.
        task = asyncio.ensure_future(coro)
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        return task

    async def _handle(self, runtime: AgentRuntime, msg: InboundMessage) -> None:
        handler = self.handler
        if handler is None:
            if self._default_handler is None:
                self._default_handler = MessageHandler()  # one per channel: it holds the turn cap
            handler = self._default_handler
        try:
            await handler(runtime, ThreadStore(runtime.db), self._client_for(), self._live, msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Slack channel: handling a message from %s in %s failed", msg.user_id, msg.channel_id)

    def _client_for(self) -> SlackClient:
        if self._client is None:
            self._client = self.client_factory(self._live.bot_token)
        return self._client

    async def _learn_bot_user_id(self) -> None:
        backoffs = itertools.chain(_AUTH_TEST_BACKOFF_S, itertools.repeat(_AUTH_TEST_BACKOFF_S[-1]))
        for attempt, backoff in enumerate(backoffs):
            try:
                self._bot_user_id = await self._client_for().bot_user_id()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Slack channel: auth.test failed (attempt %d): %s — retrying in %.0fs", attempt + 1, exc, backoff
                )
                await asyncio.sleep(backoff)


async def _read_body(request: Request) -> bytes:
    """The raw body, capped: the signature is over the exact bytes, so nothing may parse first."""
    limit = max_request_bytes()
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="request body too large")
    body = await request.body()
    if len(body) > limit:
        raise HTTPException(status_code=413, detail="request body too large")
    return body


def slack(
    *,
    signing_secret: str | None = None,
    bot_token: str | None = None,
    team_id: str | None = None,
    agent: str | None = None,
    app_name: str = DEFAULT_APP_NAME,
    client_factory: Callable[[str], SlackClient] = SdkSlackClient,
    handler: Handler | None = None,
) -> Extension:
    """The Slack channel, for ``app.add_channel(...)`` (ADR 0168, ADR 0175).

    ``signing_secret`` verifies that a request is Slack's, ``bot_token`` answers it, and
    ``team_id`` is the one workspace the channel trusts. Pass all three, or none while the Slack app
    does not exist yet (ADR 0182): the channel then serves nothing, and the console's Channels page
    shows the manifest to create the app from. Some but not all is refused at the call. ``agent``
    pins Slack conversations to one registered agent (the server's default otherwise); ``app_name``
    names the app in the manifest. ``client_factory`` and ``handler`` are seams for tests.

    To let people link their Slack account — without which nobody is answered — declare the account
    link on the app's connections catalog as well (``declare_connection``)."""
    settings = None
    if any(value and value.strip() for value in (signing_secret, bot_token, team_id)):
        settings = SlackSettings(
            signing_secret=signing_secret or "", bot_token=bot_token or "", team_id=team_id or "", agent=agent
        )
    channel = SlackChannel(settings, client_factory=client_factory, handler=handler, app_name=app_name)
    return channel.extension()


__all__ = [
    "BOT_EVENTS",
    "BOT_SCOPES",
    "CONNECTION_ID",
    "DEFAULT_USER_SCOPES",
    "EXTENSION_ID",
    "PROVIDER",
    "SCHEMA",
    "Handler",
    "InboundMessage",
    "LINK_USER_SCOPES",
    "MessageHandler",
    "SdkSlackClient",
    "SlackAccountLink",
    "SlackApiUnsupported",
    "SlackChannel",
    "SlackClient",
    "SlackSettings",
    "SlackUserTools",
    "Thread",
    "ThreadStore",
    "app_manifest",
    "connections_callback_url",
    "declare_connection",
    "project_url",
    "slack",
    "slack_subject",
]
