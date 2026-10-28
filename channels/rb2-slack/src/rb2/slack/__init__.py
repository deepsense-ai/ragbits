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
- ``POST /slack/interactions`` — Slack's interactivity webhook: a button click, verified the same
  way and handled the same way, off the request (``interactions.py``, ADR 0178);
- ``start`` — the channel's long-lived task: learns the bot's own user id, sweeps the retry guard,
  and on shutdown drains the handler tasks still in flight while the database is still open;
- the **agent session** of every thread it answers in (``sessions.py``): each handled message and
  confirmation runs as an :class:`ActiveTurn` of the thread, so the native Stop
  (``agent_session_stopped``) cancels the work itself — the bound turn, or the handler — and the
  session leaves ``processing``; a person opening the Messages tab is offered the suggested prompts;
- the **account link** as a connection (``account_link.py``), by which a signed-in person proves
  which Slack user they are, so a message can be resolved to a principal through the identity seam
  (``runtime.principal_for_identity``, ADR 0186) — the channel vouches for nothing.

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
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from rb2.core.channel import (
    Channel,
    ChannelAction,
    ChannelActionRefused,
    ChannelDescription,
    ChannelEndpoint,
    ChannelFact,
    ChannelFile,
    ChannelLink,
)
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
from .admin import ACTIONS as ADMIN_ACTIONS
from .admin import PlaceAdministration
from .chunks import (
    MAX_SUGGESTED_PROMPTS,
    BlocksChunk,
    Chunk,
    MarkdownText,
    PlanUpdate,
    Source,
    SuggestedPrompt,
    TaskUpdate,
)
from .client import (
    AgentClient,
    RotatingWebClient,
    SdkSlackClient,
    SessionStatus,
    SlackApiUnsupported,
    SlackCallFailed,
    SlackClient,
    StreamNotOpen,
)
from .config import DEFAULT_LONG_ANSWER_CHARS, SlackSettings, connections_callback_url, project_url
from .events import (
    InboundMessage,
    MessagesTabOpened,
    SessionEvent,
    SessionStopped,
    SessionTitleChanged,
    SlackUser,
    ThreadKey,
    ViewedContext,
    inbound_message,
    session_event,
    verify_signature,
)
from .handler import MessageHandler
from .interactions import (
    ANSWER_CHOICE,
    CANCEL_TOOL,
    CONFIRM_TOOL,
    DECLINE_ANSWER,
    DELETE_ANSWER,
    FORGET,
    REMEMBER,
    choice_token,
    clicker,
    delete_answer,
    is_follow_up,
    parse_payload,
    payload_team,
    picked,
)
from .listeners import ActionHandler, Listener, SlackListener, action_table, listener_needs
from .manifest import (
    BOT_EVENTS,
    BOT_SCOPES,
    DEFAULT_APP_NAME,
    MESSAGING_EXPERIENCES,
    SLACK_APPS_URL,
    MessagingExperience,
    app_manifest,
    create_app_url,
    events_url,
    interactions_url,
)
from .sessions import (
    STOP_NOT_YOURS,
    STOPPED_NOTE,
    ActiveTurn,
    ActiveTurns,
    AgentSession,
    StopOutcome,
    StopPolicy,
    current_turn,
    participants_in_shared_spaces,
    requester_only,
    run_cancellable,
    session_title,
)
from .stops import StopRelay
from .store import EXTENSION_ID, SCHEMA, Thread, ThreadStore, erase_conversation, erase_tenant
from .tokens import BotTokenUnavailable, RotatingBotToken, StaticToken, TokenProvider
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
    client_factory: Callable[[TokenProvider], SlackClient] = SdkSlackClient
    handler: Handler | None = None
    listeners: Sequence[SlackListener] = ()
    #: The Slack app's name in the generated manifest.
    app_name: str = DEFAULT_APP_NAME
    #: The Slack messaging experience the manifest declares (``agent_view`` unless asked otherwise).
    experience: MessagingExperience = "agent"
    #: Offered at the top of the Messages tab when a person opens it, and in the manifest.
    suggested_prompts: Sequence[SuggestedPrompt] = ()
    suggested_prompts_title: str | None = None
    #: Who may stop a running turn with the native Stop (``sessions.py``).
    stop_policy: StopPolicy = requester_only
    _turns: ActiveTurns = field(init=False, repr=False)
    _actions: dict[str, ActionHandler] = field(default_factory=dict, init=False, repr=False)
    _client: SlackClient | None = field(default=None, init=False, repr=False)
    _default_handler: MessageHandler | None = field(default=None, init=False, repr=False)
    _bot_user_id: str | None = field(default=None, init=False, repr=False)
    _inflight: set[asyncio.Task] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        self.listeners = tuple(self.listeners)
        self._actions = action_table(self.listeners)
        self.suggested_prompts = tuple(self.suggested_prompts)
        self._turns = ActiveTurns(policy=self.stop_policy)

    @property
    def turns(self) -> ActiveTurns:
        """The turns running in this channel's threads — what a Stop finds."""
        return self._turns

    def channel(self) -> Channel:
        # A channel waiting for its Slack app has nothing to run: a start part that returned at once
        # would read as a channel that stopped.
        start = self.start if self.settings is not None else None
        return Channel(mount=self.mount, start=start, describe=self.describe, administer=self.administer)

    def extension(self) -> Extension:
        """The channel as the extension ``add_channel`` installs: its part, its tables, and the erase
        hooks that keep a Slack thread from outliving its conversation."""
        return Extension(
            id=EXTENSION_ID,
            schema=SCHEMA,
            on_erase=erase_conversation,
            on_tenant_erase=erase_tenant,
            channel=self.channel(),
            configure=self.configure,
        )

    def configure(self, ragbits_app: Any) -> None:
        """Read the application's upload policy off the :class:`RagbitsApp` building the server — whether
        files attached in Slack are read into the turn is the application's, as it is for the web
        composer (ADR 0102, ADR 0168). A bare ``build_fastapi_app`` caller reads none."""
        if self.settings is not None:
            self.settings = replace(self.settings, uploads=bool(ragbits_app.uploads_enabled()))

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
            event = envelope.get("event") or {}
            claimed = await self._hand_to_listeners(runtime, envelope, event)
            native = None if claimed else session_event(envelope, team_id=self._live.team_id)
            if native is not None:
                await self._on_session_event(runtime, native)
                return Response(status_code=200, headers=_NO_RETRY)
            msg = (
                None
                if claimed
                else inbound_message(envelope, team_id=self._live.team_id, bot_user_id=self._bot_user_id)
            )
            what = f"{envelope.get('type')}/{event.get('type')}" + (
                f"+{event['subtype']}" if event.get("subtype") else ""
            )
            where = f"team={envelope.get('team_id')} channel={event.get('channel')} type={event.get('channel_type')}"
            if claimed:
                logger.info("Slack: %s (%s) claimed by a listener", what, where)
                return Response(status_code=200, headers=_NO_RETRY)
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

        @router.post("/slack/interactions")
        async def interactions(request: Request) -> Response:
            body = await _read_body(request)
            if not verify_signature(
                self._live.signing_secret,
                body,
                request.headers.get("x-slack-request-timestamp"),
                request.headers.get("x-slack-signature"),
            ):
                raise HTTPException(status_code=401, detail="invalid Slack signature")
            payload = parse_payload(body)
            if payload is None:
                raise HTTPException(status_code=400, detail="malformed interaction payload")
            if payload_team(payload) != self._live.team_id:
                logger.info("Slack: ignored an interaction from team=%s", payload_team(payload))
                return Response(status_code=200)
            if payload.get("type") != "block_actions":
                logger.info("Slack: ignored interaction %s", payload.get("type"))
                return Response(status_code=200)
            for action in payload.get("actions") or []:
                if isinstance(action, dict):
                    # Acknowledged first, like an event: what a click does may take longer than
                    # Slack's three seconds (a confirmed tool runs a whole turn).
                    self._spawn(self._act(runtime, payload, action))
            return Response(status_code=200)

        return router

    async def start(self, runtime: AgentRuntime) -> None:
        """The channel's task for the server's lifetime: learn who the bot is (so its own posts and
        its mention can be recognised), keep the retry guard small, and — on cancellation — finish
        the messages still being handled while the database is still open."""
        self._bind_tokens(runtime)
        try:
            await self._learn_bot_user_id()
            while True:
                await asyncio.sleep(_SWEEP_INTERVAL_S)
                try:
                    await ThreadStore(runtime.db).sweep_seen()
                    await ThreadStore(runtime.db).sweep_pending()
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
        rotating = settings is not None and bool(getattr(settings.tokens, "rotates", False))
        bot_events, bot_scopes = listener_needs(self.listeners)
        manifest = json.dumps(
            app_manifest(
                name=self.app_name,
                user_scopes=user_scopes,
                token_rotation=rotating,
                bot_events=bot_events,
                bot_scopes=bot_scopes,
                experience=self.experience,
                suggested_prompts=self.suggested_prompts,
            ),
            indent=2,
        )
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
            ChannelFact.credential("Bot token", _token_shown(settings.bot_token) if settings else None),
            ChannelFact("Bot user", self._bot_user_id, "Learned from auth.test when the channel starts."),
            ChannelFact("Agent", (settings.agent if settings else None) or "the server's default"),
            ChannelFact(
                "Account link",
                (f"declared, gated on {gate}" if gate else "declared, open to anyone signed in") if links else None,
            ),
            ChannelFact("User scopes", ", ".join(user_scopes) or None, "The Slack connection's user token."),
            ChannelFact(
                "Messaging experience",
                "agent (agent_view)" if self.experience == "agent" else "assistant (assistant_view, legacy)",
                "Moving a Slack app from assistant_view to agent_view cannot be undone.",
            ),
            ChannelFact(
                "Agent sessions",
                self._turns.support.state if settings is not None else None,
                "Native session status and Stop, or the legacy assistant status line.",
            ),
        ]
        endpoints = (
            ChannelEndpoint("Events Request URL", events_url(), "Event Subscriptions → Request URL."),
            ChannelEndpoint("Interactivity Request URL", interactions_url(), "Interactivity → Request URL."),
            ChannelEndpoint("OAuth redirect URL", connections_callback_url(), "OAuth & Permissions → Redirect URLs."),
        )
        places: list = []
        options: dict[str, list[str]] = {}
        if settings is not None and runtime.is_open:
            administration = PlaceAdministration(runtime, ThreadStore(runtime.db), settings, None)
            places = await administration.places()
            options = {"connections": administration.connection_ids()}
            if settings.tenant is None:
                problems.append(
                    "No tenant is bound, so no channel or group DM can be enabled — the bot answers 1:1 DMs only."
                )
        facts.append(
            ChannelFact(
                "Places bound to",
                settings.tenant if settings else None,
                "The tenant every enabled channel's own account belongs to.",
            )
        )
        facts.append(
            ChannelFact(
                "Default place role", settings.place_role if settings else None, "What a new place starts with."
            )
        )
        return ChannelDescription(
            title="Slack",
            summary="A project's agent in Slack: mentions, DMs and threads, each thread one conversation.",
            places=tuple(places),
            actions=ADMIN_ACTIONS if settings is not None else (),
            options=options,
            facts=tuple(facts),
            endpoints=endpoints,
            files=(
                ChannelFile(
                    "Slack app manifest",
                    "slack-app-manifest.json",
                    manifest,
                    "application/json",
                    "Create New App → From a manifest, or Features → App Manifest of an existing app. "
                    + (
                        "It declares agent_view: applied to an existing assistant_view app it migrates the "
                        "app for good — Slack has no way back."
                        if self.experience == "agent"
                        else "It keeps the legacy assistant_view."
                    ),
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

    async def administer(self, runtime: AgentRuntime, action: ChannelAction) -> dict:
        """An operator's change to which places the agent answers in, relayed by the console
        (ADR 0198, ``admin.py``). A channel with no Slack app has nothing to administer."""
        if self.settings is None:
            raise ChannelActionRefused("No Slack app is configured yet.")
        self._bind_tokens(runtime)
        administration = PlaceAdministration(runtime, ThreadStore(runtime.db), self.settings, self._client_for())
        return dict(await administration.act(action))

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

    def _message_handler(self) -> MessageHandler:
        if self._default_handler is None:
            self._default_handler = MessageHandler()  # one per channel: it holds the turn cap
        return self._default_handler

    async def _handle(self, runtime: AgentRuntime, msg: InboundMessage) -> None:
        """One message, handled as an active turn of its thread: a Stop pressed while it runs
        cancels it (``sessions.py``), and its session never outlives it in ``processing``."""
        handler = self.handler or self._message_handler()
        try:
            self._bind_tokens(runtime)
            client = self._client_for()
            title = session_title(msg.text) if msg.starts_thread else None
            async with self._turns.track(msg.thread_key, msg.sender, client, title=title) as turn:
                turn.shared = not msg.is_one_to_one
                await self._run_watched(
                    runtime, turn, client, handler(runtime, ThreadStore(runtime.db), client, self._live, msg)
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Slack channel: handling a message from %s in %s failed", msg.user_id, msg.channel_id)

    async def _on_session_event(self, runtime: AgentRuntime, event: SessionEvent) -> None:
        """An agent-session event, acknowledged once (a redelivery changes nothing). A Stop cancels
        here, on the request — the work stops now, not after a task is scheduled — and what follows
        it (the session's status, a word to someone not allowed to stop) runs off the request."""
        if event.event_id and not await ThreadStore(runtime.db).first_event(
            self._live.team_id, f"session:{event.event_id}"
        ):
            logger.info("Slack: duplicate %s — already handled", type(event).__name__)
            return
        if isinstance(event, SessionStopped):
            outcome = self._turns.request_stop(event.thread, event.by, streaming_ts=event.streaming_ts)
            running = self._turns.running(event.thread)
            logger.info(
                "Slack: stop by %s in %s thread=%s — %s",
                event.by.user_id,
                event.thread.channel_id,
                event.thread.thread_ts,
                outcome.value,
            )
            self._spawn(self._after_stop(runtime, event, outcome, running))
        elif isinstance(event, SessionTitleChanged):
            # The conversation's own title is the first message's and is not renamed from Slack.
            logger.info(
                "Slack: session in %s thread=%s retitled by %s",
                event.thread.channel_id,
                event.thread.thread_ts,
                event.by.user_id,
            )
        elif isinstance(event, MessagesTabOpened) and self.suggested_prompts:
            self._spawn(self._offer_prompts(runtime, event))

    async def _after_stop(
        self, runtime: AgentRuntime, event: SessionStopped, outcome: StopOutcome, running: tuple[ActiveTurn, ...]
    ) -> None:
        """Take the session out of ``processing`` — Slack leaves that to the app — or tell the person
        why their Stop did nothing. A thread the channel never answered in (a listener's) is left
        alone."""
        self._bind_tokens(runtime)
        client = self._client_for()
        thread = event.thread
        try:
            if outcome is StopOutcome.STOPPED:
                for turn in running:
                    if turn.stopped:
                        await turn.session.settle("active")
            elif outcome is StopOutcome.NOTHING_RUNNING:
                store = ThreadStore(runtime.db)
                if await store.get_thread(thread.team_id, thread.channel_id, thread.thread_ts):
                    # Where several instances share the store the turn may run on another one: the
                    # Stop goes to it (ADR 0203), which settles the session when it stops. Otherwise
                    # nothing runs anywhere, and the session leaves `processing` here.
                    if not await StopRelay(store).publish(thread, event.by, streaming_ts=event.streaming_ts):
                        await self._turns.session(client, thread).settle("active")
            elif running:
                await client.post_ephemeral(
                    channel=thread.channel_id,
                    user=event.by.user_id,
                    thread_ts=thread.thread_ts,
                    text=STOP_NOT_YOURS.format(user=running[0].requester.user_id),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Slack: finishing a stop in %s failed", thread.channel_id, exc_info=True)

    async def _offer_prompts(self, runtime: AgentRuntime, event: MessagesTabOpened) -> None:
        self._bind_tokens(runtime)
        client = self._client_for()
        if not isinstance(client, AgentClient):
            return
        try:
            await client.set_suggested_prompts(
                channel=event.channel_id, prompts=self.suggested_prompts, title=self.suggested_prompts_title
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("Slack: suggested prompts not set for %s: %s", event.user.user_id, exc)

    async def _hand_to_listeners(self, runtime: AgentRuntime, envelope: dict, event: dict) -> bool:
        """Give the workspace's event to every listener — once per event id — and say whether one of
        them claimed it from the assistant (``listeners.py``)."""
        if not self.listeners:
            return False
        if envelope.get("type") != "event_callback" or envelope.get("team_id") != self._live.team_id:
            return False
        event_id = envelope.get("event_id")
        if not event_id or await ThreadStore(runtime.db).first_event(self._live.team_id, str(event_id)):
            self._bind_tokens(runtime)
            web = self._client_for().web
            for listener in self.listeners:
                self._spawn(self._listen(listener, envelope, web))
        claimed = False
        for listener in self.listeners:
            try:
                claimed = claimed or bool(listener.claims(event))
            except Exception:
                logger.exception("Slack listener %r: claims() failed", listener)
        return claimed

    @staticmethod
    async def _listen(listener: SlackListener, envelope: dict, web: Any) -> None:
        try:
            await listener.handle(envelope, web)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Slack listener %r: handling event %s failed", listener, envelope.get("event_id"))

    async def _act(self, runtime: AgentRuntime, payload: dict, action: dict) -> None:
        """One clicked action, dispatched by its ``action_id``."""
        action_id = str(action.get("action_id") or "")
        self._bind_tokens(runtime)
        client = self._client_for()
        try:
            if action_id == DELETE_ANSWER:
                await delete_answer(client, self._live.signing_secret, payload, action)
            elif action_id in (CONFIRM_TOOL, CANCEL_TOOL):
                resume = self._message_handler().resume(
                    runtime,
                    ThreadStore(runtime.db),
                    client,
                    self._live,
                    payload,
                    action,
                    approved=action_id == CONFIRM_TOOL,
                )
                await self._tracked(runtime, payload, client, resume, token=str(action.get("value") or ""))
            elif action_id in (ANSWER_CHOICE, DECLINE_ANSWER):
                answer = self._message_handler().answer(
                    runtime,
                    ThreadStore(runtime.db),
                    client,
                    self._live,
                    payload,
                    action,
                    decline=action_id == DECLINE_ANSWER,
                )
                token = str(action.get("value") or "") if action_id == DECLINE_ANSWER else choice_token(action)
                await self._tracked(runtime, payload, client, answer, token=token)
            elif is_follow_up(action_id):
                follow_up = self._message_handler().follow_up(
                    runtime, ThreadStore(runtime.db), client, self._live, payload, action
                )
                await self._tracked(runtime, payload, client, follow_up, token=(picked(action) or (None,))[0])
            elif action_id in (REMEMBER, FORGET):
                await self._message_handler().remember(
                    runtime,
                    ThreadStore(runtime.db),
                    client,
                    self._live,
                    payload,
                    action,
                    accepted=action_id == REMEMBER,
                )
            elif (listened := self._actions.get(action_id)) is not None:
                await listened(payload, action, client.web)
            else:
                logger.info("Slack: no handler for action %s", action_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Slack channel: handling action %s failed", action_id)

    async def _run_watched(
        self, runtime: AgentRuntime, turn: ActiveTurn, client: SlackClient, work: Awaitable[None]
    ) -> None:
        """Run a tracked turn's work as :func:`run_cancellable` does, and — where several instances
        share the store — watch for a Stop another instance received for its thread (ADR 0203),
        held to the stop policy here, where the turn runs."""
        relay = StopRelay(ThreadStore(runtime.db))
        watcher: asyncio.Task | None = None
        # Registered before the work starts — before the session shows Slack's Stop button — and
        # unregistered by its own token when it ends, so a Stop reaches this run and no successor.
        run = await relay.register(turn.thread, turn.requester)
        if run is not None:

            async def deliver(by: SlackUser, streaming_ts: tuple[str, ...]) -> None:
                outcome = self._turns.request_stop(turn.thread, by, streaming_ts=streaming_ts)
                logger.info("Slack: relayed stop by %s in %s — %s", by.user_id, turn.thread.channel_id, outcome.value)
                if outcome is StopOutcome.STOPPED:
                    await turn.session.settle("active")
                elif outcome is StopOutcome.NOT_ALLOWED:
                    try:
                        await client.post_ephemeral(
                            channel=turn.thread.channel_id,
                            user=by.user_id,
                            thread_ts=turn.thread.thread_ts,
                            text=STOP_NOT_YOURS.format(user=turn.requester.user_id),
                        )
                    except Exception:
                        logger.warning("Slack: could not answer a relayed stop", exc_info=True)

            watcher = asyncio.ensure_future(relay.watch(turn.thread, run, deliver))
        try:
            await run_cancellable(turn, work)
        finally:
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            try:
                await relay.unregister(turn.thread, run)
            except Exception:
                logger.warning("Slack: unregistering a run in %s failed", turn.thread.channel_id, exc_info=True)

    async def _tracked(
        self, runtime: AgentRuntime, payload: dict, client: SlackClient, work: Awaitable[None], *, token: str | None
    ) -> None:
        """A click that runs a whole turn (a confirmation, an answer, a follow-up question) as the
        thread's active turn — stoppable as a message's is, triggered by whoever clicked (the handler
        holds them to the asker). The thread is the one the button's pending row was offered in —
        written by this channel, so it wins over what the payload says — read without claiming it (the
        handler still claims it, once, as the asker); the payload's own container only where there is
        no row to read. Whether the thread is shared comes from the same row."""
        place: tuple[ThreadKey, SlackUser] | None = None
        shared: bool | None = None
        clicker_id = clicker(payload)
        if token and clicker_id:
            offered = await ThreadStore(runtime.db).peek_pending(token)
            if offered is not None and offered.team_id == self._live.team_id:
                place = (
                    ThreadKey(offered.team_id, offered.channel_id, offered.thread_ts),
                    SlackUser(self._live.team_id, clicker_id),
                )
                shared = offered.channel_type != "im"
        if place is None:
            place = _clicked_thread(payload, self._live.team_id)
            shared = _channel_type(payload) != "im"
        if place is None:
            await work
            return
        thread, clicked_by = place
        async with self._turns.track(thread, clicked_by, client) as turn:
            turn.shared = bool(shared)
            await self._run_watched(runtime, turn, client, work)

    def _client_for(self) -> SlackClient:
        if self._client is None:
            self._client = self.client_factory(self._live.tokens)
        return self._client

    def _bind_tokens(self, runtime: AgentRuntime) -> None:
        """A provider that keeps its token in the store (``RotatingBotToken``) learns where."""
        bind = getattr(self._live.tokens, "bind", None)
        if callable(bind):
            bind(runtime.db, self._live.team_id)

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


def _clicked_thread(payload: dict, team_id: str) -> tuple[ThreadKey, SlackUser] | None:
    """The thread a button was clicked in, and who clicked — ``None`` when the payload does not say
    (the click is then handled untracked: nothing to stop it by)."""
    container = payload.get("container") or {}
    message = payload.get("message") or {}
    channel = (payload.get("channel") or {}).get("id") or container.get("channel_id")
    thread_ts = container.get("thread_ts") or message.get("thread_ts")
    user = clicker(payload)
    if not (isinstance(channel, str) and channel and isinstance(thread_ts, str) and thread_ts and user):
        return None
    return ThreadKey(team_id, channel, thread_ts), SlackUser(team_id, user)


def _channel_type(payload: dict) -> str | None:
    channel = str((payload.get("channel") or {}).get("id") or (payload.get("container") or {}).get("channel_id") or "")
    return "im" if channel.startswith("D") else None


def _token_shown(bot_token: str | TokenProvider) -> str:
    """What the console's credential fact is told of the bot token: a provider counts as set."""
    return bot_token if isinstance(bot_token, str) else "provider"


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
    bot_token: str | TokenProvider | None = None,
    team_id: str | None = None,
    agent: str | None = None,
    app_name: str = DEFAULT_APP_NAME,
    long_answer_chars: int = DEFAULT_LONG_ANSWER_CHARS,
    offer_delete: bool = True,
    listeners: Sequence[SlackListener] = (),
    pending_ttl_s: float = 900.0,
    tenant: str | None = None,
    place_role: str | None = None,
    messaging_experience: MessagingExperience = "agent",
    suggested_prompts: Sequence[SuggestedPrompt | tuple[str, str]] = (),
    suggested_prompts_title: str | None = None,
    stop_policy: StopPolicy = requester_only,
    client_factory: Callable[[TokenProvider], SlackClient] = SdkSlackClient,
    handler: Handler | None = None,
) -> Extension:
    """The Slack channel, for ``app.add_channel(...)`` (ADR 0168, ADR 0175).

    ``signing_secret`` verifies that a request is Slack's, ``bot_token`` answers it, and
    ``team_id`` is the one workspace the channel trusts. Pass all three, or none while the Slack app
    does not exist yet (ADR 0182): the channel then serves nothing, and the console's Channels page
    shows the manifest to create the app from. Some but not all is refused at the call.
    ``bot_token`` is the ``xoxb-…`` string, or a :class:`TokenProvider` asked on every Slack call —
    :class:`RotatingBotToken` when the app has token rotation on (ADR 0178).
    ``agent`` pins Slack conversations to one registered agent (the server's default otherwise);
    ``app_name`` names the app in the manifest.
    ``long_answer_chars`` is where an answer stops being one message: past it the thread gets a lead
    and the whole answer as a ``.md`` file (scope ``files:write``; 1,000–12,000, default 12,000).
    ``offer_delete`` follows an answer in a shared channel with a button, for the asker alone, that
    deletes it (Interactivity on, ``POST /slack/interactions``).
    A turn that stops for a tool confirmation is followed by Confirm / Cancel for the asker; those
    buttons (and the memory ones) stay valid for ``pending_ttl_s`` seconds.
    ``listeners`` are an application's own bots on the same Slack app (:class:`SlackListener`):
    each hears every event once, may claim one from the assistant, and handles its buttons' clicks.
    ``tenant`` is the one tenant this workspace's shared places are bound to, and ``place_role`` the
    project role a newly enabled place starts with (ADR 0197): a channel or group DM an administrator
    enables in the console runs as its own account there, and nobody in it needs a linked account.
    Without ``tenant`` the bot answers 1:1 DMs only.
    ``messaging_experience`` is the Slack experience the generated manifest declares — ``"agent"``
    (``agent_view``, the default and the only one a new Slack app can use) or ``"assistant"`` for an
    existing app still on ``assistant_view``; Slack never lets an app move back.
    ``suggested_prompts`` (at most four, ``SuggestedPrompt`` or ``(title, message)``) are set at the
    top of the Messages tab when a person opens it, under ``suggested_prompts_title``.
    ``stop_policy`` decides who may stop a running reply with Slack's Stop button — by default only
    the person whose message started it (``participants_in_shared_spaces`` widens it to everyone of
    the workspace in a channel or group DM).
    ``client_factory`` and ``handler`` are seams for tests.

    To let people link their Slack account — without which nobody is answered — declare the account
    link on the app's connections catalog as well (``declare_connection``)."""
    if messaging_experience not in MESSAGING_EXPERIENCES:
        raise ValueError(f"messaging_experience must be one of {MESSAGING_EXPERIENCES}, got {messaging_experience!r}")
    prompts = tuple(p if isinstance(p, SuggestedPrompt) else SuggestedPrompt(*p) for p in suggested_prompts)
    if len(prompts) > MAX_SUGGESTED_PROMPTS:
        raise ValueError(f"Slack offers at most {MAX_SUGGESTED_PROMPTS} suggested prompts, got {len(prompts)}")
    settings = None
    if isinstance(bot_token, TokenProvider) or any(
        value and value.strip() for value in (signing_secret, bot_token, team_id)
    ):
        settings = SlackSettings(
            signing_secret=signing_secret or "",
            bot_token=bot_token or "",
            team_id=team_id or "",
            agent=agent,
            long_answer_chars=long_answer_chars,
            offer_delete=offer_delete,
            pending_ttl_s=pending_ttl_s,
            tenant=tenant,
            place_role=place_role,
        )
    channel = SlackChannel(
        settings,
        client_factory=client_factory,
        handler=handler,
        listeners=listeners,
        app_name=app_name,
        experience=messaging_experience,
        suggested_prompts=prompts,
        suggested_prompts_title=suggested_prompts_title,
        stop_policy=stop_policy,
    )
    return channel.extension()


__all__ = [
    "STOPPED_NOTE",
    "ActiveTurn",
    "ActiveTurns",
    "AgentClient",
    "AgentSession",
    "BlocksChunk",
    "Chunk",
    "MarkdownText",
    "MessagesTabOpened",
    "MessagingExperience",
    "PlanUpdate",
    "SessionEvent",
    "SessionStatus",
    "SessionStopped",
    "SessionTitleChanged",
    "SlackCallFailed",
    "SlackUser",
    "Source",
    "StopOutcome",
    "StopPolicy",
    "StreamNotOpen",
    "SuggestedPrompt",
    "TaskUpdate",
    "ThreadKey",
    "ViewedContext",
    "current_turn",
    "participants_in_shared_spaces",
    "requester_only",
    "BOT_EVENTS",
    "BOT_SCOPES",
    "CONNECTION_ID",
    "DEFAULT_USER_SCOPES",
    "EXTENSION_ID",
    "BotTokenUnavailable",
    "RotatingBotToken",
    "RotatingWebClient",
    "StaticToken",
    "TokenProvider",
    "PROVIDER",
    "SCHEMA",
    "Handler",
    "InboundMessage",
    "LINK_USER_SCOPES",
    "Listener",
    "SlackListener",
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
