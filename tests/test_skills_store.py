"""The store's revision discipline (decision 7): a save is atomic, a turn reads one revision.

Files first, row second, old files last — so a reader that opened the row before a save sees the
old revision's files whole, and one that opened it after sees the new revision's whole.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from rb2.core.files import DatabaseFileStorage, FileRef, LocalDirectoryFileStorage
from rb2.skills import SkillService, SkillStore, parse_bundle
from rb2.skills.bundle import SKILL_FILE
from rb2.skills.catalog import SkillCatalog
from rb2.skills.company import CompanySkills, MirroredSkill
from rb2.skills.loader import load_skills
from rb2.skills.service import MAX_PERSONAL_SKILLS, LimitReached
from rb2.skills.store import revision_prefix


def bundle(name: str, body: str, **files: bytes):
    return parse_bundle(name, {SKILL_FILE: f"---\ndescription: d\n---\n\n{body}\n".encode(), **files})


@pytest.fixture(params=["database", "directory"])
def files(request, db, tmp_path: Path):
    return DatabaseFileStorage(db) if request.param == "database" else LocalDirectoryFileStorage(tmp_path / "f")


async def test_a_save_writes_one_new_revision_and_sweeps_the_old_ones_files(db, files, tenant: str) -> None:
    store = SkillStore(db, files)
    first = await store.asave(tenant, "alice", bundle("s", "one", **{"references/a.md": b"A"}))
    second = await store.asave(tenant, "alice", bundle("s", "two", **{"references/b.md": b"B"}))

    assert first.revision != second.revision and second.revision_number == 2
    assert second.created_at == first.created_at and second.updated_at >= first.updated_at
    keys = sorted(ref.key for ref in await files.list(tenant, "alice"))
    assert keys == [revision_prefix("s", second.revision) + p for p in ("SKILL.md", "references/b.md")]
    assert (await store.aget(tenant, "alice", "s")).body == "two"


async def test_a_snapshot_taken_before_a_save_keeps_reading_its_own_revision(db, files, tenant: str) -> None:
    """The catalog a turn built is a snapshot: its record names a revision, and every read within
    the turn goes to that revision's files — the replacement lands for the *next* turn."""
    service = SkillService(db, files)
    await service.save_bundle(tenant, "alice", bundle("s", "one", **{"references/a.md": b"A"}))
    records = await service.list(tenant, "alice")
    catalog = SkillCatalog.build(load_skills(None), records, read_personal_file=service.read_file)
    old = catalog.resolve("s")

    # The old revision is swept once the row moves, so a snapshot's *file* reads answer None after
    # a replacement — but never the new revision's bytes under the old revision's listing.
    await service.save_bundle(tenant, "alice", bundle("s", "two", **{"references/a.md": b"A2"}))
    assert old.body == "one" and [f.path for f in old.files] == ["references/a.md"]
    assert await old.read_file("references/a.md") in (None, b"A")

    fresh = SkillCatalog.build(
        load_skills(None), await service.list(tenant, "alice"), read_personal_file=service.read_file
    ).resolve("s")
    assert fresh.body == "two" and await fresh.read_file("references/a.md") == b"A2"


async def test_a_failed_file_write_leaves_the_previous_revision_in_place(db, tmp_path: Path, tenant: str) -> None:
    class Flaky(LocalDirectoryFileStorage):
        fail = False

        async def put(self, tenant_id, owner_id, key, data, *, content_type):
            if self.fail and key.endswith("references/b.md"):
                raise OSError("disk full")
            return await super().put(tenant_id, owner_id, key, data, content_type=content_type)

    storage = Flaky(tmp_path / "f")
    store = SkillStore(db, storage)
    first = await store.asave(tenant, "alice", bundle("s", "one", **{"references/a.md": b"A"}))
    storage.fail = True
    with pytest.raises(OSError):
        await store.asave(tenant, "alice", bundle("s", "two", **{"references/b.md": b"B"}))

    current = await store.aget(tenant, "alice", "s")
    assert current.revision == first.revision and current.body == "one"
    assert sorted(ref.key for ref in await storage.list(tenant, "alice")) == [
        revision_prefix("s", first.revision) + "SKILL.md",
        revision_prefix("s", first.revision) + "references/a.md",
    ]  # the half-written new revision was swept


async def test_delete_removes_the_row_and_the_files_and_reports_absence(db, files, tenant: str) -> None:
    store = SkillStore(db, files)
    record = await store.asave(tenant, "alice", bundle("s", "one", **{"references/a.md": b"A"}))
    assert await store.adelete(tenant, "alice", "s") is True
    assert await store.aget(tenant, "alice", "s") is None
    assert await files.list(tenant, "alice", revision_prefix("s", record.revision)) == []
    assert await store.adelete(tenant, "alice", "s") is False


async def test_records_are_scoped_by_tenant_and_user(db, files, tenant: str, tenant2: str) -> None:
    store = SkillStore(db, files)
    await store.asave(tenant, "alice", bundle("s", "alice's"))
    await store.asave(tenant, "bob", bundle("s", "bob's"))
    await store.asave(tenant2, "alice", bundle("s", "other tenant"))
    assert (await store.aget(tenant, "alice", "s")).body == "alice's"
    assert (await store.aget(tenant, "bob", "s")).body == "bob's"
    assert [r.body for r in await store.alist(tenant2, "alice")] == ["other tenant"]
    assert await store.aget(tenant, "carol", "s") is None


async def test_export_reads_the_verbatim_bytes_and_says_so_when_storage_lost_them(db, files, tenant: str) -> None:
    store = SkillStore(db, files)
    raw = b"---\ndescription: d\n---\n\n\r\nbody with crlf\r\n"
    record = await store.asave(tenant, "alice", parse_bundle("s", {SKILL_FILE: raw, "t/x.bin": bytes(range(256))}))
    assert await store.aexport(record) == {SKILL_FILE: raw, "t/x.bin": bytes(range(256))}
    await files.delete(FileRef(tenant, "alice", revision_prefix("s", record.revision) + "t/x.bin", "x", 0))
    with pytest.raises(Exception, match="missing from file storage"):
        await store.aexport(record)


async def test_the_per_user_limit_counts_names_not_revisions(db, files, tenant: str, monkeypatch) -> None:
    monkeypatch.setattr("rb2.skills.service.MAX_PERSONAL_SKILLS", 2)
    service = SkillService(db, files)
    await service.save_bundle(tenant, "alice", bundle("a", "1"))
    await service.save_bundle(tenant, "alice", bundle("b", "1"))
    await service.save_bundle(tenant, "alice", bundle("a", "2"))  # a replacement is not a third skill
    with pytest.raises(LimitReached):
        await service.save_bundle(tenant, "alice", bundle("c", "1"))
    assert MAX_PERSONAL_SKILLS >= 2


async def test_pins_keep_old_files_until_release_and_reject_revoked_reads(db, files, tenant):
    from rb2.skills.bundle import SkillError

    store = SkillStore(db, files)
    await store.asave(tenant, "alice", bundle("s", "one", **{"ref.md": b"old"}))
    token, records, _ = await store.pin(tenant, "alice")
    assert await store.read_pinned(token, records[0], "ref.md") == b"old"  # the first read pins
    await store.asave(tenant, "alice", bundle("s", "two", **{"ref.md": b"new"}))
    assert await store.read_pinned(token, records[0], "ref.md") == b"old"
    await store.adelete(tenant, "alice", "s")
    assert await store.alist(tenant, "alice") == []
    assert await store.read_pinned(token, records[0], "ref.md") == b"old"
    store.release(token)
    with pytest.raises(SkillError):
        await store.read_pinned(token, records[0], "ref.md")
    await store.collect()
    assert await files.list(tenant, "alice") == []


async def test_recovery_terminates_pins_and_collects_retired_files(db, files, tenant):
    from rb2.skills.bundle import SkillError

    store = SkillStore(db, files)
    await store.asave(tenant, "alice", bundle("s", "one", **{"ref.md": b"old"}))
    token, records, _ = await store.pin(tenant, "alice")
    await store.adelete(tenant, "alice", "s")
    store.recover()
    await store.collect()
    with pytest.raises(SkillError):
        await store.read_pinned(token, records[0], "ref.md")
    assert await files.list(tenant, "alice") == []


async def test_cancelled_execution_releases_its_revision_pin(db, files, tenant, monkeypatch):
    import asyncio

    store = SkillStore(db, files)
    await store.asave(tenant, "alice", bundle("s", "one", **{"ref.md": b"old"}))
    pinned, released = asyncio.Event(), asyncio.Event()
    original = store.release

    def release(token):
        original(token)
        released.set()

    monkeypatch.setattr(store, "release", release)

    async def execution():
        token, records, _ = await store.pin(tenant, "alice")
        await store.read_pinned(token, records[0], "ref.md")
        pinned.set()
        await asyncio.Future()

    task = asyncio.create_task(execution())
    await pinned.wait()
    await store.adelete(tenant, "alice", "s")
    assert await files.list(tenant, "alice")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await released.wait()
    await store.collect()
    assert await files.list(tenant, "alice") == []


async def test_an_execution_that_reads_no_file_writes_nothing(db, files, tenant, monkeypatch):
    """Selecting the skills is a read; only a file read pins."""
    import asyncio

    from rb2.db import Database

    store = SkillStore(db, files)
    await store.asave(tenant, "alice", bundle("s", "one", **{"ref.md": b"old"}))
    opened: list[str | None] = []
    original_sync, original_async = Database.write_sync, Database.awrite
    monkeypatch.setattr(
        Database, "write_sync", lambda self, m=None, **kw: (opened.append(m), original_sync(self, m, **kw))[1]
    )

    async def awrite(self, fn, m=None, **kw):
        opened.append(m)
        return await original_async(self, fn, m, **kw)

    monkeypatch.setattr(Database, "awrite", awrite)

    async def execution():
        _, records, _ = await store.pin(tenant, "alice")
        assert [r.name for r in records] == ["s"]

    await asyncio.create_task(execution())
    assert opened == []


async def test_a_revision_collected_before_the_first_read_is_refused_not_served(db, files, tenant):
    from rb2.skills.bundle import SkillError

    store = SkillStore(db, files)
    await store.asave(tenant, "alice", bundle("s", "one", **{"ref.md": b"old"}))
    token, records, _ = await store.pin(tenant, "alice")
    await store.asave(tenant, "alice", bundle("s", "two", **{"ref.md": b"new"}))  # collects "one"
    with pytest.raises(SkillError):
        await store.read_pinned(token, records[0], "ref.md")


async def test_a_retired_revision_not_yet_collected_can_still_be_pinned(db, files, tenant, monkeypatch):
    store = SkillStore(db, files)
    await store.asave(tenant, "alice", bundle("s", "one", **{"ref.md": b"old"}))
    token, records, _ = await store.pin(tenant, "alice")

    async def no_collection():
        return None

    monkeypatch.setattr(store, "collect", no_collection)
    await store.asave(tenant, "alice", bundle("s", "two", **{"ref.md": b"new"}))
    assert await store.read_pinned(token, records[0], "ref.md") == b"old"
    monkeypatch.undo()
    await store.collect()  # held by the pin
    assert await store.read_pinned(token, records[0], "ref.md") == b"old"
    store.release(token)
    await store.collect()
    keys = [ref.key for ref in await files.list(tenant, "alice")]
    assert keys and not [key for key in keys if f"/{records[0].revision}/" in key]


async def test_pin_reads_personal_and_company_of_same_name(db, files, tenant):
    service = SkillService(db, files)
    company_md = b"---\ndescription: d\n---\n\ncompany\n"
    await CompanySkills(service).sync(
        tenant, "core", "c1", [MirroredSkill("s", {SKILL_FILE: company_md, "ref.md": b"company"}, "s")]
    )
    await service.save_bundle(tenant, "alice", bundle("s", "personal", **{"ref.md": b"personal"}))

    token, personal, added = await service.store.pin(tenant, "alice")

    assert [r.body for r in personal] == ["personal"] and [r.body for r in added] == ["company"]
    assert await service.store.read_pinned(token, personal[0], "ref.md") == b"personal"
    assert await service.store.read_pinned(token, added[0], "ref.md") == b"company"
    await service.save_bundle(tenant, "alice", bundle("s", "personal two", **{"ref.md": b"personal two"}))
    assert await service.store.read_pinned(token, added[0], "ref.md") == b"company"
    assert await service.store.read_pinned(token, personal[0], "ref.md") == b"personal"


async def test_a_source_with_its_own_company_version_replaces_the_whole_old_link(db, files, tenant: str) -> None:
    store = SkillStore(db, files)
    fork = {"kind": "fork", "from": "x", "from_namespace": "company", "company_version": 1}
    await store.asave(tenant, "alice", bundle("y", "one"), source=fork)

    pulled = await store.asave(tenant, "alice", bundle("y", "two"), source={"kind": "edit", "company_version": 4})

    assert pulled.source == {"kind": "edit", "company_version": 4}


async def test_a_source_with_no_link_keeps_the_whole_old_link(db, files, tenant: str) -> None:
    store = SkillStore(db, files)
    fork = {"kind": "fork", "from": "x", "from_namespace": "company", "company_version": 1}
    await store.asave(tenant, "alice", bundle("y", "one"), source=fork)

    saved = await store.asave(tenant, "alice", bundle("y", "two"), source={"kind": "editor"})

    assert saved.source == {**fork, "kind": "editor"}


async def test_a_rename_moves_the_files_and_a_pinned_turn_keeps_reading_the_old_ones(db, files, tenant):
    service = SkillService(db, files)
    await service.save_bundle(tenant, "alice", bundle("s", "one", **{"ref.md": b"old", "logo.png": b"\x89PNG"}))
    token, records, _ = await service.store.pin(tenant, "alice")
    assert await service.store.read_pinned(token, records[0], "ref.md") == b"old"

    renamed = await service.rename(tenant, "alice", "s", "t")

    assert (renamed.name, renamed.revision_number, renamed.created_at) == ("t", 2, records[0].created_at)
    assert await service.get(tenant, "alice", "s") is None
    assert await service.export_files(tenant, "alice", "t") == {
        SKILL_FILE: b"---\ndescription: d\n---\n\none\n",
        "logo.png": b"\x89PNG",
        "ref.md": b"old",
    }
    assert await service.store.read_pinned(token, records[0], "ref.md") == b"old"
    service.store.release(token)
    await service.store.collect()
    keys = sorted(ref.key for ref in await files.list(tenant, "alice"))
    assert keys == [revision_prefix("t", renamed.revision) + p for p in (SKILL_FILE, "logo.png", "ref.md")]


async def test_a_rename_at_the_per_user_limit_is_not_a_new_skill(db, files, tenant, monkeypatch) -> None:
    monkeypatch.setattr("rb2.skills.service.MAX_PERSONAL_SKILLS", 1)
    service = SkillService(db, files)
    await service.save_bundle(tenant, "alice", bundle("a", "1"))
    assert (await service.rename(tenant, "alice", "a", "b")).name == "b"
    assert [record.name for record in await service.list(tenant, "alice")] == ["b"]


async def test_a_rename_that_fails_in_its_transaction_leaves_the_skill_and_no_new_files(db, files, tenant) -> None:
    from rb2.skills.store import SkillAlreadyExists

    service = SkillService(db, files)
    first = await service.save_bundle(tenant, "alice", bundle("a", "1", **{"ref.md": b"A"}))
    await service.save_bundle(tenant, "alice", bundle("b", "1"))
    with pytest.raises(SkillAlreadyExists):
        await service.rename(tenant, "alice", "a", "b")
    assert (await service.get(tenant, "alice", "a")).revision == first.revision
    assert not [
        ref for ref in await files.list(tenant, "alice") if ref.key.startswith("skills/b/") and "ref.md" in ref.key
    ]


async def test_a_new_name_may_not_be_a_built_in_command(db, files, tenant) -> None:
    from rb2.skills.bundle import SkillError

    service = SkillService(db, files, commands=frozenset({"compact"}))
    await service.save_bundle(tenant, "alice", bundle("a", "1"))
    with pytest.raises(SkillError, match="built-in command"):
        await service.rename(tenant, "alice", "a", "compact")
    assert [record.name for record in await service.list(tenant, "alice")] == ["a"]


async def test_a_rename_is_refused_for_its_name_before_the_listing_fields_are_checked(db, files, tenant) -> None:
    from rb2.skills.bundle import SkillError
    from rb2.skills.store import RenameRefused

    service = SkillService(db, files, commands=frozenset({"compact"}), tags=("Dev",))
    await service.save_bundle(tenant, "alice", bundle("a", "1"))
    bad_tag = b"---\ndescription: d\nmetadata:\n  tags: Nope\n---\n\n1\n"
    with pytest.raises(SkillError, match="built-in command"):
        await service.write_skill_md(tenant, "alice", "a", bad_tag, new_name="compact")
    with pytest.raises(RenameRefused, match="no skill called"):
        await service.write_skill_md(tenant, "alice", "missing", bad_tag, new_name="other")
    with pytest.raises(SkillError, match="is not one of the tags"):
        await service.write_skill_md(tenant, "alice", "a", bad_tag)


@pytest.mark.parametrize("path", ["skill.md", "Skill.MD"])
async def test_skill_md_in_any_case_is_not_an_extra_file(db, files, tenant, path: str) -> None:
    from rb2.skills.bundle import SkillError

    service = SkillService(db, files)
    await service.save_bundle(tenant, "alice", bundle("a", "1"))
    with pytest.raises(SkillError, match="is saved as `skill_md`"):
        await service.write_skill_md(tenant, "alice", "a", b"---\ndescription: d\n---\n\n1\n", files={path: "x"})


class _Racing(LocalDirectoryFileStorage):
    """Runs ``meanwhile`` once, when the first file of a new revision under ``prefix`` is written."""

    prefix = ""
    meanwhile = None

    async def put(self, tenant_id, owner_id, key, data, *, content_type):
        if self.meanwhile is not None and key.startswith(self.prefix):
            meanwhile, self.meanwhile = self.meanwhile, None
            await meanwhile()
        return await super().put(tenant_id, owner_id, key, data, content_type=content_type)


@pytest.mark.parametrize("change", ["save", "delete"])
async def test_a_rename_overtaken_by_a_save_or_a_delete_is_refused_and_sweeps_its_files(
    db, tmp_path: Path, tenant: str, change: str
) -> None:
    from rb2.skills.store import RenameRefused

    storage = _Racing(tmp_path / "f")
    service = SkillService(db, storage)
    await service.save_bundle(tenant, "alice", bundle("a", "1", **{"ref.md": b"A"}))

    async def meanwhile() -> None:
        if change == "save":
            await service.save_bundle(tenant, "alice", bundle("a", "2", **{"ref.md": b"A2"}))
        else:
            await service.delete(tenant, "alice", "a")

    storage.prefix, storage.meanwhile = "skills/b/", meanwhile
    with pytest.raises(RenameRefused, match="changed while it was being renamed"):
        await service.rename(tenant, "alice", "a", "b")
    assert await service.get(tenant, "alice", "b") is None
    assert not [ref for ref in await storage.list(tenant, "alice") if ref.key.startswith("skills/b/")]
    current = await service.get(tenant, "alice", "a")
    assert (current.body if current else None) == ("2" if change == "save" else None)


async def test_a_save_overtaken_by_another_save_keeps_the_other_and_sweeps_its_files(
    db, tmp_path: Path, tenant: str
) -> None:
    from rb2.skills.store import SkillChanged

    storage = _Racing(tmp_path / "f")
    service = SkillService(db, storage)
    loaded = await service.save_bundle(tenant, "alice", bundle("a", "1"))
    other = None

    async def meanwhile() -> None:
        nonlocal other
        other = await service.write_skill_md(tenant, "alice", "a", b"---\ndescription: d\n---\n\nother\n")

    storage.prefix, storage.meanwhile = "skills/a/", meanwhile
    with pytest.raises(SkillChanged):
        await service.write_skill_md(
            tenant, "alice", "a", b"---\ndescription: d\n---\n\nmine\n", base_revision=loaded.revision
        )
    current = await service.get(tenant, "alice", "a")
    assert (current.revision, current.body) == (other.revision, "other")
    keys = {ref.key.split("/")[2] for ref in await storage.list(tenant, "alice")}
    assert keys == {other.revision}
