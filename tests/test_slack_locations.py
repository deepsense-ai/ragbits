"""Shared Slack locations, end to end: a channel or group DM an
administrator enabled runs as its own account — resolved by rb2-auth through the identity seam,
holding roles mapped by rb2-permissions and connections bound in rb2-connections — and a 1:1 DM
runs as the linked person.

Pinned: an unlinked participant in an enabled location is answered, as the location, with the person
recorded as the speaker; a location reaches neither another location's connection nor a participant's own;
a linked DM reaches the person's own connection; every revocation (unbind, a role taken away, disable)
lands on the next turn and the next click; confirmations are the asker's, once, and expire; a person's
thread from before the channel was a location continues as a fresh location conversation and the old one
stays theirs; and administration refuses what would cross a line (a DM, the Slack connection, an
unbound tenant). No FastAPI here: the channel is driven through its handler and its administration.
"""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest
from ag_ui.core import (
    Interrupt,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from rb2.auth.identity import LinkedIdentityDirectory, _project_access
from rb2.auth.session_store import AuthSessionStore, ServiceAccountSignInRefused
from rb2.connections import connections
from rb2.connections.store import ConnectionGrantStore
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.channel import ChannelAction, ChannelActionRefused
from rb2.core.identity import LinkRefused, Rejected, Resolved
from rb2.core.limits import FixedWindowLimit
from rb2.core.principal import Principal, Speaker
from rb2.core.registration import user_context_from
from rb2.core.runtime import AgentRuntime
from rb2.permissions import permissions
from rb2.slack import InboundMessage, SlackSettings, ThreadStore
from rb2.slack.account_link import slack_subject
from rb2.slack.admin import LocationAdministration
from rb2.slack.handler import DISABLED, NOT_ENABLED, NOT_LINKED, STARTING_OVER, MessageHandler
from rb2.slack.i18n import APP_NAME, tr
from rb2.slack.interactions import CONFIRM_TOOL, CONFIRMATION_EXPIRED, CONFIRMED
from rb2.slack.locations import LOCATION_PROVIDER, location_subject

from tests.test_slack_handler import RecordingSlack

GMAIL = "gmail"
ROOM_ROLE = "slack-room"


class TokenResolver:
    """A connection whose credential is whatever token its grant holds — enough to see whose grant a
    turn reached. Interactive, so it can be bound to a location — and says its key is one account's, as
    a resolver must for a location to hold it."""

    credential_scope = "account"

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        return f"{len(tenant_id)}:{tenant_id}:{user_id}" if user_id and tenant_id else ""

    async def resolve(self, grant, *, store, scope_key, connection_id):
        return grant.credential_data["token"] if grant is not None else None

    async def begin_authorize(self, *, scope_key, connection_id, store):
        state = uuid.uuid4().hex
        return f"https://idp.example/authorize?state={state}", state

    async def handle_callback(self, *, code, error, scope_key, connection_id, store) -> bool:
        await store.upsert_grant(
            scope_key=scope_key, connection_id=connection_id, credential_data={"token": code}, expires_at=None
        )
        return True

    def validate(self) -> None:
        pass


class GmailTools:
    def __init__(self, token: str) -> None:
        self.token = token

    async def whose_mail(self) -> str:
        """Whose mailbox this is."""
        return self.token


class Capturing:
    """The agent: records what each turn ran as and what it was offered, and may stop for a tool."""

    sdk = "stub"

    def __init__(self) -> None:
        self.turns: list[dict] = []
        self.interrupt_next = False
        #: The ``response_schema`` the next interrupt asks with (``None``: a plain tool approval).
        self.interrupt_schema: dict | None = None
        #: Extra events the next turn yields before it finishes.
        self.extra: list = []

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        run_input = ctx.run_input
        tools = {spec.name: spec for spec in ctx.capabilities.tools}
        mail = await tools["gmail__whose_mail"].handler() if "gmail__whose_mail" in tools else None
        if mail is not None and mail.startswith("Gmail is not connected"):
            mail = None  # the connections extension's placeholder: no credential reached this turn
        self.turns.append(
            {
                "principal": ctx.principal,
                "speaker": ctx.speaker,
                "user": user_context_from(ctx),
                "conversation_id": ctx.conversation_id,
                "memory": ctx.memory,
                "mail": mail,
                "tools": sorted(tools),
                "resume": list(run_input.resume or []),
                "forwarded": run_input.forwarded_props,
            }
        )
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
        yield TextMessageStartEvent(message_id=f"m-{run_input.run_id}", role="assistant")
        yield TextMessageContentEvent(message_id=f"m-{run_input.run_id}", delta="ok")
        for event in self.extra:
            yield event
        yield TextMessageEndEvent(message_id=f"m-{run_input.run_id}")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=MemoryStamp(sdk="stub", version="1"))
        outcome = None
        if self.interrupt_next and not run_input.resume:
            outcome = RunFinishedInterruptOutcome(
                type="interrupt",
                interrupts=[
                    Interrupt(id="int-1", reason="tool_call", message="Send the mail?")
                    if self.interrupt_schema is None
                    else Interrupt(
                        id="int-1", reason="ask", message="Which inbox?", response_schema=self.interrupt_schema
                    )
                ],
            )
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id, outcome=outcome)


@pytest.fixture
def world(db_conn):
    tag = uuid.uuid4().hex[:8].upper()
    team = f"T{tag}"
    tenant = f"corp-{tag.lower()}"
    conns = connections()
    conns.add(GMAIL, display_name="Gmail", resolver=TokenResolver(), restricted=True)
    conns.tools(GMAIL)(GmailTools)
    conns._db = db_conn  # what the app lifespan captures; no app here
    agent = Capturing()
    runtime = AgentRuntime(
        db=db_conn,
        adapters={"stub": agent},
        extensions={
            "connections": conns,
            "permissions": permissions(
                scopes=["connections:gmail", "connections:slack", "reports:read"],
                roles={ROOM_ROLE: ["reports:read"], "mailer": ["connections:gmail"], "slack": ["connections:slack"]},
                tenants=[tenant],
            ),
        },
        linked_identities=[LinkedIdentityDirectory(db_conn)],
    )
    settings = SlackSettings(
        signing_secret="sig",
        bot_token="xoxb",
        team_id=team,
        agent="stub",
        required_scope="connections:slack",
        tenant=tenant,
        service_account_role=ROOM_ROLE,
        pending_ttl_s=600,
    )
    return {
        "tag": tag,
        "team": team,
        "tenant": tenant,
        "runtime": runtime,
        "agent": agent,
        "settings": settings,
        "store": ThreadStore(db_conn),
        "slack": RecordingSlack(),
        "handler": MessageHandler(turn_cap=FixedWindowLimit(1000), append_interval_s=0.0),
        "auth": AuthSessionStore(db_conn),
        "directory": LinkedIdentityDirectory(db_conn),
    }


async def _linked_person(world, name: str, *, roles=("slack", "mailer")) -> tuple[str, Principal]:
    """A signed-up person of the world's tenant with a Slack link and a Gmail grant of their own."""
    email = f"{name}-{world['tag'].lower()}@corp.example"
    account = await world["auth"].upsert_user(email=email, name=name, email_verified=True, tenant_key=world["tenant"])
    await world["auth"].update_user_access(account.user_id, roles=list(roles), disabled=False)
    slack_user = f"U{name.upper()}{world['tag']}"
    await world["directory"].link(
        user_id=account.user_id,
        tenant_key=world["tenant"],
        provider="slack",
        subject=slack_subject(world["team"], slack_user),
        email=email,
        email_verified=True,
    )
    principal = Principal(user_id=account.user_id, tenant_key=world["tenant"], kind="person")
    await _grant(world, principal, f"{name}'s mail")
    return slack_user, principal


async def _grant(world, principal: Principal, token: str) -> None:
    scope_key = TokenResolver().scope_key_for(user_id=principal.user_id, tenant_id=principal.tenant_key)
    await ConnectionGrantStore(world["runtime"].db, tenant_id=principal.tenant_key).upsert_grant(
        scope_key=scope_key, connection_id=GMAIL, credential_data={"token": token}, expires_at=None
    )


def _admin(world) -> LocationAdministration:
    return LocationAdministration(world["runtime"], world["store"], world["settings"], None)


async def _act(world, action: str, location: str | None, **arguments):
    return await _admin(world).act(
        ChannelAction(name=action, by="ops@corp.example", location=location, arguments=arguments)
    )


async def _enable(world, channel: str, *, channel_type: str = "channel") -> Principal:
    await _act(
        world,
        "enable",
        channel,
        channel_type=channel_type,
        name=f"room-{channel.lower()}",
        service_account=_account_name(channel),
    )
    account = await world["runtime"].location_account(LOCATION_PROVIDER, location_subject(world["team"], channel))
    assert account is not None
    return Principal(user_id=account.user_id, tenant_key=account.tenant_key, kind="service_account")


def _account_name(channel: str) -> str:
    return f"sa-{channel.lower()}"


def _channel(world, label: str) -> str:
    return f"C{label}{world['tag']}"


def _msg(world, user: str, text: str, *, channel: str, ts: str, thread_ts=None, kind="channel", mention=True):
    return InboundMessage(
        team_id=world["team"],
        channel_id=channel,
        channel_type=kind,
        user_id=user,
        ts=ts,
        thread_ts=thread_ts or ts,
        text=text,
        is_mention=mention,
    )


async def _handle(world, msg: InboundMessage) -> None:
    await world["handler"](world["runtime"], world["store"], world["slack"], world["settings"], msg)


def _said(world) -> list[str]:
    return [text for _, _, text in world["slack"].posts]


# --- who a location's turn runs as ---------------------------------------------------------------------


async def test_an_unlinked_participant_is_answered_in_an_enabled_location_as_the_location(world):
    channel = _channel(world, "A")
    location = await _enable(world, channel)
    stranger = f"USTRANGER{world['tag']}"

    await _handle(world, _msg(world, stranger, "what's new?", channel=channel, ts="1.0"))

    assert _said(world) == [] and len(world["slack"].streams) == 1
    (turn,) = world["agent"].turns
    principal: Principal = turn["principal"]
    assert principal.is_service_account and (principal.user_id, principal.tenant_key) == (
        location.user_id,
        world["tenant"],
    )
    assert principal.email is None
    assert turn["speaker"] == Speaker("slack", slack_subject(world["team"], stranger))
    assert turn["user"].principal_kind == "service_account"
    assert turn["user"].speaker == {"provider": "slack", "subject": slack_subject(world["team"], stranger)}
    # The default location role, mapped by the project like anyone's — and nothing a person holds.
    assert turn["user"].roles == [ROOM_ROLE] and turn["user"].scopes == ["reports:read"]

    thread = await world["store"].get_thread(world["team"], channel, "1.0")
    assert thread.owner_user_id == location.user_id
    replay = await world["runtime"].read_conversation(principal, thread.conversation_id)
    assert replay["turns"][0]["user"]["speaker"] == {
        "provider": "slack",
        "subject": slack_subject(world["team"], stranger),
    }


async def test_a_location_reaches_neither_a_participants_own_connection_nor_another_locations(world):
    alice, alice_p = await _linked_person(world, "alice")
    one, two = _channel(world, "A"), _channel(world, "B")
    await _enable(world, one)
    location_two = await _enable(world, two)
    # Location two holds Gmail and has a mailbox bound; location one holds the scope but no binding.
    for channel in (one, two):
        await _act(world, "set_access", channel, roles=[ROOM_ROLE, "mailer"], direct_scopes=[])
    await _grant(world, location_two, "location two's shared mailbox")

    await _handle(world, _msg(world, alice, "read my mail", channel=one, ts="1.0"))
    await _handle(world, _msg(world, alice, "read the mail", channel=two, ts="2.0"))
    await _handle(world, _msg(world, alice, "read my mail", channel=f"D{world['tag']}", ts="3.0", kind="im"))

    in_one, in_two, in_dm = world["agent"].turns
    assert in_one["mail"] is None and in_one["principal"].is_service_account  # never alice's, never location two's
    # Not even a "connect it" placeholder: a location connects nothing itself — an operator binds.
    assert "gmail__whose_mail" not in in_one["tools"]
    assert in_two["mail"] == "location two's shared mailbox"
    # The linked 1:1 DM is alice's own: her connection, her roles.
    assert in_dm["mail"] == "alice's mail" and in_dm["principal"].user_id == alice_p.user_id
    assert in_dm["speaker"] is None and in_dm["user"].principal_kind == "person"
    # Memory is keyed by the turn's principal: the location's corpus is the location's, never alice's.
    assert {t["principal"].user_id for t in (in_one, in_two)}.isdisjoint({alice_p.user_id})
    # And the location's conversation is not in alice's web history.
    thread = await world["store"].get_thread(world["team"], one, "1.0")
    assert await world["runtime"].read_conversation(alice_p, thread.conversation_id) is None


async def test_an_unlinked_person_in_a_dm_is_told_how_to_link(world, monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/travel")
    await _handle(world, _msg(world, "UNOBODY", "hi", channel=f"D{world['tag']}", ts="1.0", kind="im"))
    assert _said(world) == [tr(NOT_LINKED)]
    assert world["agent"].turns == []


async def test_a_location_nobody_enabled_is_refused_and_offered_to_the_console(world):
    alice, _ = await _linked_person(world, "alice")
    channel = _channel(world, "X")
    await _handle(world, _msg(world, alice, "hello?", channel=channel, ts="1.0"))
    assert (
        _said(world) == [tr(NOT_ENABLED).format(location="this channel")] and world["agent"].turns == []
    )  # not personal

    (listed,) = [p for p in await _admin(world).locations() if p.id == channel]
    assert listed.status == "requested"
    assert await _act(world, "dismiss", channel) == {"dismissed": True}
    assert [p for p in await _admin(world).locations() if p.id == channel] == []


async def test_in_a_locations_thread_only_the_askers_own_unnamed_replies_continue_it(world):
    channel = _channel(world, "A")
    await _enable(world, channel)
    asker, other = f"UASK{world['tag']}", f"UOTHER{world['tag']}"
    await _handle(world, _msg(world, asker, "who knows Komodo?", channel=channel, ts="1.0"))

    def reply(user: str, ts: str, **kw):
        return _msg(world, user, "words", channel=channel, ts=ts, thread_ts="1.0", mention=False, **kw)

    await _handle(world, reply(other, "1.1"))
    await _handle(world, replace(reply(asker, "1.2"), mentions_others=True))
    assert len(world["agent"].turns) == 1

    await _handle(world, reply(asker, "1.3"))
    assert len(world["agent"].turns) == 2

    await _handle(world, _msg(world, other, "and me?", channel=channel, ts="1.4", thread_ts="1.0"))
    await _handle(world, reply(asker, "1.5"))
    assert len(world["agent"].turns) == 3


async def test_a_group_dm_is_a_location_asked_by_name_and_never_a_persons(world):
    alice, alice_p = await _linked_person(world, "alice")
    group = f"G{world['tag']}"
    await _handle(world, _msg(world, alice, "chatting", channel=group, ts="1.0", kind="mpim", mention=False))
    assert _said(world) == []  # not addressed: a group DM is asked by name
    await _handle(world, _msg(world, alice, "hey bot", channel=group, ts="2.0", kind="mpim"))
    assert _said(world) == [tr(NOT_ENABLED).format(location="this group DM")]

    await _enable(world, group, channel_type="mpim")
    await _handle(world, _msg(world, alice, "hey bot", channel=group, ts="3.0", kind="mpim"))
    (turn,) = world["agent"].turns
    assert (
        turn["principal"].is_service_account and turn["principal"].user_id != alice_p.user_id and turn["mail"] is None
    )


# --- revocation lands on the next turn ----------------------------------------------------------------


async def test_unbinding_a_role_or_disabling_lands_on_the_next_turn(world):
    channel = _channel(world, "A")
    location = await _enable(world, channel)
    await _act(world, "set_access", channel, roles=["mailer"], direct_scopes=["reports:read"])
    await _grant(world, location, "team mailbox")
    speaker = f"UBOB{world['tag']}"

    await _handle(world, _msg(world, speaker, "one", channel=channel, ts="1.0"))
    assert world["agent"].turns[-1]["mail"] == "team mailbox"
    assert world["agent"].turns[-1]["user"].scopes == ["connections:gmail", "reports:read"]

    assert await _act(world, "unbind_connection", channel, connection=GMAIL) == {"removed": True}
    await _handle(world, _msg(world, speaker, "two", channel=channel, ts="2.0"))
    assert world["agent"].turns[-1]["mail"] is None

    await _grant(world, location, "team mailbox")
    await _act(world, "set_access", channel, roles=[], direct_scopes=[])
    await _handle(world, _msg(world, speaker, "three", channel=channel, ts="3.0"))
    assert world["agent"].turns[-1]["mail"] is None and world["agent"].turns[-1]["user"].scopes == []

    await _act(world, "disable", channel)
    await _handle(world, _msg(world, speaker, "four", channel=channel, ts="4.0"))
    assert (
        _said(world)[-1] == tr(DISABLED).format(location=f"#room-{channel.lower()}") and len(world["agent"].turns) == 3
    )
    listed = {p.id: p for p in await _admin(world).locations()}
    assert listed[channel].status == "disabled"

    # Re-enabled as it was left: no reset to the default role.
    await _enable(world, channel)
    await _handle(world, _msg(world, speaker, "five", channel=channel, ts="5.0"))
    assert world["agent"].turns[-1]["user"].roles == []


async def test_binding_a_connection_starts_a_consent_bound_to_the_locations_grant(world):
    channel = _channel(world, "A")
    location = await _enable(world, channel)
    with pytest.raises(ChannelActionRefused, match="does not hold"):
        await _act(world, "bind_connection", channel, connection=GMAIL)
    await _act(world, "set_access", channel, roles=["mailer"], direct_scopes=[])

    answer = await _act(world, "bind_connection", channel, connection=GMAIL)
    state = answer["authorize_url"].split("state=")[1]
    store = ConnectionGrantStore(world["runtime"].db, tenant_id=world["tenant"])
    consumed = await store.consume_oauth_state(state)
    assert consumed.scope_key == TokenResolver().scope_key_for(user_id=location.user_id, tenant_id=world["tenant"])
    assert consumed.connection_id == GMAIL


# --- buttons ---------------------------------------------------------------------------------------


async def test_a_locations_confirmation_is_the_askers_once_and_dies_with_the_location(world):
    channel = _channel(world, "A")
    await _enable(world, channel)
    world["agent"].interrupt_next = True
    bob, carol = f"UBOB{world['tag']}", f"UCAROL{world['tag']}"
    slack = world["slack"]

    await _handle(world, _msg(world, bob, "mail the team", channel=channel, ts="1.0"))
    token = slack.buttons()[CONFIRM_TOOL]

    async def click(user: str) -> None:
        payload = {"user": {"id": user}, "response_url": "https://hooks.slack.com/actions/x"}
        await world["handler"].resume(
            world["runtime"], world["store"], slack, world["settings"], payload, {"value": token}, approved=True
        )

    await click(carol)  # another member of the location: not theirs, nothing spent
    assert slack.responses[-1]["text"].startswith("Only <@") and len(world["agent"].turns) == 1
    await click(bob)
    assert slack.responses[-1]["text"] == CONFIRMED and world["agent"].turns[-1]["resume"]
    assert world["agent"].turns[-1]["principal"].is_service_account
    await click(bob)  # a second click
    assert slack.responses[-1]["text"] == CONFIRMATION_EXPIRED and len(world["agent"].turns) == 2

    # A button posted before the location was disabled resumes nothing after it.
    await _handle(world, _msg(world, bob, "mail them again", channel=channel, ts="2.0"))
    token = slack.buttons()[CONFIRM_TOOL]
    await _act(world, "disable", channel)
    await click(bob)
    assert (
        _said(world)[-1] == tr(DISABLED).format(location=f"#room-{channel.lower()}") and len(world["agent"].turns) == 3
    )


async def test_an_expired_location_confirmation_is_refused(world):
    from dataclasses import replace

    world["settings"] = replace(world["settings"], pending_ttl_s=0)
    channel = _channel(world, "A")
    await _enable(world, channel)
    world["agent"].interrupt_next = True
    bob = f"UBOB{world['tag']}"
    await _handle(world, _msg(world, bob, "mail the team", channel=channel, ts="1.0"))
    payload = {"user": {"id": bob}, "response_url": "https://hooks.slack.com/actions/x"}
    await world["handler"].resume(
        world["runtime"],
        world["store"],
        world["slack"],
        world["settings"],
        payload,
        {"value": world["slack"].buttons()[CONFIRM_TOOL]},
        approved=True,
    )
    assert world["slack"].responses[-1]["text"] == CONFIRMATION_EXPIRED and len(world["agent"].turns) == 1


# --- the transition ----------------------------------------------------------------------


async def test_a_persons_thread_from_before_the_location_starts_over_and_the_old_one_stays_theirs(world):
    alice, alice_p = await _linked_person(world, "alice")
    channel = _channel(world, "A")
    # A thread alice started in this channel before it was a location: hers, with a turn of hers in it.
    old, _ = await world["store"].get_or_create_thread(
        world["team"], channel, "1.0", tenant_id=alice_p.tenant_key, owner_user_id=alice_p.user_id
    )
    from ag_ui.core import RunAgentInput, UserMessage

    handle = await world["runtime"].run_turn(
        Principal(user_id=alice_p.user_id, tenant_key=alice_p.tenant_key, roles=["slack", "mailer"]),
        RunAgentInput(
            thread_id=old.conversation_id,
            run_id="r-old",
            state={},
            messages=[UserMessage(id="u-old", role="user", content="my private plans")],
            tools=[],
            context=[],
            forwarded_props={"agent": "stub"},
        ),
        channel="slack",
    )
    async for _event in handle:
        pass
    assert world["agent"].turns[-1]["mail"] == "alice's mail"

    location = await _enable(world, channel)
    bob = f"UBOB{world['tag']}"
    await _handle(world, _msg(world, bob, "continuing", channel=channel, ts="2.0", thread_ts="1.0"))

    assert _said(world) == [STARTING_OVER]
    fresh = world["agent"].turns[-1]
    assert fresh["principal"].user_id == location.user_id and fresh["conversation_id"] != old.conversation_id
    assert fresh["memory"] is None and fresh["mail"] is None  # nothing of alice's conversation came along
    thread = await world["store"].get_thread(world["team"], channel, "1.0")
    assert (thread.conversation_id, thread.owner_user_id) == (fresh["conversation_id"], location.user_id)
    # Alice's conversation is untouched, still hers, and not the location's to read.
    kept = await world["runtime"].read_conversation(alice_p, old.conversation_id)
    assert kept["owned"] and [t["user"]["content"] for t in kept["turns"]] == ["my private plans"]
    assert await world["runtime"].read_conversation(fresh["principal"], old.conversation_id) is None

    await _handle(world, _msg(world, bob, "and again", channel=channel, ts="3.0", thread_ts="1.0"))
    assert _said(world) == [STARTING_OVER]  # said once; the thread is the location's now
    assert world["agent"].turns[-1]["conversation_id"] == fresh["conversation_id"]


# --- administration refuses what crosses a line ---------------------------------------------------


async def test_administration_refuses_a_dm_the_slack_connection_and_an_unbound_tenant(world):
    from dataclasses import replace

    with pytest.raises(ChannelActionRefused, match="one person's"):
        await _act(world, "enable", f"D{world['tag']}", channel_type="im")
    channel = _channel(world, "A")
    with pytest.raises(ChannelActionRefused, match="one person's"):
        await _act(world, "enable", channel, channel_type="im")
    with pytest.raises(ChannelActionRefused, match="never enabled"):
        await _act(world, "disable", channel)
    await _enable(world, channel)
    with pytest.raises(ChannelActionRefused, match="Slack connection"):
        await _act(world, "bind_connection", channel, connection="slack")
    with pytest.raises(ChannelActionRefused):
        await _act(world, "set_access", channel, roles=[], direct_scopes=["not:a-scope"])
    world["settings"] = replace(world["settings"], tenant=None)
    with pytest.raises(ChannelActionRefused, match="not bound to a tenant"):
        await _act(world, "enable", _channel(world, "B"), channel_type="channel")


# --- the identity seam refuses every person path into a location ---------------------------------------


async def test_a_location_account_is_nobodys_sign_in_and_never_a_persons_link(world, db_conn):
    channel = _channel(world, "A")
    location = await _enable(world, channel)
    directory, store = world["directory"], world["auth"]

    with pytest.raises(LinkRefused):
        await directory.link(
            user_id=location.user_id,
            tenant_key=world["tenant"],
            provider="slack",
            subject=slack_subject(world["team"], "UANY"),
            email=None,
            email_verified=False,
        )
    # A credential naming the location's id on the HTTP path (an assertion, an embed token).
    refused = await _project_access(store, Principal(user_id=location.user_id, tenant_key=world["tenant"]))
    assert isinstance(refused, Rejected) and refused.status_code == 403
    with pytest.raises(ServiceAccountSignInRefused):
        await store.upsert_user(
            email=None,
            name="x",
            provider=LOCATION_PROVIDER,
            subject=location_subject(world["team"], channel),
            email_verified=True,
        )
    resolved = await directory.principal_for(LOCATION_PROVIDER, location_subject(world["team"], channel))
    assert isinstance(resolved, Resolved) and resolved.principal.is_service_account
    with pytest.raises(LinkRefused, match="different organisation"):
        await directory.provision_location(
            provider=LOCATION_PROVIDER,
            subject=location_subject(world["team"], channel),
            tenant_key="another-tenant",
            service_account="elsewhere",
            roles=[],
        )


async def test_a_location_turn_without_a_speaker_is_refused_by_the_runtime(world):
    from ag_ui.core import RunAgentInput, UserMessage

    location = Principal(user_id="acct-location", tenant_key=world["tenant"], kind="service_account")
    with pytest.raises(ValueError, match="speaker"):
        await world["runtime"].run_turn(
            location,
            RunAgentInput(
                thread_id="t",
                run_id="r",
                state={},
                messages=[UserMessage(id="u", role="user", content="hi")],
                tools=[],
                context=[],
                forwarded_props={"agent": "stub"},
            ),
            channel="slack",
        )


# --- the native Stop, through the channel and the integrated handler ------------------------------


async def test_a_native_stop_in_a_location_is_the_requesters_and_cancels_the_turn_handle(world):
    import asyncio

    from rb2.slack import SlackChannel, StopOutcome
    from rb2.slack.events import SlackUser
    from rb2.slack.renderer import STOPPED_NOTE

    channel_id = _channel(world, "A")
    location = await _enable(world, channel_id)
    started, torn_down = asyncio.Event(), asyncio.Event()
    seen: list = []

    class Holding(Capturing):
        async def _gen(self, ctx):
            seen.append(ctx)
            yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            yield TextMessageStartEvent(message_id="m1", role="assistant")
            yield TextMessageContentEvent(message_id="m1", delta="Working on it")
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                torn_down.set()
                raise

    world["runtime"].adapters["stub"] = Holding()
    slack = world["slack"]
    channel = SlackChannel(world["settings"], client_factory=lambda tokens: slack, handler=world["handler"])
    bob, carol = f"UBOB{world['tag']}", f"UCAROL{world['tag']}"
    msg = _msg(world, bob, "a long job", channel=channel_id, ts="1.0")

    running = asyncio.ensure_future(channel._handle(world["runtime"], msg))
    await asyncio.wait_for(started.wait(), 5)
    (active,) = channel.turns.running(msg.thread_key)
    # Who asked and who it runs as are kept apart: the speaker stops it, the location executes it.
    assert active.requester == msg.sender and active.principal.user_id == location.user_id and active.shared
    assert channel.turns.request_stop(msg.thread_key, SlackUser(world["team"], carol)) is StopOutcome.NOT_ALLOWED
    assert not torn_down.is_set()
    assert channel.turns.request_stop(msg.thread_key, msg.sender) is StopOutcome.STOPPED
    await asyncio.wait_for(running, 5)

    assert torn_down.is_set()  # the SDK run itself was torn down, through the bound TurnHandle
    (stream,) = slack.streams
    # Ended with the note; the location context line of a first reply follows it.
    assert stream["stopped"] and "".join(stream["chunks"]).split("\n\n_Using ")[0].endswith(STOPPED_NOTE)
    assert slack.ephemerals == []  # nothing is offered after a reply cut short
    thread = await world["store"].get_thread(world["team"], channel_id, "1.0")
    for _ in range(50):
        replay = await world["runtime"].read_conversation(location, thread.conversation_id)
        if replay and replay["turns"]:
            break
        await asyncio.sleep(0.05)
    # Recorded as cancelled, with exactly the prefix that was delivered, under the speaker's name.
    assert replay["status"] == "cancelled"
    (recorded,) = replay["turns"]
    assert [e.get("delta") for e in recorded["events"] if e["type"] == "TEXT_MESSAGE_CONTENT"] == ["Working on it"]
    assert recorded["user"]["speaker"]["subject"] == slack_subject(world["team"], bob)


async def test_a_locations_question_slack_cannot_collect_is_declined_by_the_asker_and_links_nothing(world):
    from rb2.slack.interactions import DECLINE_ANSWER

    channel = _channel(world, "A")
    await _enable(world, channel)
    world["agent"].interrupt_next = True
    world["agent"].interrupt_schema = {"type": "string"}
    bob, carol = f"UBOB{world['tag']}", f"UCAROL{world['tag']}"
    slack = world["slack"]
    await _handle(world, _msg(world, bob, "mail the team", channel=channel, ts="1.0"))
    ((decline,),) = [b["elements"] for b in slack.ephemerals[-1]["blocks"] if b["type"] == "actions"]
    assert decline["action_id"] == DECLINE_ANSWER and slack.ephemerals[-1]["user"] == bob
    assert "http" not in str(slack.ephemerals[-1]["blocks"])  # nobody signs in as a location: no web-app link

    async def click(user: str) -> None:
        payload = {"user": {"id": user}, "response_url": "https://hooks.slack.com/actions/x"}
        await world["handler"].answer(
            world["runtime"], world["store"], slack, world["settings"], payload, decline, decline=True
        )

    await click(carol)
    assert slack.responses[-1]["text"].startswith("Only <@") and len(world["agent"].turns) == 1
    await click(bob)
    resumed = world["agent"].turns[-1]
    assert [(e.interrupt_id, e.status) for e in resumed["resume"]] == [("int-1", "cancelled")]
    assert resumed["principal"].is_service_account and resumed["speaker"] is not None


async def test_a_locations_follow_up_says_who_asked_under_its_one_answer_and_runs_as_the_location(world):
    from ag_ui.core import CustomEvent

    channel = _channel(world, "A")
    await _enable(world, channel)
    world["agent"].extra = [CustomEvent(name="ragbits.followup_messages", value={"messages": ["Who else?"]})]
    bob = f"UBOB{world['tag']}"
    slack = world["slack"]
    await _handle(world, _msg(world, bob, "mail the team", channel=channel, ts="1.0"))
    world["agent"].extra = []
    # One control under the answer: the suggested question, then Delete answer.
    (button,), (delete,) = [b["elements"] for b in slack.ephemerals[-1]["blocks"] if b["type"] == "actions"]
    assert delete["style"] == "danger"
    payload = {"user": {"id": bob}, "response_url": "https://hooks.slack.com/actions/x"}
    button = {**button, "action_ts": "2.0"}
    posted = len(slack.posts)
    await world["handler"].follow_up(world["runtime"], world["store"], slack, world["settings"], payload, button)
    assert len(slack.posts) == posted  # no message of its own: the answer says who asked
    assert f"<@{bob}> asked: Who else?" in slack.streamed_text(-1)
    asked = world["agent"].turns[-1]
    assert asked["forwarded"]["slack"]["ts"] == "2.0"
    assert (
        asked["principal"].is_service_account and asked["conversation_id"] == world["agent"].turns[0]["conversation_id"]
    )


async def test_a_disabled_location_is_refused_under_the_applications_name(world):
    channel = _channel(world, "N")
    await _enable(world, channel)
    await _act(world, "disable", channel)
    token = APP_NAME.set("Acme Assistant")
    try:
        await _handle(world, _msg(world, f"UBOB{world['tag']}", "hi", channel=channel, ts="1.0"))
        expected = tr(DISABLED).format(location=f"#room-{channel.lower()}")
    finally:
        APP_NAME.reset(token)
    assert _said(world)[-1] == expected and world["agent"].turns == []
