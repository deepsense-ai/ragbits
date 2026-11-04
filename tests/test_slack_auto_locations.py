"""[ADR 0207] Automatic locations: with ``auto_enable_channels`` on, the first message addressed to the bot
in a public or private channel that is no location yet creates it — once, with the default location role
alone — and is answered as it in the same turn; nothing an operator decided is ever changed by it.

Driven through the real rb2-auth directory (``create_location_if_absent`` beside the manual
``provision_location``), the real Slack store and rb2-permissions, with a fake Slack whose
``conversations.info`` answers what each test needs. Pinned: one account under concurrent messages
and a manual enable racing the policy; a disabled location, a location whose account an operator made and a
location removed from the directory stay exactly as they are; the policy never runs for a group DM, a DM,
a Slack Connect channel, a conversation Slack does not describe, or another workspace; a missing read
scope is said in the thread; a retry after a partial creation adopts the account it made and nothing
else; a contributor without the create-only capability keeps every manual operation.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from rb2.core.identity import LocationCreation
from rb2.core.runtime import AgentRuntime
from rb2.slack import SlackSettings, slack
from rb2.slack.handler import DISABLED, MISSING_SLACK_SCOPE, NOT_ENABLED
from rb2.slack.i18n import tr
from rb2.slack.locations import AUTO_ACTOR, LOCATION_PROVIDER, location_subject

from tests.test_slack_handler import RecordingSlack
from tests.test_slack_locations import (  # noqa: F401 — the shared world fixture
    ROOM_ROLE,
    _act,
    _admin,
    _channel,
    _enable,
    _handle,
    _msg,
    _said,
    world,
)


class _ApiError(Exception):
    """What slack_sdk raises: the Slack answer rides on ``response``."""

    def __init__(self, response: dict) -> None:
        super().__init__(response.get("error"))
        self.response = response


class InfoWeb:
    """``conversations.info`` answered from a table — ``{channel: {...flags} | Exception}``."""

    def __init__(self) -> None:
        self.answers: dict[str, dict | Exception] = {}
        self.asked: list[str] = []

    async def conversations_info(self, *, channel: str) -> dict:
        self.asked.append(channel)
        await asyncio.sleep(0)  # let a concurrent message interleave here
        answer = self.answers.get(channel, {"is_channel": True, "name": channel.lower()})
        if isinstance(answer, Exception):
            raise answer
        return {"ok": True, "channel": answer}


class AutoSlack(RecordingSlack):
    def __init__(self) -> None:
        super().__init__()
        self.web = InfoWeb()


@pytest.fixture
def auto(world):  # noqa: F811 — the imported fixture, extended
    world["settings"] = replace(world["settings"], auto_enable_channels=True)
    world["slack"] = AutoSlack()
    return world


async def _account(state, channel: str):
    return await state["runtime"].location_account(LOCATION_PROVIDER, location_subject(state["team"], channel))


# --- the policy ---------------------------------------------------------------------------------------


async def test_off_by_default_nothing_is_created(world):  # noqa: F811
    channel = _channel(world, "OFF")
    world["slack"] = AutoSlack()
    await _handle(world, _msg(world, "UBOB", "hello", channel=channel, ts="1.0"))
    assert _said(world) == [tr(NOT_ENABLED).format(location="this channel")] and world["agent"].turns == []
    assert await _account(world, channel) is None and world["slack"].web.asked == []


async def test_the_first_mention_creates_the_location_once_and_runs_the_same_turn(auto):
    channel = _channel(auto, "NEW")
    await _handle(auto, _msg(auto, "UBOB", "plan the offsite", channel=channel, ts="1.0", kind=None))

    (turn,) = auto["agent"].turns
    account = await _account(auto, channel)
    assert account is not None and not account.disabled and account.roles == (ROOM_ROLE,)
    assert turn["principal"].is_service_account and turn["principal"].user_id == account.user_id
    assert turn["user"].roles == [ROOM_ROLE] and turn["user"].scopes == ["reports:read"]
    assert turn["mail"] is None  # the default role only: no connection, nobody's credential

    location = await auto["store"].get_location(auto["team"], channel)
    assert (location.enabled_via, location.enabled_by, location.requested_by) == ("auto", AUTO_ACTOR, "UBOB")
    assert location.name == channel.lower() and location.channel_type == "channel"
    (listed,) = [p for p in await _admin(auto).locations() if p.id == channel]
    assert listed.status == "enabled" and listed.connections == ()
    assert not any(binding["bound"] for binding in listed.bindings)  # no automatic binding
    facts = {fact.label: fact for fact in listed.facts}
    assert facts["Enabled by"].value == "the automatic policy" and "UBOB" in facts["Enabled by"].help

    await _handle(auto, _msg(auto, "UCAROL", "and the hotel?", channel=channel, ts="2.0"))
    assert len(auto["agent"].turns) == 2 and auto["agent"].turns[1]["principal"].user_id == account.user_id
    assert auto["slack"].web.asked == [channel]  # a location with a row is never looked up again


async def test_simultaneous_first_messages_create_one_account_and_both_run(auto):
    channel = _channel(auto, "RACE")
    await asyncio.gather(
        *(_handle(auto, _msg(auto, f"U{i}", f"hi {i}", channel=channel, ts=f"{i}.0")) for i in range(1, 5))
    )
    account = await _account(auto, channel)
    assert {turn["principal"].user_id for turn in auto["agent"].turns} == {account.user_id}
    assert len(auto["agent"].turns) == 4
    assert [p.channel_id for p in await auto["store"].list_locations(auto["team"])].count(channel) == 1


async def test_a_manual_enable_racing_the_policy_leaves_one_account(auto):
    channel = _channel(auto, "MIX")
    await asyncio.gather(
        _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0")),
        _act(auto, "enable", channel, channel_type="channel", name="mix"),
    )
    account = await _account(auto, channel)
    location = await auto["store"].get_location(auto["team"], channel)
    assert location.account_id == account.user_id and not account.disabled
    await _handle(auto, _msg(auto, "UBOB", "again", channel=channel, ts="2.0"))
    assert auto["agent"].turns[-1]["principal"].user_id == account.user_id


async def test_the_policy_asks_the_factory_for_each_new_location_and_keeps_them_apart(auto):
    auto["settings"] = replace(
        auto["settings"], default_service_account=lambda location: f"auto-{location.channel_id.lower()}"
    )
    one, two = _channel(auto, "FA"), _channel(auto, "FB")
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=one, ts="1.0"))
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=two, ts="2.0"))

    first, second = auto["agent"].turns
    assert first["principal"].user_id != second["principal"].user_id
    assert (await _account(auto, one)).name == f"auto-{one.lower()}"


async def test_a_factory_that_fails_leaves_the_channel_off_and_the_next_message_may_retry(auto):
    channel = _channel(auto, "FBAD")
    auto["settings"] = replace(auto["settings"], default_service_account=lambda location: 1 / 0)
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    assert await auto["store"].get_location(auto["team"], channel) is None and auto["agent"].turns == []

    auto["settings"] = replace(auto["settings"], default_service_account="slack")
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="2.0"))
    assert len(auto["agent"].turns) == 1


async def test_a_disabled_location_is_never_re_enabled_or_reset(auto):
    channel = _channel(auto, "DIS")
    await _enable(auto, channel)
    await _act(auto, "set_access", channel, roles=["mailer"])
    await _act(auto, "disable", channel)

    await asyncio.gather(*(_handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts=f"{i}.0")) for i in range(3)))
    account = await _account(auto, channel)
    location = await auto["store"].get_location(auto["team"], channel)
    assert location.disabled and account.roles == ("mailer",) and auto["agent"].turns == []
    assert auto["slack"].web.asked == []  # the row ends the policy before Slack is even asked


async def test_an_auto_created_location_keeps_what_an_operator_changed(auto):
    channel = _channel(auto, "KEEP")
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    await _act(auto, "set_access", channel, roles=["mailer"], direct_scopes=["reports:read"])
    await _act(auto, "disable", channel)
    await _handle(auto, _msg(auto, "UBOB", "hi again", channel=channel, ts="2.0"))
    account = await _account(auto, channel)
    location = await auto["store"].get_location(auto["team"], channel)
    assert location.disabled and account.roles == ("mailer",) and len(auto["agent"].turns) == 1

    await _act(auto, "enable", channel, channel_type="channel")  # the operator's re-enable restores what it held
    await _handle(auto, _msg(auto, "UBOB", "third", channel=channel, ts="3.0"))
    assert auto["agent"].turns[-1]["user"].roles == ["mailer"]

    # Switching the policy off changes no location it made.
    auto["settings"] = replace(auto["settings"], auto_enable_channels=False)
    await _handle(auto, _msg(auto, "UBOB", "fourth", channel=channel, ts="4.0"))
    assert len(auto["agent"].turns) == 3


async def test_an_account_the_policy_did_not_make_is_left_alone(auto):
    channel = _channel(auto, "PRE")
    # An operator's account with no row here (a crash between provisioning and the row, or a tenant's
    # rows erased): roles of its own, and disabled. The policy must neither adopt nor change it.
    await auto["runtime"].provision_location(
        provider=LOCATION_PROVIDER,
        subject=location_subject(auto["team"], channel),
        tenant_key=auto["tenant"],
        service_account="pre",
        roles=["mailer"],
    )
    await auto["runtime"].update_service_account(tenant_key=auto["tenant"], name="pre", disabled=True)
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    account = await _account(auto, channel)
    assert account.disabled and account.roles == ("mailer",) and auto["agent"].turns == []
    assert await auto["store"].get_location(auto["team"], channel) is None
    assert _said(auto) == [tr(NOT_ENABLED).format(location="this channel")]


async def test_a_location_removed_from_the_directory_is_not_recreated(auto):
    channel = _channel(auto, "GONE")
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    account = await _account(auto, channel)
    await auto["auth"].delete_user(account.user_id)
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="2.0"))
    assert await _account(auto, channel) is None and len(auto["agent"].turns) == 1


async def test_a_retry_after_a_partial_creation_adopts_its_own_account(auto):
    channel = _channel(auto, "PART")
    store, runtime = auto["store"], auto["runtime"]
    claim = await store.claim_location(
        auto["team"], channel, tenant_id=auto["tenant"], channel_type="channel", name="part", requested_by="UBOB"
    )
    made = await runtime.create_location_if_absent(
        provider=LOCATION_PROVIDER,
        subject=location_subject(auto["team"], channel),
        tenant_key=auto["tenant"],
        service_account="part",
        roles=[ROOM_ROLE],
        creation_key=claim.key,
    )
    assert made.created
    # ... and the process died before the row. The redelivered message finishes the job.
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    location = await store.get_location(auto["team"], channel)
    assert location.account_id == made.account.user_id and len(auto["agent"].turns) == 1

    # The same key against a different account, or a different key against this one, adopts nothing.
    again = await runtime.create_location_if_absent(
        provider=LOCATION_PROVIDER,
        subject=location_subject(auto["team"], channel),
        tenant_key=auto["tenant"],
        service_account="other",
        roles=["mailer"],
        creation_key="a-different-key",
    )
    assert not again.created and again.account.roles == (ROOM_ROLE,) and again.account.name == "part"


async def test_a_claim_left_under_another_tenant_is_given_up_never_adopted(auto):
    channel = _channel(auto, "MOVE")
    store, runtime = auto["store"], auto["runtime"]
    old_tenant = f"old-{auto['tenant']}"
    claim = await store.claim_location(
        auto["team"], channel, tenant_id=old_tenant, channel_type="channel", name="move", requested_by="UBOB"
    )
    await runtime.create_location_if_absent(
        provider=LOCATION_PROVIDER,
        subject=location_subject(auto["team"], channel),
        tenant_key=old_tenant,
        service_account="move",
        roles=[ROOM_ROLE],
        creation_key=claim.key,
    )
    # The deployment now trusts another tenant; the half-made location of the old one is not carried on.
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    assert await store.get_location(auto["team"], channel) is None and auto["agent"].turns == []
    assert _said(auto) == [tr(NOT_ENABLED).format(location="this channel")]
    # Nor on the next message: the orphan stays in its tenant, unadopted, for an operator.
    await _handle(auto, _msg(auto, "UBOB", "again", channel=channel, ts="2.0"))
    assert await store.get_location(auto["team"], channel) is None and auto["agent"].turns == []
    assert (await _account(auto, channel)).tenant_key == old_tenant


async def test_an_operator_change_between_creation_and_the_row_is_kept(auto, monkeypatch):
    """Paused after the account exists and before its row: an operator disables the account and
    changes its roles (the project's Users page reaches a location's account too). The row is written,
    the location resolves as disabled, and nothing the policy does re-enables or re-roles it."""
    channel = _channel(auto, "PAUSE")
    store, runtime = auto["store"], auto["runtime"]
    real = store.complete_location

    async def operator_first(claim, **kwargs):
        account = await _account(auto, channel)
        assert account is not None and not account.disabled  # created, not yet recorded
        await runtime.update_service_account(tenant_key=auto["tenant"], name="slack", disabled=True, roles=["mailer"])
        return await real(claim, **kwargs)

    monkeypatch.setattr(store, "complete_location", operator_first)
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    account = await _account(auto, channel)
    assert account.disabled and account.roles == ("mailer",) and auto["agent"].turns == []
    assert _said(auto) == [tr(DISABLED).format(location=f"#{channel.lower()}")]
    monkeypatch.setattr(store, "complete_location", real)
    await _handle(auto, _msg(auto, "UBOB", "again", channel=channel, ts="2.0"))
    account = await _account(auto, channel)
    assert account.disabled and account.roles == ("mailer",) and auto["agent"].turns == []


async def test_a_manual_enable_between_creation_and_the_row_wins(auto, monkeypatch):
    channel = _channel(auto, "WIN")
    store = auto["store"]
    real = store.complete_location

    async def operator_first(claim, **kwargs):
        await _act(auto, "enable", channel, channel_type="channel", name="by-hand")
        await _act(auto, "set_access", channel, roles=["mailer"])
        return await real(claim, **kwargs)

    monkeypatch.setattr(store, "complete_location", operator_first)
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    location = await store.get_location(auto["team"], channel)
    assert location.enabled_via == "operator" and location.name == "by-hand"
    (turn,) = auto["agent"].turns
    assert turn["user"].roles == ["mailer"]  # the operator's roles, never reset to the default


async def test_an_inconsistent_creation_writes_no_row(auto, monkeypatch):
    channel = _channel(auto, "ODD")
    runtime = auto["runtime"]
    real = runtime.create_location_if_absent

    async def disabled_answer(**kwargs):
        made = await real(**kwargs)
        return replace(made, account=replace(made.account, disabled=True))

    monkeypatch.setattr(runtime, "create_location_if_absent", disabled_answer)
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    assert await auto["store"].get_location(auto["team"], channel) is None and auto["agent"].turns == []


@pytest.mark.parametrize(
    "flags",
    [
        {"is_mpim": True, "is_private": True, "name": "mpdm-a--b"},
        {"is_im": True},
        {"is_channel": True, "is_ext_shared": True, "name": "partners"},
        {"name": "who-knows"},  # Slack names no type: unknown is never a channel
    ],
)
async def test_only_a_plain_channel_or_private_channel_is_created(auto, flags):
    channel = _channel(auto, "TYPE")
    auto["slack"].web.answers[channel] = flags
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0", kind=None))
    assert await _account(auto, channel) is None and auto["agent"].turns == []
    assert _said(auto) == [tr(NOT_ENABLED).format(location="this channel")]
    (listed,) = [p for p in await _admin(auto).locations() if p.id == channel]
    assert listed.status == "requested"


async def test_a_private_channel_is_created(auto):
    channel = _channel(auto, "PRIV")
    auto["slack"].web.answers[channel] = {"is_channel": False, "is_group": True, "is_private": True, "name": "exec"}
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0", kind="group"))
    assert (await auto["store"].get_location(auto["team"], channel)).channel_type == "group"
    assert len(auto["agent"].turns) == 1


async def test_a_group_dm_and_another_workspace_are_never_asked_about(auto):
    group = f"G{auto['tag']}"
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=group, ts="1.0", kind="mpim"))
    foreign = replace(_msg(auto, "UBOB", "hi", channel=_channel(auto, "FOR"), ts="2.0"), team_id="TOTHER")
    await _handle(auto, foreign)
    assert auto["slack"].web.asked == [] and auto["agent"].turns == []


@pytest.fixture
def group_dms(world):  # noqa: F811 — the imported fixture, extended
    world["settings"] = replace(world["settings"], auto_enable_group_dms=True)
    world["slack"] = AutoSlack()
    return world


async def test_a_group_dm_is_created_on_its_first_mention_when_group_dms_are_on(group_dms):
    group = f"G{group_dms['tag']}"
    group_dms["slack"].web.answers[group] = {"is_mpim": True, "is_private": True, "name": "mpdm-a--b"}
    await _handle(group_dms, _msg(group_dms, "UBOB", "hi", channel=group, ts="1.0", kind="mpim"))
    assert (await group_dms["store"].get_location(group_dms["team"], group)).channel_type == "mpim"
    assert len(group_dms["agent"].turns) == 1


async def test_group_dms_alone_never_create_a_channel(group_dms):
    channel = _channel(group_dms, "CHAN")
    await _handle(group_dms, _msg(group_dms, "UBOB", "hi", channel=channel, ts="1.0"))
    assert group_dms["slack"].web.asked == [] and group_dms["agent"].turns == []


async def test_a_missing_read_scope_is_said_and_noted(auto):
    channel = _channel(auto, "SCOPE")
    auto["slack"].web.answers[channel] = _ApiError({"ok": False, "error": "missing_scope", "needed": "channels:read"})
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0", kind=None))
    assert _said(auto) == [tr(MISSING_SLACK_SCOPE).format(scope="channels:read")]
    assert "administrator" in _said(auto)[0] and await _account(auto, channel) is None
    (listed,) = [p for p in await _admin(auto).locations() if p.id == channel]
    assert listed.status == "requested"


async def test_a_failed_lookup_is_not_a_channel(auto):
    channel = _channel(auto, "ERR")
    auto["slack"].web.answers[channel] = _ApiError({"ok": False, "error": "channel_not_found"})
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=channel, ts="1.0"))
    assert await _account(auto, channel) is None and _said(auto) == [tr(NOT_ENABLED).format(location="this channel")]


# --- configuration ------------------------------------------------------------------------------------


def test_the_policy_needs_a_tenant_and_a_default_role():
    base = {"signing_secret": "s", "bot_token": "xoxb", "team_id": "T1"}
    with pytest.raises(ValueError, match="tenant"):
        SlackSettings(**base, service_account_role="slack-location", auto_enable_channels=True)
    with pytest.raises(ValueError, match="service_account_role"):
        SlackSettings(**base, tenant="corp", auto_enable_channels=True)
    with pytest.raises(ValueError, match="True or False"):
        SlackSettings(**base, tenant="corp", service_account_role="r", auto_enable_channels="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tenant"):
        SlackSettings(**base, service_account_role="slack-location", auto_enable_group_dms=True)
    with pytest.raises(ValueError, match="credentials"):
        slack(auto_enable_channels=True)
    with pytest.raises(ValueError, match="credentials"):
        slack(auto_enable_group_dms=True)
    assert SlackSettings(**base).auto_enable_channels is False


def _env_flags():
    path = Path(__file__).resolve().parent.parent / "examples" / "_shared" / "env_flags.py"
    spec = importlib.util.spec_from_file_location("env_flags_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, False), ("", False), ("0", False), ("Off", False), ("TRUE", True), (" on ", True), ("1", True)],
)
def test_the_examples_flag_parser_is_strict_and_off_by_default(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("SLACK_AUTO_ENABLE_CHANNELS", raising=False)
    else:
        monkeypatch.setenv("SLACK_AUTO_ENABLE_CHANNELS", raw)
    assert _env_flags().env_flag("SLACK_AUTO_ENABLE_CHANNELS") is expected


@pytest.mark.parametrize("raw", ["ture", "enabled", "2", "yes please"])
def test_a_misspelt_flag_refuses_the_boot(monkeypatch, raw):
    monkeypatch.setenv("SLACK_AUTO_ENABLE_CHANNELS", raw)
    with pytest.raises(ValueError, match="SLACK_AUTO_ENABLE_CHANNELS"):
        _env_flags().env_flag("SLACK_AUTO_ENABLE_CHANNELS")


# --- a contributor without the create-only capability ------------------------------------------------


class ManualOnly:
    """An identity contributor that keeps locations the PR-before way: the full ``ServiceAccounts`` surface
    and resolution, and no ``create_location_if_absent`` — a third party's, written before ADR 0207."""

    def __init__(self, inner) -> None:
        self._inner = inner

    async def principal_for(self, provider, subject):
        return await self._inner.principal_for(provider, subject)

    async def link(self, **kwargs):
        return await self._inner.link(**kwargs)

    async def unlink(self, **kwargs):
        return await self._inner.unlink(**kwargs)

    async def provision_location(self, **kwargs):
        return await self._inner.provision_location(**kwargs)

    async def update_service_account(self, **kwargs):
        return await self._inner.update_service_account(**kwargs)

    async def location(self, provider, subject):
        return await self._inner.location(provider, subject)

    async def service_accounts(self, tenant_key):
        return await self._inner.service_accounts(tenant_key)


async def test_a_contributor_without_create_only_keeps_manual_locations_and_refuses_the_policy(auto):
    runtime = auto["runtime"]
    manual = ManualOnly(runtime.linked_identities[0])
    assert not isinstance(manual, LocationCreation)
    auto["runtime"] = AgentRuntime(
        db=runtime.db, adapters=runtime.adapters, extensions=runtime.extensions, linked_identities=[manual]
    )
    assert not auto["runtime"].creates_locations
    fresh = _channel(auto, "NOPE")
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=fresh, ts="1.0"))
    assert await _account(auto, fresh) is None and _said(auto) == [tr(NOT_ENABLED).format(location="this channel")]

    manual_location = _channel(auto, "MAN")
    await _enable(auto, manual_location)  # provision_location, as before
    await _act(auto, "disable", manual_location)
    await _enable(auto, manual_location)
    await _handle(auto, _msg(auto, "UBOB", "hi", channel=manual_location, ts="2.0"))
    assert len(auto["agent"].turns) == 1 and auto["agent"].turns[0]["principal"].is_service_account
