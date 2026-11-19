"""`rb2.config.StorageConfig` / `ExecutionPolicy` — the `[storage]` and `[execution]` tables
(migration plan T04): conflicting backends, unsupported modes, missing secrets and unsafe file
reuse are refused; user mode needs a principal; budgets are explicit off a laptop.

Pure: nothing is opened. `open_database`'s dispatch over this is `test_database_config.py`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from rb2 import config as ragbits_config
from rb2.config import (
    ConfigError,
    ExecutionPolicy,
    StorageConfig,
    UnsupportedExecutionMode,
    execution_policy,
    sniff_file_engine,
    storage_config,
)

REDB_HEADER = b"redb\x1a\n\xa9\r\n\x05\x00\x00\x00\x10\x00\x00"
SQLITE_HEADER = b"SQLite format 3\x00" + b"\x00" * 84

STORAGE_VARS = (
    "RAGBITS_DB_BACKEND",
    "RAGBITS_DB_PATH",
    "RAGBITS_STATE_DIR",
    "RAGBITS_DB_DSN",
    "RAGBITS_POSTGRES_DSN",
    "RAGBITS_POSTGRES_SCHEMA",
    "RAGBITS_DB_POOL_SIZE",
    "RAGBITS_DB_POOL_TIMEOUT_S",
    "RAGBITS_STORAGE_AUTHORITY",
    "RAGBITS_AGGREGATE_URL",
    "RAGBITS_EXECUTION_MODE",
    "RAGBITS_EXECUTION_IDLE_TIMEOUT_S",
    "RAGBITS_EXECUTION_POOL_SIZE",
    "RAGBITS_EXECUTION_MAX_RUNTIMES",
    "RAGBITS_EXECUTION_MAX_ACTIVE_TURNS",
    "BASE_URL",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in STORAGE_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ragbits_config, "_ENV_LOADED", True)


# ---- storage: defaults and the legacy mode ---------------------------------------------------------


def test_the_default_is_the_legacy_per_instance_redb_file(tmp_path: Path) -> None:
    config = StorageConfig.from_env({"RAGBITS_STATE_DIR": str(tmp_path)}).validate()
    assert (config.backend, config.authority, config.is_legacy) == ("redb", "instance", True)
    assert config.path == tmp_path / "ragbits.redb"
    assert config.max_owners == 1 and config.dsn is None


def test_sqlite_defaults_to_the_host_authority_and_its_own_file_name(tmp_path: Path) -> None:
    config = StorageConfig.from_env({"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_STATE_DIR": str(tmp_path)}).validate()
    assert (config.backend, config.authority) == ("sqlite", "host")
    assert config.path == tmp_path / "ragbits.sqlite"
    assert config.max_owners == 1
    assert config.describe() == {"backend": "sqlite", "authority": "host"}


def test_an_explicit_path_outranks_the_state_dir(tmp_path: Path) -> None:
    env = {
        "RAGBITS_DB_BACKEND": "sqlite",
        "RAGBITS_STATE_DIR": str(tmp_path),
        "RAGBITS_DB_PATH": str(tmp_path / "x.db"),
    }
    assert StorageConfig.from_env(env).path == tmp_path / "x.db"
    assert StorageConfig.from_env(env, path=tmp_path / "y.db").path == tmp_path / "y.db"


def test_postgres_reads_either_dsn_name_and_defaults_to_the_host_authority() -> None:
    new = StorageConfig.from_env({"RAGBITS_DB_BACKEND": "postgres", "RAGBITS_DB_DSN": "postgresql://a"}).validate()
    legacy = StorageConfig.from_env(
        {"RAGBITS_DB_BACKEND": "postgres", "RAGBITS_POSTGRES_DSN": "postgresql://a", "RAGBITS_POSTGRES_SCHEMA": "s"}
    ).validate()
    assert new.dsn == legacy.dsn == "postgresql://a"
    assert (new.authority, legacy.schema, new.max_owners, new.path) == ("host", "s", None, None)
    assert new.pool_size == ragbits_config.DEFAULT_DB_POOL_SIZE and not new.pool_size_explicit


def test_legacy_postgres_as_instance_authority_stays_selectable() -> None:
    config = StorageConfig.from_env(
        {
            "RAGBITS_DB_BACKEND": "postgres",
            "RAGBITS_POSTGRES_DSN": "postgresql://a",
            "RAGBITS_STORAGE_AUTHORITY": "instance",
            "RAGBITS_AGGREGATE_URL": "http://l",
        }
    ).validate()
    assert config.is_legacy and config.legacy_replication


# ---- storage: refusals -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "needle"),
    [
        ({"RAGBITS_DB_BACKEND": "mysql"}, "not a backend"),
        ({"RAGBITS_STORAGE_AUTHORITY": "cluster"}, "not an authority"),
        (
            {"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_STORAGE_AUTHORITY": "instance"},
            "cannot run as RAGBITS_STORAGE_AUTHORITY=instance",
        ),
        ({"RAGBITS_DB_BACKEND": "postgres"}, "requires RAGBITS_DB_DSN"),
        ({"RAGBITS_DB_BACKEND": "postgres", "RAGBITS_DB_DSN": "CHANGE_ME"}, "placeholder"),
        (
            {
                "RAGBITS_DB_BACKEND": "postgres",
                "RAGBITS_DB_DSN": "postgresql://a",
                "RAGBITS_POSTGRES_DSN": "postgresql://b",
            },
            "disagree",
        ),
        (
            {"RAGBITS_DB_BACKEND": "postgres", "RAGBITS_DB_DSN": "postgresql://a", "RAGBITS_DB_PATH": "/x.redb"},
            "database file path",
        ),
        ({"RAGBITS_POSTGRES_DSN": "postgresql://a"}, "requires RAGBITS_DB_BACKEND=postgres"),
        ({"RAGBITS_POSTGRES_SCHEMA": "custom"}, "requires RAGBITS_DB_BACKEND=postgres"),
        ({"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_DB_DSN": "postgresql://a"}, "requires RAGBITS_DB_BACKEND=postgres"),
        (
            {"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_AGGREGATE_URL": "http://launcher"},
            "cannot be combined with the legacy",
        ),
        (
            {
                "RAGBITS_DB_BACKEND": "postgres",
                "RAGBITS_DB_DSN": "postgresql://a",
                "RAGBITS_AGGREGATE_URL": "http://launcher",
            },
            "cannot be combined with the legacy",
        ),
        ({"RAGBITS_DB_POOL_SIZE": "0"}, "at least 1"),
        ({"RAGBITS_DB_POOL_SIZE": "many"}, "not an integer"),
        ({"RAGBITS_DB_POOL_TIMEOUT_S": "-1"}, "must be positive"),
    ],
)
def test_conflicting_or_incomplete_storage_is_refused(env: dict[str, str], needle: str, tmp_path: Path) -> None:
    env = {"RAGBITS_STATE_DIR": str(tmp_path), **env}
    with pytest.raises(ConfigError) as caught:
        StorageConfig.from_env(env).validate()
    assert needle in str(caught.value), str(caught.value)


def test_the_roles_constrain_the_backend(tmp_path: Path) -> None:
    env = {"RAGBITS_STATE_DIR": str(tmp_path)}
    with pytest.raises(ConfigError, match="legacy mode"):
        StorageConfig.from_env(env).validate(role="host")
    StorageConfig.from_env({**env, "RAGBITS_STORAGE_AUTHORITY": "host"}).validate(role="host")
    with pytest.raises(ConfigError, match="agent runtime has no storage"):
        StorageConfig.from_env({**env, "RAGBITS_DB_BACKEND": "sqlite"}).validate(role="agent")
    with pytest.raises(ConfigError, match="legacy mode"):
        StorageConfig.from_env(
            {
                "RAGBITS_DB_BACKEND": "postgres",
                "RAGBITS_DB_DSN": "postgresql://a",
                "RAGBITS_STORAGE_AUTHORITY": "instance",
            }
        ).validate(role="host")
    StorageConfig.from_env({**env, "RAGBITS_DB_BACKEND": "sqlite"}).validate(role="host")
    StorageConfig.from_env(env).validate(role="standalone")


def test_a_file_store_admits_one_host_owner(tmp_path: Path) -> None:
    env = {"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_STATE_DIR": str(tmp_path)}
    StorageConfig.from_env(env).validate(host_replicas=1)
    with pytest.raises(ConfigError, match="admits one host owner"):
        StorageConfig.from_env(env).validate(host_replicas=2)
    StorageConfig.from_env({"RAGBITS_DB_BACKEND": "postgres", "RAGBITS_DB_DSN": "postgresql://a"}).validate(
        host_replicas=12
    )


def test_a_non_local_deployment_states_its_connection_budget() -> None:
    env = {"RAGBITS_DB_BACKEND": "postgres", "RAGBITS_DB_DSN": "postgresql://a"}
    StorageConfig.from_env(env).validate(require_budgets=False)
    with pytest.raises(ConfigError, match="RAGBITS_DB_POOL_SIZE"):
        StorageConfig.from_env(env).validate(require_budgets=True)
    budgeted = StorageConfig.from_env({**env, "RAGBITS_DB_POOL_SIZE": "16"}).validate(require_budgets=True)
    assert budgeted.pool_size == 16 and budgeted.pool_size_explicit


def test_storage_config_derives_the_budget_rule_from_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_DB_BACKEND", "postgres")
    monkeypatch.setenv("RAGBITS_DB_DSN", "postgresql://a")
    assert storage_config().pool_size == ragbits_config.DEFAULT_DB_POOL_SIZE, "a laptop needs no budget"
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/travel/")
    with pytest.raises(ConfigError, match="non-local deployment"):
        storage_config()
    monkeypatch.setenv("RAGBITS_DB_POOL_SIZE", "4")
    assert storage_config().pool_size == 4


# ---- storage: unsafe file reuse ----------------------------------------------------------------------


def test_sniffing_tells_the_engines_apart(tmp_path: Path) -> None:
    assert sniff_file_engine(tmp_path / "missing") is None
    (tmp_path / "empty").write_bytes(b"")
    assert sniff_file_engine(tmp_path / "empty") == "empty"
    (tmp_path / "r").write_bytes(REDB_HEADER)
    assert sniff_file_engine(tmp_path / "r") == "redb"
    (tmp_path / "s").write_bytes(SQLITE_HEADER)
    assert sniff_file_engine(tmp_path / "s") == "sqlite"
    (tmp_path / "u").write_bytes(b"hello")
    assert sniff_file_engine(tmp_path / "u") == "unknown"
    assert sniff_file_engine(tmp_path) == "unknown"


def test_an_existing_redb_file_is_never_opened_as_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "ragbits.sqlite"
    path.write_bytes(REDB_HEADER)
    with pytest.raises(ConfigError) as caught:
        StorageConfig.from_env({"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_DB_PATH": str(path)}).validate()
    assert "existing redb file offered to the sqlite backend" in str(caught.value)
    assert "never converts a store in place" in str(caught.value)


def test_the_other_direction_and_foreign_bytes_are_refused_too(tmp_path: Path) -> None:
    path = tmp_path / "ragbits.redb"
    path.write_bytes(SQLITE_HEADER)
    with pytest.raises(ConfigError, match="existing sqlite file offered to the redb backend"):
        StorageConfig.from_env({"RAGBITS_DB_PATH": str(path)}).validate()
    path.write_bytes(b"not a database")
    with pytest.raises(ConfigError, match="refusing to overwrite"):
        StorageConfig.from_env({"RAGBITS_DB_PATH": str(path)}).validate()


def test_an_absent_empty_or_matching_file_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "ragbits.sqlite"
    env = {"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_DB_PATH": str(path)}
    StorageConfig.from_env(env).validate()
    path.write_bytes(b"")
    StorageConfig.from_env(env).validate()
    path.write_bytes(SQLITE_HEADER)
    StorageConfig.from_env(env).validate()


# ---- execution policy ---------------------------------------------------------------------------------


def test_the_defaults_are_the_designs() -> None:
    policy = ExecutionPolicy.from_env({})
    assert policy == ExecutionPolicy(
        mode="pooled", idle_timeout_s=900, pool_size=1, max_runtimes=None, max_active_turns=None
    )
    assert not policy.is_dedicated and not policy.requires_authenticated_principal
    assert policy.validate() is policy
    assert policy.as_spec() == {"mode": "pooled", "idle_timeout_s": 900, "pool_size": 1}


def test_every_mode_reads_from_the_environment() -> None:
    for mode in ("pooled", "conversation", "user"):
        policy = ExecutionPolicy.from_env(
            {"RAGBITS_EXECUTION_MODE": mode.upper(), "RAGBITS_EXECUTION_IDLE_TIMEOUT_S": "60"}
        ).validate()
        assert policy.mode == mode and policy.idle_timeout_s == 60
        assert policy.is_dedicated == (mode != "pooled")
    dedicated = ExecutionPolicy.from_env(
        {
            "RAGBITS_EXECUTION_MODE": "conversation",
            "RAGBITS_EXECUTION_MAX_RUNTIMES": "5",
            "RAGBITS_EXECUTION_MAX_ACTIVE_TURNS": "1",
        }
    )
    assert dedicated.as_spec() == {
        "mode": "conversation",
        "idle_timeout_s": 900,
        "max_runtimes": 5,
        "max_active_turns": 1,
    }


def test_an_unknown_mode_is_an_unsupported_mode_error() -> None:
    with pytest.raises(UnsupportedExecutionMode, match="not an execution mode"):
        ExecutionPolicy.from_env({"RAGBITS_EXECUTION_MODE": "thread"})
    with pytest.raises(UnsupportedExecutionMode):
        ExecutionPolicy(mode="thread").validate()  # type: ignore[arg-type]


def test_a_mode_the_provider_does_not_advertise_is_refused() -> None:
    policy = ExecutionPolicy(mode="user")
    policy.validate(supported_modes=["pooled", "conversation", "user"])
    with pytest.raises(UnsupportedExecutionMode) as caught:
        policy.validate(supported_modes=["pooled", "conversation"])
    assert "'user' is not supported by the active execution provider" in str(caught.value)
    assert isinstance(caught.value, ConfigError)


def test_user_mode_requires_a_stable_authenticated_principal() -> None:
    policy = ExecutionPolicy(mode="user")
    assert policy.requires_authenticated_principal
    policy.validate(authenticated_principal=True)
    policy.validate(authenticated_principal=None)
    with pytest.raises(ConfigError, match="stable authenticated principal"):
        policy.validate(authenticated_principal=False)
    ExecutionPolicy(mode="conversation").validate(authenticated_principal=False)


def test_budgets_are_explicit_when_required() -> None:
    bare = ExecutionPolicy(mode="conversation")
    bare.validate(require_budgets=False)
    with pytest.raises(ConfigError, match="RAGBITS_EXECUTION_MAX_RUNTIMES and RAGBITS_EXECUTION_MAX_ACTIVE_TURNS"):
        bare.validate(require_budgets=True)
    ExecutionPolicy(mode="conversation", max_runtimes=10, max_active_turns=1).validate(require_budgets=True)


@pytest.mark.parametrize(
    ("policy", "needle"),
    [
        (ExecutionPolicy(idle_timeout_s=0), "idle_timeout_s"),
        (ExecutionPolicy(pool_size=0), "pool_size"),
        (ExecutionPolicy(mode="conversation", pool_size=3), "pooled execution only"),
        (ExecutionPolicy(max_runtimes=0), "max_runtimes"),
        (ExecutionPolicy(max_active_turns=-1), "max_active_turns"),
    ],
)
def test_malformed_budgets_are_refused(policy: ExecutionPolicy, needle: str) -> None:
    with pytest.raises(ConfigError, match=needle):
        policy.validate()


def test_env_values_are_validated_as_integers() -> None:
    with pytest.raises(ConfigError, match="not an integer"):
        ExecutionPolicy.from_env({"RAGBITS_EXECUTION_IDLE_TIMEOUT_S": "soon"})
    with pytest.raises(ConfigError, match="at least 1"):
        ExecutionPolicy.from_env({"RAGBITS_EXECUTION_MAX_RUNTIMES": "0"})


def test_an_agent_definition_overrides_the_deployment_default() -> None:
    base = ExecutionPolicy.from_env(
        {"RAGBITS_EXECUTION_MODE": "pooled", "RAGBITS_EXECUTION_POOL_SIZE": "4", "RAGBITS_EXECUTION_MAX_RUNTIMES": "8"}
    )
    merged = base.merge({"mode": "conversation", "pool_size": 1, "idle_timeout_s": 120})
    assert merged == ExecutionPolicy(
        mode="conversation", idle_timeout_s=120, pool_size=1, max_runtimes=8, max_active_turns=None
    )
    assert base.merge(None) is base
    explicit = ExecutionPolicy(mode="user")
    assert base.merge(explicit) is explicit
    with pytest.raises(ConfigError, match="unknown execution policy field"):
        base.merge({"max_runtime": 3})


def test_execution_policy_reads_env_merges_and_derives_the_budget_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_EXECUTION_MODE", "conversation")
    assert execution_policy().mode == "conversation", "a laptop needs no budgets"
    assert execution_policy({"mode": "pooled", "pool_size": 2}).pool_size == 2
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/travel/")
    with pytest.raises(ConfigError, match="non-local deployment"):
        execution_policy()
    assert execution_policy({"max_runtimes": 4, "max_active_turns": 1}).max_runtimes == 4
    with pytest.raises(UnsupportedExecutionMode):
        execution_policy({"max_runtimes": 4, "max_active_turns": 1}, supported_modes=["pooled"])
