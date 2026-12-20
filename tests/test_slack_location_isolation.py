"""What a location and a person each keep is theirs alone, end to end with real rb2-memory,
rb2-auth, rb2-permissions and the runtime's blob store.

Pinned: a person's memory never reaches a location's turn, and what a location remembers is the location's —
not the speaker's, not another location's — and is accepted only by the person it was offered to; a file
attached in a location is the location's conversation's, which no participant reads on the web, and a file a
person sent in their DM is not the location's; a button from one place, or one person, resumes nothing
elsewhere.
"""

# ruff: noqa: F811 — `world` is imported as the fixture these tests build on

from __future__ import annotations

from dataclasses import replace

import pytest
from cryptography.fernet import Fernet
from rb2.auth.identity import LinkedIdentityDirectory
from rb2.core.runtime import AgentRuntime
from rb2.memory import FernetMemoryCipher, MemoryPolicy, explicit_request_extractor, memory
from rb2.slack.client import Download
from rb2.slack.events import SlackFile
from rb2.slack.interactions import MEMORY_SAVED, REMEMBER

from tests.test_slack_locations import (  # noqa: F401 — `world` is the fixture these tests build on
    _channel,
    _enable,
    _handle,
    _linked_person,
    _msg,
    world,
)

DM_FACT = "remember that I work from Kraków on Fridays"
LOCATION_FACT = "remember that the team standup is at nine"


@pytest.fixture
def remembering(world, db_conn):
    """The locations world with rb2-memory installed — Slack proposes, the asker accepts."""
    extension = memory(
        cipher=FernetMemoryCipher(Fernet.generate_key().decode()),
        policy=MemoryPolicy(extractor=explicit_request_extractor),
    )
    extensions = {**world["runtime"].extensions, "memory": extension}
    world["runtime"] = AgentRuntime(
        db=db_conn,
        adapters={"stub": world["agent"]},
        extensions=extensions,
        linked_identities=[LinkedIdentityDirectory(db_conn)],
    )
    world["memory"] = extension
    return world


def _context_of(turn) -> str:
    return "\n".join(block.text() for block in turn["ctx"].capabilities.context)


@pytest.fixture(autouse=True)
def _keep_context(world):
    """Keep each turn's context so a test can read what memory rendered into it."""
    agent = world["agent"]
    original = agent._gen

    async def gen(ctx):
        async for event in original(ctx):
            yield event
        agent.turns[-1]["ctx"] = ctx

    agent._gen = gen


async def _remember(world, user: str, token: str) -> None:
    payload = {"user": {"id": user}, "response_url": "https://hooks.slack.com/actions/x"}
    await world["handler"].remember(
        world["runtime"], world["store"], world["slack"], world["settings"], payload, {"value": token}, accepted=True
    )


def _memory_button(world) -> tuple[str, str]:
    """``(offered to, token)`` of the last memory proposal posted."""
    control = next(e for e in reversed(world["slack"].ephemerals) if REMEMBER in str(e["blocks"]))
    actions = [b for b in control["blocks"] if b["type"] == "actions"]
    return control["user"], next(el["value"] for b in actions for el in b["elements"] if el["action_id"] == REMEMBER)


async def _stored(world, principal) -> list[str]:
    entries = (
        await world["memory"].service_for(world["runtime"].db).store.alist(principal.tenant_key, principal.user_id)
    )
    return [entry.content for entry in entries]


async def test_a_persons_memory_never_reaches_a_location_and_a_locations_memory_is_the_locations(remembering):
    world = remembering
    alice, alice_p = await _linked_person(world, "alice")
    dm = f"D{world['tag']}"
    one, two = _channel(world, "A"), _channel(world, "B")
    location_one, location_two = await _enable(world, one), await _enable(world, two)
    bob, carol = f"UBOB{world['tag']}", f"UCAROL{world['tag']}"

    # Alice keeps something in her own DM.
    await _handle(world, _msg(world, alice, DM_FACT, channel=dm, ts="1.0", kind="im"))
    offered_to, token = _memory_button(world)
    assert offered_to == alice
    await _remember(world, alice, token)
    assert any("Kraków" in content for content in await _stored(world, alice_p))

    # In a location, her memory is nowhere — even on her own message there.
    await _handle(world, _msg(world, alice, "where do I work on Fridays?", channel=one, ts="2.0"))
    assert "Kraków" not in _context_of(world["agent"].turns[-1])

    # Bob, unlinked, asks the location to remember; the proposal is his to accept, and it is the location's.
    await _handle(world, _msg(world, bob, LOCATION_FACT, channel=one, ts="3.0"))
    offered_to, token = _memory_button(world)
    assert offered_to == bob
    await _remember(world, carol, token)  # someone else in the location: not theirs
    assert world["slack"].responses[-1]["text"].startswith("Only <@") and await _stored(world, location_one) == []
    await _remember(world, bob, token)
    assert world["slack"].responses[-1]["text"].startswith(MEMORY_SAVED)
    assert any("standup" in content for content in await _stored(world, location_one))
    assert not any("standup" in content for content in await _stored(world, alice_p))
    assert await _stored(world, location_two) == []

    # The location's next turn renders the location's memory; location two's and alice's DM render none of it.
    await _handle(world, _msg(world, carol, "when is standup?", channel=one, ts="4.0"))
    assert "standup" in _context_of(world["agent"].turns[-1])
    await _handle(world, _msg(world, carol, "when is standup?", channel=two, ts="5.0"))
    assert "standup" not in _context_of(world["agent"].turns[-1])
    await _handle(world, _msg(world, alice, "anything about standups?", channel=dm, ts="6.0", kind="im"))
    context = _context_of(world["agent"].turns[-1])
    assert "standup" not in context and "Kraków" in context


async def test_a_memory_proposal_from_a_location_is_not_accepted_once_the_location_is_disabled(remembering):
    from tests.test_slack_locations import _act

    world = remembering
    one = _channel(world, "A")
    location = await _enable(world, one)
    bob = f"UBOB{world['tag']}"
    await _handle(world, _msg(world, bob, LOCATION_FACT, channel=one, ts="1.0"))
    _offered, token = _memory_button(world)
    await _act(world, "disable", one)
    await _remember(world, bob, token)
    assert await _stored(world, location) == []


# --- attachments --------------------------------------------------------------------------------------


def _file(name: str) -> SlackFile:
    return SlackFile(
        id=f"F-{name}",
        name=name,
        mimetype="text/plain",
        size=5,
        mode="hosted",
        url_private_download=f"https://files.slack.com/{name}",
    )


def _blob_ids(replay: dict) -> list[str]:
    return [
        attachment["url"].rstrip("/").rsplit("/", 1)[-1]
        for turn in replay["turns"]
        for attachment in turn["user"].get("attachments") or []
    ]


async def test_a_file_attached_in_a_location_is_the_locations_and_a_dm_file_is_the_persons(world):
    world["runtime"].uploads_enabled = True
    world["settings"] = replace(world["settings"], uploads=True)
    alice, alice_p = await _linked_person(world, "alice")
    world["slack"].files = {
        "https://files.slack.com/plan.txt": Download(200, "text/plain", b"location"),
        "https://files.slack.com/mine.txt": Download(200, "text/plain", b"mine!"),
    }
    one = _channel(world, "A")
    location = await _enable(world, one)
    dm = f"D{world['tag']}"

    in_location = _msg(world, alice, "summarise", channel=one, ts="1.0")
    await _handle(world, replace(in_location, has_files=True, files=(_file("plan.txt"),)))
    in_dm = _msg(world, alice, "summarise", channel=dm, ts="2.0", kind="im")
    await _handle(world, replace(in_dm, has_files=True, files=(_file("mine.txt"),)))

    location_thread = await world["store"].get_thread(world["team"], one, "1.0")
    dm_thread = await world["store"].get_thread(world["team"], dm, "2.0")
    runtime = world["runtime"]
    (location_blob,) = _blob_ids(await runtime.read_conversation(location, location_thread.conversation_id))
    (dm_blob,) = _blob_ids(await runtime.read_conversation(alice_p, dm_thread.conversation_id))

    assert (await runtime.read_blob(location, location_blob))[0] == b"location"
    assert (await runtime.read_blob(alice_p, dm_blob))[0] == b"mine!"
    # The person who attached it in the location cannot read it on the web, and the location cannot read hers.
    assert await runtime.read_blob(alice_p, location_blob) is None
    assert await runtime.read_blob(location, dm_blob) is None
