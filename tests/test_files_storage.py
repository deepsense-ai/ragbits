"""The file-storage contract (ADR 0117), run against both backends.

Every test is written once against :class:`FileStorage` and parametrized over the database-backed
and the directory-backed implementation — the point of a protocol is that a feature cannot tell
which one it got, so the suite must not be able to either. The backend-specific cases at the end
cover the one thing each backend does that the other cannot: the directory layout is readable by
an operator, and the database row lives in the core namespace.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from rb2.core.files import (
    MAX_FILE_BYTES,
    DatabaseFileStorage,
    FileRef,
    FileStorage,
    FileStorageError,
    LocalDirectoryFileStorage,
    decode_scope_dir,
    validate_key,
)
from rb2.history.tables import FILES


@pytest.fixture(params=["database", "directory"])
def storage(request, db, tmp_path: Path) -> FileStorage:
    if request.param == "database":
        return DatabaseFileStorage(db)
    return LocalDirectoryFileStorage(tmp_path / "files")


async def test_put_then_get_round_trips_bytes_and_describes_the_file(storage: FileStorage, tenant: str) -> None:
    ref = await storage.put(
        tenant, "alice", "skills/refund/SKILL.md", b"---\ndescription: x\n---\nbody", content_type="text/markdown"
    )

    assert ref == FileRef(tenant, "alice", "skills/refund/SKILL.md", "text/markdown", 27)
    assert await storage.get(ref) == b"---\ndescription: x\n---\nbody"


async def test_a_key_is_replaced_wholesale_by_the_next_put(storage: FileStorage, tenant: str) -> None:
    """A file is *named*, not content-addressed: the same key is one file, whatever it held before."""
    first = await storage.put(tenant, "alice", "notes.txt", b"one", content_type="text/plain")
    second = await storage.put(tenant, "alice", "notes.txt", b"two, longer", content_type="text/plain; charset=utf-8")

    assert await storage.get(first) == b"two, longer"
    assert [ref.size for ref in await storage.list(tenant, "alice")] == [len(b"two, longer")]
    assert (await storage.list(tenant, "alice"))[0].content_type == second.content_type


async def test_get_and_delete_of_a_missing_file_are_quiet(storage: FileStorage, tenant: str) -> None:
    ghost = FileRef(tenant, "alice", "never/stored.bin", "application/octet-stream", 0)

    assert await storage.get(ghost) is None
    await storage.delete(ghost)  # no error: deleting what is gone is idempotent
    assert await storage.list(tenant, "alice") == []


async def test_delete_removes_exactly_the_named_file(storage: FileStorage, tenant: str) -> None:
    keep = await storage.put(tenant, "alice", "a/keep.txt", b"k", content_type="text/plain")
    gone = await storage.put(tenant, "alice", "a/gone.txt", b"g", content_type="text/plain")

    await storage.delete(gone)

    assert await storage.get(gone) is None
    assert await storage.get(keep) == b"k"
    assert [ref.key for ref in await storage.list(tenant, "alice")] == ["a/keep.txt"]


async def test_list_is_scoped_to_one_owner_of_one_tenant_and_filtered_by_prefix(
    storage: FileStorage, tenant: str, tenant2: str
) -> None:
    await storage.put(tenant, "alice", "skills/a/SKILL.md", b"1", content_type="text/markdown")
    await storage.put(tenant, "alice", "skills/b/SKILL.md", b"2", content_type="text/markdown")
    await storage.put(tenant, "alice", "reports/q1.csv", b"3", content_type="text/csv")
    await storage.put(tenant, "bob", "skills/a/SKILL.md", b"4", content_type="text/markdown")
    await storage.put(tenant2, "alice", "skills/a/SKILL.md", b"5", content_type="text/markdown")

    assert [ref.key for ref in await storage.list(tenant, "alice")] == [
        "reports/q1.csv",
        "skills/a/SKILL.md",
        "skills/b/SKILL.md",
    ]
    assert [ref.key for ref in await storage.list(tenant, "alice", prefix="skills/")] == [
        "skills/a/SKILL.md",
        "skills/b/SKILL.md",
    ]
    assert [ref.owner_id for ref in await storage.list(tenant, "bob")] == ["bob"]
    assert [ref.tenant_id for ref in await storage.list(tenant2, "alice")] == [tenant2]


async def test_another_tenant_or_owner_cannot_read_through_a_forged_ref(
    storage: FileStorage, tenant: str, tenant2: str
) -> None:
    """A ref is an address, not a capability — but the address includes the scope, so a ref rewritten
    for another scope reads that scope, which holds nothing."""
    ref = await storage.put(tenant, "alice", "private.txt", b"secret", content_type="text/plain")

    assert await storage.get(FileRef(tenant2, "alice", ref.key, ref.content_type, ref.size)) is None
    assert await storage.get(FileRef(tenant, "mallory", ref.key, ref.content_type, ref.size)) is None


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/leading",
        "trailing/",
        "a//b",
        "../escape",
        "a/../b",
        ".",
        "a/./b",
        "bad\x00",
        "sp ace",
        "x" * 600,
        "f.ragbits-meta.json",
    ],
)
async def test_a_malformed_key_is_refused_before_anything_is_stored(
    storage: FileStorage, tenant: str, key: str
) -> None:
    with pytest.raises(FileStorageError):
        await storage.put(tenant, "alice", key, b"x", content_type="text/plain")
    assert await storage.list(tenant, "alice") == []


async def test_an_oversized_file_and_an_empty_media_type_are_refused(storage: FileStorage, tenant: str) -> None:
    with pytest.raises(FileStorageError, match="at most"):
        await storage.put(
            tenant, "alice", "big.bin", b"x" * (MAX_FILE_BYTES + 1), content_type="application/octet-stream"
        )
    with pytest.raises(FileStorageError, match="content_type"):
        await storage.put(tenant, "alice", "typed.bin", b"x", content_type="  ")


async def test_an_empty_scope_is_refused(storage: FileStorage) -> None:
    with pytest.raises(FileStorageError):
        await storage.put("", "alice", "k", b"x", content_type="text/plain")
    with pytest.raises(FileStorageError):
        await storage.put("t", "", "k", b"x", content_type="text/plain")


async def test_binary_content_survives_untouched(storage: FileStorage, tenant: str) -> None:
    payload = bytes(range(256)) * 64
    ref = await storage.put(tenant, "alice", "blob.bin", payload, content_type="application/octet-stream")
    assert await storage.get(ref) == payload


def test_validate_key_accepts_the_shapes_bundles_use() -> None:
    for key in ("SKILL.md", "references/api.md", "scripts/run.sh", "_hidden/x.y-z", "a/b/c/d/e"):
        assert validate_key(key) == key


# --- backend-specific ------------------------------------------------------------------------


async def test_the_directory_backend_lays_files_out_where_an_operator_can_find_them(tmp_path: Path) -> None:
    """The reason the backend exists: ``ls`` shows the tree, tenant and owner encoded so an id with
    a slash cannot leave its scope."""
    storage = LocalDirectoryFileStorage(tmp_path)
    await storage.put("acme/eu", "alice@example.com", "skills/refund/SKILL.md", b"body", content_type="text/markdown")

    stored = tmp_path / "acme%2Feu" / "alice%40example.com" / "skills" / "refund" / "SKILL.md"
    assert stored.read_bytes() == b"body"
    assert decode_scope_dir("acme%2Feu") == "acme/eu"
    assert (stored.parent / "SKILL.md.ragbits-meta.json").is_file()
    assert not any(tmp_path.rglob(".tmp-*"))  # the temp-and-rename leaves nothing behind


async def test_the_directory_backend_sweeps_empty_directories_on_delete(tmp_path: Path) -> None:
    storage = LocalDirectoryFileStorage(tmp_path)
    ref = await storage.put("t", "alice", "skills/refund/references/api.md", b"x", content_type="text/markdown")
    other = await storage.put("t", "alice", "skills/other/SKILL.md", b"y", content_type="text/markdown")

    await storage.delete(ref)

    assert not (tmp_path / "t" / "alice" / "skills" / "refund").exists()
    assert (tmp_path / "t" / "alice" / "skills" / "other" / "SKILL.md").is_file()
    assert await storage.get(other) == b"y"


async def test_the_directory_backend_ignores_a_file_without_its_sidecar(tmp_path: Path) -> None:
    """A stray file an operator dropped in is not a stored file: it has no media type."""
    storage = LocalDirectoryFileStorage(tmp_path)
    (tmp_path / "t" / "alice").mkdir(parents=True)
    (tmp_path / "t" / "alice" / "stray.txt").write_bytes(b"?")

    assert await storage.list("t", "alice") == []
    assert await storage.get(FileRef("t", "alice", "stray.txt", "text/plain", 1)) is None


async def test_the_database_backend_keeps_its_row_in_the_core_files_table(db, tenant: str) -> None:
    storage = DatabaseFileStorage(db)
    ref = await storage.put(tenant, "alice", "k.txt", b"row", content_type="text/plain")

    with db.read() as view:
        row = view.get(FILES, (tenant, "alice", "k.txt"))
    assert row is not None and bytes(row["data"]) == b"row" and row["content_type"] == "text/plain"

    await storage.delete(ref)
    with db.read() as view:
        assert view.get(FILES, (tenant, "alice", "k.txt")) is None


def test_both_backends_satisfy_the_protocol(db, tmp_path: Path) -> None:
    assert isinstance(DatabaseFileStorage(db), FileStorage)
    assert isinstance(LocalDirectoryFileStorage(tmp_path), FileStorage)
