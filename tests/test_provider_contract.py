"""The execution-provider fixtures in `contract/execution-provider/v3/` hold together.

The launcher's half of the contract is held to these files in Rust
(``launcher/ragbits/src/provider/contract.rs``, ``mod tests``). What is held here is the *fixture
set itself* and the Python side of the versioning rule: every v3 fixture validates against its
schema, the lists implementations read agree with the constants `rb2.contracts` embeds, the three
modes and the concurrent-ensure scenario are covered, and a version integer that is not 3 is
refused in the documented sentence.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from rb2 import contracts
from referencing import Registry, Resource

CONTRACT_V3 = Path(__file__).resolve().parents[1] / "contract" / "execution-provider" / "v3"
SCHEMA_V3 = CONTRACT_V3 / "schema"

#: Every normative fixture, and the schema that describes it. A fixture without a schema here is a
#: fixture nobody can validate, so the pairing is exhaustive and `test_every_v3_fixture_is_paired`
#: says so.
V3_PAIRS: dict[str, str] = {
    "get-info.local.response.json": "get-info.response.schema.json",
    "get-info.kubernetes.response.json": "get-info.response.schema.json",
    "get-capabilities.local.response.json": "get-capabilities.response.schema.json",
    "get-capabilities.kubernetes.response.json": "get-capabilities.response.schema.json",
    "apply-project.local.request.json": "apply-project.request.schema.json",
    "apply-project.kubernetes.request.json": "apply-project.request.schema.json",
    "ensure-runtime.pooled.request.json": "ensure-runtime.request.schema.json",
    "ensure-runtime.conversation.request.json": "ensure-runtime.request.schema.json",
    "ensure-runtime.user.request.json": "ensure-runtime.request.schema.json",
    "ensure-runtime.pooled.response.json": "ensure-runtime.response.schema.json",
    "ensure-runtime.conversation.response.json": "ensure-runtime.response.schema.json",
    "ensure-runtime.user.response.json": "ensure-runtime.response.schema.json",
    "inspect-runtime.response.json": "scope-status.response.schema.json",
    "list-runtimes.response.json": "list-runtimes.response.schema.json",
    "list-instances.response.json": "list-instances.response.schema.json",
    "get-project-status.response.json": "get-project-status.response.schema.json",
    "drain-runtime.request.json": "drain-runtime.request.schema.json",
    "drain-runtime.response.json": "drain-runtime.response.schema.json",
    "error.unsupported-mode.response.json": "error.response.schema.json",
    "error.stale-generation.response.json": "error.response.schema.json",
    "error.capacity-exhausted.response.json": "error.response.schema.json",
    "error.unsupported-field.response.json": "error.response.schema.json",
    "versions.json": "versions.schema.json",
}
V3_SCENARIOS = (
    "ensure-runtime.concurrent.scenario.json",
    "ensure-runtime.replace.scenario.json",
    "terminate-runtime.scenario.json",
)
V3_LISTS = ("reserved-env.json",)


def v3(name: str) -> Any:
    return json.loads((CONTRACT_V3 / name).read_text(encoding="utf-8"))


def fixture(name: str) -> Any:
    """A version 1 fixture (`contract/execution-provider/v1/`)."""
    return json.loads((CONTRACT_V3.parent / "v1" / name).read_text(encoding="utf-8"))


def _registry() -> Registry:
    registry: Registry = Registry()
    for path in SCHEMA_V3.glob("*.schema.json"):
        schema = json.loads(path.read_text(encoding="utf-8"))
        registry = registry.with_resource(schema["$id"], Resource.from_contents(schema))
        registry = registry.with_resource(path.name, Resource.from_contents(schema))
    return registry


def validator(schema: str) -> Draft202012Validator:
    return Draft202012Validator(json.loads((SCHEMA_V3 / schema).read_text(encoding="utf-8")), registry=_registry())


def test_every_v3_fixture_is_paired() -> None:
    on_disk = {path.name for path in CONTRACT_V3.glob("*.json")}
    assert on_disk == set(V3_PAIRS) | set(V3_SCENARIOS) | set(V3_LISTS)


@pytest.mark.parametrize(("name", "schema"), sorted(V3_PAIRS.items()))
def test_v3_fixture_matches_its_schema(name: str, schema: str) -> None:
    errors = sorted(validator(schema).iter_errors(v3(name)), key=lambda e: list(e.path))
    assert not errors, "\n".join(f"{name}: /{'/'.join(map(str, e.path))}: {e.message}" for e in errors)


def test_v3_scenario_bodies_match_the_schemas() -> None:
    ensure = validator("ensure-runtime.request.schema.json")
    response = validator("ensure-runtime.response.schema.json")
    concurrent = v3("ensure-runtime.concurrent.scenario.json")
    for body in concurrent["requests"]:
        ensure.validate(body)
    for body in concurrent["responses"]:
        response.validate(body)
    replace = v3("ensure-runtime.replace.scenario.json")
    for step in replace["steps"]:
        if step["call"] == "ensure_runtime":
            ensure.validate(step["request"])


def test_the_version_is_the_integer_and_the_names_are_names() -> None:
    versions = v3("versions.json")
    assert versions["current"] == contracts.EXECUTION_PROVIDER_VERSION == 2
    assert versions["runtime_calls_version"] == contracts.RUNTIME_CALLS_VERSION == 3
    assert versions["path_prefix"] == "/v1" and versions["fixture_dir"] == "v1"
    by_version = {entry["version"]: entry for entry in versions["history"]}
    # Version 2 lived under version 1's names: the rule this fixture exists to record.
    assert by_version[2]["fixture_dir"] == "v1" and by_version[2]["path_prefix"] == "/v1"
    assert by_version[3]["fixture_dir"] == "v3"
    assert set(versions["retired"]) == {1} and versions["supported"] == [2]
    for name in ("get-info.local.response.json", "get-info.kubernetes.response.json"):
        info = v3(name)
        assert info["contract_version"] == 3 and 3 in info["contract_versions"]
    assert versions["mismatch_message"] == contracts.PROVIDER_MISMATCH
    assert versions["unsupported_message"] == contracts.PROVIDER_UNSUPPORTED


def test_a_mismatched_provider_version_fails_clearly() -> None:
    assert contracts.check_provider_version(2, base_url="https://p") == 2
    assert contracts.check_provider_version(2, base_url="https://p", served=[2, 3]) == 2
    with pytest.raises(contracts.ContractVersionMismatch) as caught:
        contracts.check_provider_version(3, base_url="https://ragbits-k8s.internal", served=[2, 3])
    assert str(caught.value) == (
        "execution provider at https://ragbits-k8s.internal speaks contract version 3; this launcher speaks version 2"
    )
    assert (caught.value.reported, caught.value.expected) == (3, 2)
    for not_a_version in ("3", "/v3", 3.0, True, 0, -1):
        with pytest.raises(contracts.ContractError):
            contracts.check_provider_version(not_a_version, base_url="https://p")


def test_an_unsupported_version_has_no_fixture_dir() -> None:
    assert contracts.fixture_dir("execution-provider", 3) == CONTRACT_V3
    assert contracts.fixture_dir("execution-provider", 2).name == "v1"
    with pytest.raises(contracts.UnsupportedContractVersion) as caught:
        contracts.fixture_dir("execution-provider", 4)
    assert str(caught.value) == "execution-provider contract version 4 is not supported by this build (supported: [2])"
    with pytest.raises(contracts.ContractError):
        contracts.fixture_dir("no-such-contract", 1)


def test_v3_capabilities_advertise_the_modes() -> None:
    for name in ("get-capabilities.local.response.json", "get-capabilities.kubernetes.response.json"):
        capabilities = v3(name)
        assert "pooled" in capabilities["modes"]
        assert set(capabilities["modes"]) <= {"pooled", "conversation", "user"}
        assert capabilities["isolation"] in {"process", "container"}


def test_v3_fixtures_cover_every_mode() -> None:
    requests = {
        v3(f"ensure-runtime.{mode}.request.json")["scope"]["mode"] for mode in ("pooled", "conversation", "user")
    }
    assert requests == {"pooled", "conversation", "user"}
    applied = {
        rev["execution"]["mode"]
        for name in ("apply-project.local.request.json", "apply-project.kubernetes.request.json")
        for rev in v3(name)["revisions"]
    }
    assert applied == {"pooled", "conversation", "user"}
    pooled = v3("ensure-runtime.pooled.response.json")
    assert len(pooled["runtimes"]) == 2, "a pool shows more than one member so the shape is visibly a list"
    for mode in ("conversation", "user"):
        assert len(v3(f"ensure-runtime.{mode}.response.json")["runtimes"]) == 1
    listed = {scope["mode"] for scope in v3("list-runtimes.response.json")["runtimes"]}
    assert listed == {"pooled", "conversation", "user"}
    statuses = {r["status"] for scope in v3("list-runtimes.response.json")["runtimes"] for r in scope["runtimes"]}
    assert {"ready", "draining", "failed"} <= statuses


def test_the_concurrent_ensure_scenario_has_one_creation() -> None:
    scenario = v3("ensure-runtime.concurrent.scenario.json")
    assert len(scenario["requests"]) == 2 and scenario["requests"][0] == scenario["requests"][1]
    created = [r["created"] for r in scenario["responses"]]
    assert created.count(True) == 1
    ids = {
        (r["scope_id"], r["generation"], tuple(m["runtime_id"] for m in r["runtimes"])) for r in scenario["responses"]
    }
    assert len(ids) == 1
    assert all(r["scope_id"] == scenario["scope_id"] for r in scenario["responses"])


def test_the_replace_scenario_fences_the_old_generation() -> None:
    steps = v3("ensure-runtime.replace.scenario.json")["steps"]
    generations = [s["request"]["generation"] for s in steps if s["call"] == "ensure_runtime"]
    assert generations == [2, 3, 2]
    stale = [s for s in steps if s["expect"].get("error_code") == "stale_generation"]
    assert {s["call"] for s in stale} == {"ensure_runtime", "terminate_runtime"}
    assert all(s["expect"]["status_code"] == 409 for s in stale)
    assert steps[-1] == {"call": "inspect_runtime", "expect": {"status_code": 200, "generation": 3}}


def test_terminate_is_idempotent_in_the_scenario() -> None:
    steps = v3("terminate-runtime.scenario.json")["steps"]
    codes = [(s["call"], s["expect"]["status_code"]) for s in steps]
    assert codes == [
        ("terminate_runtime", 204),
        ("terminate_runtime", 204),
        ("inspect_runtime", 404),
        ("terminate_runtime", 204),
    ]


def test_v3_reserved_env_agrees_with_the_python_constants() -> None:
    reserved = v3("reserved-env.json")
    assert set(reserved["registration_refuses"]) >= set(fixture("reserved-env.json")["registration_refuses"]), (
        "v3 keeps v2's five"
    )
    assert reserved["addressing_refuses"] == fixture("reserved-env.json")["addressing_refuses"]
    assert tuple(reserved["agent_refuses"]) == contracts.AGENT_REFUSES
    assert tuple(reserved["agent_refuses_prefixes"]) == contracts.AGENT_REFUSES_PREFIXES
    assert set(reserved["provider_applies_agent"]) >= set(contracts.AGENT_REQUIRED)
    # Everything the provider applies to a runtime is something a registration may not carry,
    # except the scratch dir and revision, which identify nothing.
    applied = set(reserved["provider_applies_agent"]) - {"RAGBITS_SCRATCH_DIR", "RAGBITS_REVISION"}
    assert applied <= set(reserved["registration_refuses"])


def test_no_database_secret_is_named_in_an_agent_env_fixture() -> None:
    for name in ("apply-project.local.request.json", "apply-project.kubernetes.request.json"):
        for revision in v3(name)["revisions"]:
            assert contracts.agent_env_violations(revision.get("agent_env", {})) == []
            assert contracts.agent_env_violations(revision.get("env", {})) == []
    for mode in ("pooled", "conversation", "user"):
        assert contracts.agent_env_violations(v3(f"ensure-runtime.{mode}.request.json")["agent_env"]) == []
    # And the host half is where a backend is named.
    local = v3("apply-project.local.request.json")["revisions"][0]["host_env"]
    assert local["RAGBITS_DB_BACKEND"] == "sqlite"


def test_v3_error_codes_are_the_documented_set() -> None:
    documented = {
        "invalid_spec",
        "unsupported_field",
        "unsupported_mode",
        "stale_generation",
        "capacity_exhausted",
        "not_found",
        "conflict",
        "unauthenticated",
        "forbidden",
        "internal",
    }
    schema = json.loads((SCHEMA_V3 / "error.response.schema.json").read_text(encoding="utf-8"))
    assert set(schema["properties"]["error"]["properties"]["code"]["enum"]) == documented
    text = (CONTRACT_V3.parent / "v3.md").read_text(encoding="utf-8")
    for code in documented:
        assert f"`{code}`" in text, code
