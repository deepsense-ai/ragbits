"""Service accounts shared by locations (ADR 0220).

Pinned: locations on one account run as that one principal and share what it holds; a location's own
switch stops only it while the account's stops all of them; moving a location starts its threads over
as the new account; a new account starts with the default role and an existing one keeps its own; a
name is unique in its tenant; and neither a name's identity nor an unknown kind ever reaches a person
path.
"""

# ruff: noqa: F811 — `world` is imported as the fixture these tests build on

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from rb2.auth.identity import SERVICE_ACCOUNT_PROVIDER
from rb2.auth.session_store import PERSON_KIND, SERVICE_ACCOUNT_KIND, account_kind
from rb2.core.channel import ChannelActionRefused
from rb2.core.identity import Absent, LinkRefused, Rejected
from rb2.slack.admin import LocationAdministration
from rb2.slack.config import NewLocation
from rb2.slack.handler import DISABLED, STARTING_OVER
from rb2.slack.locations import LOCATION_PROVIDER, location_subject

from tests.test_slack_locations import ROOM_ROLE, _act, _channel, _handle, _msg, _said, world  # noqa: F401


async def _enable_on(world: dict[str, Any], channel: str, account: str) -> None:
    await _act(world, "enable", channel, channel_type="channel", name=channel.lower(), service_account=account)


async def _listed(world: dict[str, Any], channel: str) -> Any:
    locations = await LocationAdministration(world["runtime"], world["store"], world["settings"], None).locations()
    return next(location for location in locations if location.id == channel)


async def test_locations_on_one_account_run_as_it_and_list_each_other(world: dict[str, Any]) -> None:
    one, two = _channel(world, "A"), _channel(world, "B")
    await _enable_on(world, one, "support")
    await _enable_on(world, two, "support")

    await _handle(world, _msg(world, "UANN", "hi", channel=one, ts="1.0"))
    await _handle(world, _msg(world, "UBOB", "hi", channel=two, ts="2.0"))

    first, second = world["agent"].turns
    assert first["principal"].user_id == second["principal"].user_id
    assert first["principal"].is_service_account
    assert (await _listed(world, one)).shared_with == (f"#{two.lower()}",)
    assert (await _listed(world, two)).service_account == "support"
    assert (await _listed(world, two)).service_accounts == ("support",)


async def test_changing_a_locations_access_changes_every_location_on_its_account(world: dict[str, Any]) -> None:
    one, two = _channel(world, "A"), _channel(world, "B")
    await _enable_on(world, one, "support")
    await _enable_on(world, two, "support")

    await _act(world, "set_access", one, roles=["mailer"])

    assert tuple((await _listed(world, two)).roles) == ("mailer",)


async def test_disabling_a_location_leaves_the_others_on_its_account_answering(world: dict[str, Any]) -> None:
    one, two = _channel(world, "A"), _channel(world, "B")
    await _enable_on(world, one, "support")
    await _enable_on(world, two, "support")

    await _act(world, "disable", one)
    await _handle(world, _msg(world, "UANN", "hi", channel=one, ts="1.0"))
    await _handle(world, _msg(world, "UBOB", "hi", channel=two, ts="2.0"))

    assert len(world["agent"].turns) == 1
    assert _said(world)[0] == DISABLED.format(location=f"#{one.lower()}")
    assert (await _listed(world, one)).status == "disabled"
    assert (await _listed(world, two)).status == "enabled"

    await _act(world, "enable", one, channel_type="channel")
    await _handle(world, _msg(world, "UANN", "again", channel=one, ts="3.0"))
    assert len(world["agent"].turns) == 2
    assert (await _listed(world, one)).service_account == "support"


async def test_disabling_a_service_account_stops_all_of_its_locations_until_it_is_enabled(
    world: dict[str, Any],
) -> None:
    one, two = _channel(world, "A"), _channel(world, "B")
    await _enable_on(world, one, "support")
    await _enable_on(world, two, "support")

    await _act(world, "disable_service_account", one)
    await _handle(world, _msg(world, "UBOB", "hi", channel=two, ts="1.0"))
    assert world["agent"].turns == []
    listed = await _listed(world, two)
    assert listed.status == "disabled" and listed.service_account_disabled

    await _act(world, "enable_service_account", two)
    await _handle(world, _msg(world, "UBOB", "again", channel=two, ts="2.0"))
    assert len(world["agent"].turns) == 1


async def test_assigning_a_location_moves_its_turns_and_starts_its_threads_over(world: dict[str, Any]) -> None:
    channel = _channel(world, "A")
    await _enable_on(world, channel, "support")
    await _handle(world, _msg(world, "UANN", "first", channel=channel, ts="1.0"))
    before = await world["store"].get_thread(world["team"], channel, "1.0")

    await _act(world, "assign", channel, service_account="sales")
    await _handle(world, _msg(world, "UANN", "second", channel=channel, ts="1.1", thread_ts="1.0"))

    after = await world["store"].get_thread(world["team"], channel, "1.0")
    first, second = world["agent"].turns
    assert first["principal"].user_id != second["principal"].user_id
    assert after.conversation_id != before.conversation_id
    assert STARTING_OVER in _said(world)
    assert (await world["store"].get_location(world["team"], channel)).account_id == second["principal"].user_id


async def test_a_disabled_location_stays_disabled_when_it_is_assigned(world: dict[str, Any]) -> None:
    channel = _channel(world, "A")
    await _enable_on(world, channel, "support")
    await _act(world, "disable", channel)

    await _act(world, "assign", channel, service_account="sales")

    assert (await _listed(world, channel)).status == "disabled"


async def test_a_new_account_starts_with_the_default_role_and_an_existing_one_keeps_its_own(
    world: dict[str, Any],
) -> None:
    one, two = _channel(world, "A"), _channel(world, "B")
    await _enable_on(world, one, "support")
    assert tuple((await _listed(world, one)).roles) == (ROOM_ROLE,)

    await _act(world, "set_access", one, roles=["mailer"])
    await _enable_on(world, two, "support")

    assert tuple((await _listed(world, two)).roles) == ("mailer",)


async def test_enabling_without_a_name_uses_the_default_account(world: dict[str, Any]) -> None:
    one, two = _channel(world, "A"), _channel(world, "B")
    await _act(world, "enable", one, channel_type="channel")
    await _act(world, "enable", two, channel_type="channel")

    assert (await _listed(world, one)).service_account == world["settings"].default_service_account
    assert len((await _listed(world, one)).shared_with) == 1


async def test_a_factory_chooses_the_default_account_for_each_location(world: dict[str, Any]) -> None:
    seen: list[NewLocation] = []

    async def per_channel(location: NewLocation) -> str:
        seen.append(location)
        return f"room-{location.channel_id.lower()}"

    world["settings"] = replace(world["settings"], default_service_account=per_channel)
    one, two = _channel(world, "A"), _channel(world, "B")
    await _act(world, "enable", one, channel_type="group", name="private")
    await _act(world, "enable", two, channel_type="channel")

    assert (await _listed(world, one)).service_account == f"room-{one.lower()}"
    assert (await _listed(world, one)).shared_with == ()
    assert seen[0] == NewLocation(world["team"], one, "group", "private")


async def test_a_factory_does_not_run_when_an_operator_names_the_account(world: dict[str, Any]) -> None:
    def never(location: NewLocation) -> str:
        raise AssertionError(location)

    world["settings"] = replace(world["settings"], default_service_account=never)
    channel = _channel(world, "A")
    await _enable_on(world, channel, "support")
    await _act(world, "disable", channel)
    await _act(world, "enable", channel, channel_type="channel")

    assert (await _listed(world, channel)).service_account == "support"


@pytest.mark.parametrize("factory", [lambda location: "Not A Name", lambda location: 1 / 0])
async def test_a_factory_that_fails_enables_nothing(world: dict[str, Any], factory: Any) -> None:
    world["settings"] = replace(world["settings"], default_service_account=factory)
    channel = _channel(world, "A")

    with pytest.raises(ChannelActionRefused):
        await _act(world, "enable", channel, channel_type="channel")

    assert await world["store"].get_location(world["team"], channel) is None


def test_a_fixed_default_must_be_a_service_account_name(world: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="service account name"):
        replace(world["settings"], default_service_account="Not A Name")


async def test_simultaneous_enables_make_one_account_of_a_name(world: dict[str, Any]) -> None:
    channels = [_channel(world, label) for label in "ABCD"]
    await asyncio.gather(*(_enable_on(world, channel, "support") for channel in channels))

    accounts = await world["runtime"].service_accounts(world["tenant"])
    assert [account.name for account in accounts] == ["support"]


async def test_a_name_is_unique_only_within_its_tenant(world: dict[str, Any]) -> None:
    runtime = world["runtime"]
    subject = location_subject(world["team"], "COTHER")
    await _enable_on(world, _channel(world, "A"), "support")

    other = await runtime.provision_location(
        provider=LOCATION_PROVIDER, subject=subject, tenant_key="another", service_account="support", roles=[]
    )

    assert other.tenant_key == "another"
    assert [account.name for account in await runtime.service_accounts("another")] == ["support"]
    assert other.user_id not in {account.user_id for account in await runtime.service_accounts(world["tenant"])}


@pytest.mark.parametrize("name", ["Support", "", "-x", "a b", "x" * 65, 7])
async def test_a_malformed_account_name_is_refused(world: dict[str, Any], name: Any) -> None:
    channel = _channel(world, "A")
    await _enable_on(world, channel, "support")
    with pytest.raises(ChannelActionRefused):
        await _act(world, "assign", channel, service_account=name)


async def test_assign_needs_a_name_and_an_enabled_location(world: dict[str, Any]) -> None:
    channel = _channel(world, "A")
    with pytest.raises(ChannelActionRefused):
        await _act(world, "assign", channel, service_account="support")
    await _enable_on(world, channel, "support")
    with pytest.raises(ChannelActionRefused):
        await _act(world, "assign", channel)


async def test_a_name_identity_resolves_nobody_and_no_person_can_link_under_it(world: dict[str, Any]) -> None:
    await _enable_on(world, _channel(world, "A"), "support")
    subject = f"{len(world['tenant'])}:{world['tenant']}:support"

    answer = await world["directory"].principal_for(SERVICE_ACCOUNT_PROVIDER, subject)
    assert isinstance(answer, Absent | Rejected)
    with pytest.raises(LinkRefused):
        await world["directory"].link(
            user_id="anyone",
            tenant_key=world["tenant"],
            provider=SERVICE_ACCOUNT_PROVIDER,
            subject=subject,
            email=None,
            email_verified=False,
        )


@pytest.mark.parametrize(
    ("row", "kind"),
    [
        ({}, PERSON_KIND),
        ({"kind": "person"}, PERSON_KIND),
        ({"kind": "service_account"}, SERVICE_ACCOUNT_KIND),
        ({"kind": "something-older"}, SERVICE_ACCOUNT_KIND),
    ],
)
def test_only_a_row_that_says_person_or_nothing_is_a_person(row: dict[str, str], kind: str) -> None:
    assert account_kind(row) == kind
