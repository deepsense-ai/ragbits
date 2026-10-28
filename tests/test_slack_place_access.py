"""A shared place's access, as the console edits it (ADR 0198): roles, the scopes granted to it
directly and the scopes denied to it directly are three stored things, listed apart from what they
come to in effect, and an edit changes only what it names.

What is pinned: the editor reads each part as stored and a save of what it read changes nothing; an
edit to one part keeps the others — a roles-only save keeps the direct grants and denies, a
scopes-only save keeps the roles; an empty list clears on purpose; a scope a role conferred goes
with the role; a deny still wins; a role or scope the project does not know is refused before
anything is written; and a server that cannot record direct scopes or list its roles says so rather
than storing half an edit.
"""

from __future__ import annotations

import pytest
from rb2.core.channel import ChannelActionRefused, ChannelPlace
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime
from rb2.permissions.store import PermissionStore
from rb2.slack.places import PLACE_PROVIDER, place_subject

from tests import test_slack_places
from tests.test_slack_places import ROOM_ROLE, _act, _admin, _channel, _enable

#: The places suite's world — its runtime, permissions catalog, connections and Slack fake.
world = test_slack_places.world

GMAIL_SCOPE = "connections:gmail"
REPORTS = "reports:read"  # what the default place role confers


async def _listed(world, channel: str) -> ChannelPlace:
    (place,) = [p for p in await _admin(world).places() if p.id == channel]
    return place


async def _held(world, channel: str) -> frozenset[str]:
    account = await world["runtime"].place_account(PLACE_PROVIDER, place_subject(world["team"], channel))
    principal = Principal(
        user_id=account.user_id, tenant_key=account.tenant_key, roles=list(account.roles), kind="place"
    )
    return await world["runtime"].held_scopes(principal) or frozenset()


async def _saved_as_read(world, channel: str) -> dict:
    """What the console's editor sends when the operator saves without changing anything."""
    place = await _listed(world, channel)
    return {
        "roles": list(place.roles),
        "direct_scopes": list(place.direct_scopes),
        "denied_scopes": list(place.denied_scopes),
    }


def _state(place: ChannelPlace) -> tuple:
    return (tuple(place.roles), tuple(place.direct_scopes), tuple(place.denied_scopes), tuple(place.scopes))


async def test_the_editor_reads_each_part_as_stored_apart_from_the_effective_scopes(world):
    channel = _channel(world, "R")
    await _enable(world, channel)
    await _act(world, "set_access", channel, direct_scopes=[GMAIL_SCOPE], denied_scopes=[REPORTS])
    place = await _listed(world, channel)
    assert tuple(place.roles) == (ROOM_ROLE,)
    assert tuple(place.direct_scopes) == (GMAIL_SCOPE,)
    assert tuple(place.denied_scopes) == (REPORTS,)
    # The role confers reports:read, the deny takes it away: in effect only the direct grant.
    assert tuple(place.scopes) == (GMAIL_SCOPE,)
    assert ROOM_ROLE in place.assignable_roles and "mailer" in place.assignable_roles


async def test_saving_what_was_read_changes_nothing(world):
    channel = _channel(world, "N")
    await _enable(world, channel)
    await _act(
        world,
        "set_access",
        channel,
        roles=[ROOM_ROLE, "mailer"],
        direct_scopes=["connections:slack"],
        denied_scopes=[REPORTS],
    )
    before = _state(await _listed(world, channel))
    await _act(world, "set_access", channel, **await _saved_as_read(world, channel))
    assert _state(await _listed(world, channel)) == before
    assert REPORTS not in await _held(world, channel)  # the deny survived the save


async def test_a_roles_only_edit_keeps_the_direct_grants_and_denies(world):
    channel = _channel(world, "O")
    await _enable(world, channel)
    await _act(world, "set_access", channel, direct_scopes=["connections:slack"], denied_scopes=[GMAIL_SCOPE])
    await _act(world, "set_access", channel, roles=[ROOM_ROLE, "mailer"])
    place = await _listed(world, channel)
    assert tuple(place.roles) == ("mailer", ROOM_ROLE)
    assert (tuple(place.direct_scopes), tuple(place.denied_scopes)) == (("connections:slack",), (GMAIL_SCOPE,))
    # "mailer" confers Gmail, and the deny recorded before still takes it away.
    assert GMAIL_SCOPE not in await _held(world, channel)


async def test_a_scopes_only_edit_keeps_the_roles_and_the_other_half(world):
    channel = _channel(world, "S")
    await _enable(world, channel)
    await _act(world, "set_access", channel, roles=[ROOM_ROLE, "mailer"], denied_scopes=["connections:slack"])
    await _act(world, "set_access", channel, direct_scopes=[REPORTS])
    place = await _listed(world, channel)
    assert tuple(place.roles) == ("mailer", ROOM_ROLE)
    assert (tuple(place.direct_scopes), tuple(place.denied_scopes)) == ((REPORTS,), ("connections:slack",))
    await _act(world, "set_access", channel, denied_scopes=[GMAIL_SCOPE])
    place = await _listed(world, channel)
    assert (tuple(place.direct_scopes), tuple(place.denied_scopes)) == ((REPORTS,), (GMAIL_SCOPE,))


async def test_an_empty_list_clears_on_purpose(world):
    channel = _channel(world, "C")
    await _enable(world, channel)
    await _act(
        world, "set_access", channel, roles=["mailer"], direct_scopes=[REPORTS], denied_scopes=["connections:slack"]
    )
    await _act(world, "set_access", channel, direct_scopes=[])
    place = await _listed(world, channel)
    assert (tuple(place.direct_scopes), tuple(place.denied_scopes)) == ((), ("connections:slack",))
    await _act(world, "set_access", channel, denied_scopes=[])
    await _act(world, "set_access", channel, roles=[])
    place = await _listed(world, channel)
    assert _state(place) == ((), (), (), ())
    assert await _held(world, channel) == frozenset()


async def test_a_scope_a_role_conferred_goes_with_the_role_and_a_direct_grant_stays(world):
    channel = _channel(world, "D")
    await _enable(world, channel)
    await _act(world, "set_access", channel, roles=[ROOM_ROLE, "mailer"], direct_scopes=["connections:slack"])
    assert {GMAIL_SCOPE, REPORTS, "connections:slack"} <= await _held(world, channel)
    await _act(world, "set_access", channel, roles=[ROOM_ROLE])
    held = await _held(world, channel)
    assert GMAIL_SCOPE not in held and {REPORTS, "connections:slack"} <= held


async def test_a_deny_wins_over_a_role_and_cannot_sit_beside_a_grant(world):
    channel = _channel(world, "W")
    await _enable(world, channel)
    await _act(world, "set_access", channel, roles=["mailer"], denied_scopes=[GMAIL_SCOPE])
    assert GMAIL_SCOPE not in await _held(world, channel)
    with pytest.raises(ChannelActionRefused, match="both granted and denied"):
        await _act(world, "set_access", channel, direct_scopes=[GMAIL_SCOPE])
    assert tuple((await _listed(world, channel)).direct_scopes) == ()


async def test_an_unknown_role_or_scope_is_refused_with_nothing_written(world):
    channel = _channel(world, "U")
    await _enable(world, channel)
    await _act(
        world,
        "set_access",
        channel,
        roles=[ROOM_ROLE],
        direct_scopes=["connections:slack"],
        denied_scopes=[GMAIL_SCOPE],
    )
    before = _state(await _listed(world, channel))
    refusals = [
        ({"roles": ["mailer", "no-such-role"], "direct_scopes": [REPORTS]}, "no-such-role"),
        ({"roles": ["mailer"], "direct_scopes": ["no:such-scope"]}, "unknown scope"),
        ({"roles": ["mailer"], "denied_scopes": ["no:such-scope"]}, "unknown scope"),
        ({"roles": ["mailer"], "direct_scopes": [REPORTS], "denied_scopes": [REPORTS]}, "both granted and denied"),
        ({"roles": ["mailer"], "scopes": [REPORTS]}, "not scopes"),  # the retired whole-replace field
        ({"roles": None}, "list of names"),
        ({}, "Say what to change"),
    ]
    for arguments, why in refusals:
        with pytest.raises(ChannelActionRefused, match=why):
            await _act(world, "set_access", channel, **arguments)
        assert _state(await _listed(world, channel)) == before, arguments


async def test_a_role_the_place_already_holds_is_kept_though_the_catalog_dropped_it(world):
    channel = _channel(world, "L")
    await _enable(world, channel)
    subject = place_subject(world["team"], channel)
    await world["runtime"].update_place(provider=PLACE_PROVIDER, subject=subject, roles=[ROOM_ROLE, "retired-role"])
    await _act(world, "set_access", channel, roles=["retired-role", "mailer"])
    assert tuple((await _listed(world, channel)).roles) == ("mailer", "retired-role")
    await _act(world, "set_access", channel, roles=["mailer"])
    with pytest.raises(ChannelActionRefused, match="retired-role"):
        await _act(world, "set_access", channel, roles=["retired-role"])  # dropped once, not offered again


async def test_the_default_place_role_is_assignable_though_the_catalog_does_not_map_it(world):
    from dataclasses import replace

    world["settings"] = replace(world["settings"], place_role="room-default")
    channel = _channel(world, "F")
    await _enable(world, channel)
    await _act(world, "set_access", channel, roles=[])
    place = await _listed(world, channel)
    assert "room-default" in place.assignable_roles
    await _act(world, "set_access", channel, roles=["room-default"])
    assert tuple((await _listed(world, channel)).roles) == ("room-default",)


async def test_a_server_that_records_no_direct_scopes_says_so(world):
    channel = _channel(world, "X")
    await _enable(world, channel)
    runtime = world["runtime"]
    bare = AgentRuntime(
        db=runtime.db,
        adapters=runtime.adapters,
        extensions={"connections": runtime.extensions["connections"]},
        linked_identities=list(runtime.linked_identities),
    )
    world["runtime"] = bare
    place = await _listed(world, channel)
    assert place.direct_scopes is None and place.denied_scopes is None and tuple(place.assignable_roles) == ()
    with pytest.raises(ChannelActionRefused, match="records direct scopes"):
        await _act(world, "set_access", channel, direct_scopes=[REPORTS])
    with pytest.raises(ChannelActionRefused, match="cannot list its roles"):
        await _act(world, "set_access", channel, roles=["mailer"])
    world["runtime"] = runtime
    assert tuple((await _listed(world, channel)).roles) == (ROOM_ROLE,)


async def test_the_store_replaces_one_half_and_keeps_the_other_in_one_transaction(world):
    declared = world["runtime"].extensions["permissions"].hooks.declared
    store = PermissionStore(world["runtime"].db, declared)
    tenant, user = world["tenant"], "acct-store-probe"
    await store.aset_user_scopes(tenant, user, [GMAIL_SCOPE], [REPORTS])
    assert await store.aupdate_user_scopes(tenant, user, grants=["connections:slack"]) == (
        ["connections:slack"],
        [REPORTS],
    )
    assert await store.aupdate_user_scopes(tenant, user, denies=[]) == (["connections:slack"], [])
    with pytest.raises(ValueError):
        await store.aupdate_user_scopes(tenant, user, grants=["no:such-scope"], denies=[REPORTS])
    assert await store.auser_scopes(tenant, user) == (frozenset({"connections:slack"}), frozenset())
