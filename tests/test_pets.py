from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rb2.core.identity import DirectoryUser
from rb2.core.principal import Principal
from rb2.db import Database, apply_schemas
from rb2.history.tables import CONVERSATIONS, CORE_SCHEMA
from rb2.pets import Achievement, Pet, PetHooks, extension
from rb2.pets import PetHooks
from rb2.pets.store import MODULE, PROGRESS, SCHEMA, PetStore, erase_conversation
from rb2.serve.identity import get_principal


@pytest.fixture
def pets_db(tmp_path: Path):
    db = Database.open(tmp_path / "pets.redb")
    apply_schemas(db, {"pets": SCHEMA, "core": CORE_SCHEMA})
    yield db
    db.close()


@pytest.fixture
def store(pets_db: Database) -> PetStore:
    return PetStore(pets_db)


async def test_locked_selection_and_tenant_isolation(store: PetStore) -> None:
    with pytest.raises(PermissionError):
        await store.select("a", "person", "whale", True)
    await store.access("a", "person", "whale", "grant", "operator")
    await store.select("a", "person", "whale", False)
    assert (await store.read("a", "person"))["selected"] == "whale"
    assert (await store.read("a", "person"))["enabled"] is False
    for tenant, user in [("b", "person"), ("a", "other")]:
        with pytest.raises(PermissionError):
            await store.select(tenant, user, "whale", True)


async def test_achievement_is_idempotent_and_admin_revoke_wins(store: PetStore) -> None:
    for turn in range(9):
        await store.completed("a", "person", "chat", turn)
        await store.completed("a", "person", "chat", turn)
    assert (await store.read("a", "person"))["completed_turns"] == 9
    with pytest.raises(PermissionError):
        await store.select("a", "person", "whale", True)
    await store.completed("a", "person", "other-chat", 0)
    await store.select("a", "person", "whale", True)
    result = await store.access("a", "person", "whale", "revoke", "operator")
    assert result["selected"] == "rabbit"
    await store.completed("a", "person", "chat", 10)
    with pytest.raises(PermissionError):
        await store.select("a", "person", "whale", True)
    await store.access("a", "person", "whale", "automatic", "operator")
    assert (await store.select("a", "person", "whale", True))["selected"] == "whale"


async def test_legacy_opt_out_is_imported_once(store: PetStore) -> None:
    await store.access("a", "person", "whale", "grant", "operator")
    await store.initialize_visibility("a", "person", False)
    assert (await store.read("a", "person"))["enabled"] is False
    await store.select("a", "person", "rabbit", True)
    await store.initialize_visibility("a", "person", False)
    assert (await store.read("a", "person"))["enabled"] is True


async def test_before_turn_does_not_award_and_resume_does_not_count(pets_db: Database, store: PetStore) -> None:
    hooks = PetHooks()
    ctx = SimpleNamespace(
        extras={}, principal=Principal("person", "a"), tenant_id="a", conversation_id="chat", user_text="Hello"
    )
    await hooks.before_turn(ctx, pets_db)
    assert (await store.read("a", "person"))["completed_turns"] == 0
    with pets_db.write_sync("core") as txn:
        txn.put(CONVERSATIONS, ("a", "chat"), {"status": "active"})
    with pets_db.write_sync("pets") as txn:
        hooks.in_commit(ctx, txn, 0)
    with pets_db.write_sync("pets") as txn:
        hooks.in_commit(ctx, txn, 0)  # the same turn delivered twice counts once
    ctx.user_text = None
    with pets_db.write_sync("pets") as txn:
        hooks.in_commit(ctx, txn, 1)
    assert (await store.read("a", "person"))["completed_turns"] == 1


@pytest.mark.parametrize("status", ["error", "cancelled"])
async def test_unsuccessful_turns_do_not_award_pets(pets_db: Database, store: PetStore, status: str) -> None:
    ctx = SimpleNamespace(
        extras={}, principal=Principal("person", "a"), tenant_id="a", conversation_id="chat", user_text="Hello"
    )
    hooks = PetHooks()
    await hooks.before_turn(ctx, pets_db)
    with pets_db.write_sync("core") as txn:
        txn.put(CONVERSATIONS, ("a", "chat"), {"status": status})
        hooks.in_commit(ctx, txn.scoped("pets"), 0)
    assert (await store.read("a", "person"))["completed_turns"] == 0


class Directory:
    async def get_users_by_ids(self, ids: list[str]) -> dict[str, DirectoryUser]:
        return {key: DirectoryUser(key, None, None, "b") for key in ids if key == "other"}

    async def get_user_by_email(self, email: str) -> DirectoryUser | None:
        return None


@pytest.fixture
def client(pets_db: Database) -> TestClient:
    app = FastAPI()
    app.state.db = pets_db
    app.state.user_directory = lambda db: Directory()
    app.dependency_overrides[get_principal] = lambda: Principal("person", "a")
    app.include_router(router())
    return TestClient(app)


def test_client_cannot_forge_unlocks_or_tenant(client: TestClient) -> None:
    assert client.put("/api/pets", json={"selected": "whale", "enabled": True}).status_code == 403
    for extra in [{"tenant": "b"}, {"unlocked": True}, {"completed_turns": 100}]:
        assert client.put("/api/pets", json={"selected": "rabbit", "enabled": True, **extra}).status_code == 422
    assert client.put("/api/pets", json={"selected": "unknown", "enabled": True}).status_code == 422
    assert client.get("/api/pets").headers["cache-control"] == "no-store"


def test_launcher_scopes_and_directory_derived_tenant(client: TestClient, launcher) -> None:
    body = {"user_id": "other", "pet_id": "whale", "access": "grant", "invoked_by": "operator"}
    assert client.get("/api/console/pets").status_code == 401
    assert client.get("/api/console/pets", headers=launcher.headers("tools-read")).status_code == 401
    assert client.get("/api/console/pets", headers=launcher.headers("pets-read")).status_code == 200
    assert client.post("/api/console/pets/access", json=body, headers=launcher.headers("pets-read")).status_code == 401
    result = client.post("/api/console/pets/access", json=body, headers=launcher.headers("pets-manage"))
    assert result.status_code == 200
    assert result.json()["pets"][1]["unlocked"]
    assert not client.get("/api/pets").json()["pets"][1]["unlocked"]
    body["user_id"] = "missing"
    assert (
        client.post("/api/console/pets/access", json=body, headers=launcher.headers("pets-manage")).status_code == 404
    )


def test_default_pet_cannot_be_revoked(client: TestClient, launcher) -> None:
    result = client.post(
        "/api/console/pets/access",
        json={"user_id": "other", "pet_id": "rabbit", "access": "revoke", "invoked_by": "operator"},
        headers=launcher.headers("pets-manage"),
    )
    assert result.status_code == 422


async def test_erasure_forgets_the_counting_cursor_but_keeps_earned_pets(pets_db: Database, store: PetStore) -> None:
    for turn in range(10):
        await store.completed("a", "person", "chat", turn)
    with pets_db.write_sync(MODULE.module_id) as view:
        erase_conversation(view, "a", "chat")
    with pets_db.read() as view:
        assert list(view.prefix(PROGRESS, "a", "chat")) == []
    assert (await store.select("a", "person", "whale", True))["completed_turns"] == 10
