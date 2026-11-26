"""The Kubernetes provider answers to `contract/execution-provider/v1/`.

The launcher's half of the contract is already held to these files
(``launcher/ragbits/src/provider/contract.rs``, ``mod tests``). This is the other half: the same
fixtures, read by the Python provider, so the specification cannot drift from either implementation
in silence — which is the whole reason the examples are files rather than fenced blocks in prose.

Two kinds of assertion, and the difference matters:

* **Inputs and published answers** are asserted exactly. ``get_info``, ``get_capabilities`` and
  ``get_registration_schema`` have one right answer for this provider, and an ``apply_project``
  request either parses or is refused at a named path.
* **Observation responses** are asserted on *shape* only. ``list-instances.response.json`` mixes a
  Kubernetes DNS endpoint with a local ``127.0.0.1`` one and shows an unready replica on purpose —
  it illustrates both providers, so no single provider reproduces it byte for byte. The contract
  says as much (§ The examples are fixtures); do not "fix" this into an equality check.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rb2.provider_kubernetes import CONTRACT_VERSION, PROVIDER_ID
from rb2.provider_kubernetes.app import create_app
from rb2.provider_kubernetes.errors import ContractError
from rb2.provider_kubernetes.mapping import MappingSettings, container_env
from rb2.provider_kubernetes.settings import ProviderSettings
from rb2.provider_kubernetes.spec import (
    ADDRESSING_ENV,
    CAPABILITIES,
    RESERVED_ENV,
    ProjectSpec,
    RevisionSpec,
    info,
    registration_schema,
)
from rb2.provider_kubernetes.store import MemoryStore
from rb2.provider_kubernetes.workloads import MemoryWorkloads

CONTRACT = Path(__file__).resolve().parents[1] / "contract" / "execution-provider" / "v1"

#: The namespace and container port the fixtures were written against.
NAMESPACE = "ragbits"
INSTANCE_PORT = 8000

#: `contract/execution-provider/v1.md`, the instance-status table.
INSTANCE_STATUSES = frozenset({"pending", "starting", "ready", "failed", "terminating"})
PROJECT_STATES = frozenset({"stopped", "starting", "healthy"})


def fixture(name: str) -> Any:
    return json.loads((CONTRACT / name).read_text(encoding="utf-8"))


def cases(key: str, *, expected: int) -> list[str]:
    """A fixture list, read at collection time to parametrize over.

    `expected` is not redundant with the set-equality tests below. Those run *inside* a test; this
    runs while pytest is collecting, so a list that lost a name would quietly produce one case
    fewer — a silent drop in coverage rather than a failure. Asserting the count here turns that
    into a collection error, which is loud. Changing a list is meant to mean editing this number.
    """
    names = sorted(fixture("reserved-env.json")[key])
    assert len(names) == expected, (
        f"reserved-env.json:{key} has {len(names)} names, expected {expected} — if the contract "
        f"really changed, update the count here so the parametrized cases stay honest"
    )
    return names


def parse(body: Any) -> ProjectSpec:
    """Read a body the way the ``apply_project`` route does — the URL's project id included, since
    the path is the idempotency key and the body has to agree with it."""
    return ProjectSpec.from_json(body, project_id=body["project_id"])


@pytest.fixture
def client() -> TestClient:
    settings = ProviderSettings(
        namespace=NAMESPACE,
        credential=None,
        insecure=True,
        bind="127.0.0.1",
        port=0,
        instance_port=INSTANCE_PORT,
        registry="europe-west1-docker.pkg.dev/example/ragbits",
    )
    app = create_app(settings, MemoryStore(), MemoryWorkloads(instance_port=INSTANCE_PORT, namespace=NAMESPACE))
    with TestClient(app) as started:
        yield started


# ---- The three published answers ------------------------------------------------------------


def test_info_is_the_documented_answer(client: TestClient) -> None:
    documented = fixture("get-info.kubernetes.response.json")
    assert documented["contract_version"] == CONTRACT_VERSION
    assert documented["provider"] == PROVIDER_ID
    assert info(registry=documented["registry"]) == documented
    assert client.get("/v1/info").json() == documented


def test_capabilities_are_the_documented_answer(client: TestClient) -> None:
    documented = fixture("get-capabilities.kubernetes.response.json")
    assert CAPABILITIES == documented
    assert client.get("/v1/capabilities").json() == documented


def test_registration_schema_is_served_from_the_contract(client: TestClient) -> None:
    """The package serves the specification's own bytes — a symlink into ``contract/`` in a checkout
    and an editable install, a build-time copy of that file in a built artifact. This asserts what
    *this* install serves, so it catches the packaging breaking as much as the schema being edited
    apart from the document; it says nothing about an artifact built from some other checkout."""
    documented = fixture("get-registration-schema.kubernetes.response.json")
    assert registration_schema() == documented
    assert client.get("/v1/registration-schema").json() == documented


# ---- apply_project: the common half is the contract's, `config` is the provider's -------------


def test_the_documented_request_applies(client: TestClient) -> None:
    body = fixture("apply-project.kubernetes.request.json")
    spec = parse(body)
    assert spec.project_id == body["project_id"]
    assert spec.base_url == body["base_url"]
    assert spec.desired == {"stable": 2}
    # Re-reading what we render back has to produce the same spec: `to_json` is what the ConfigMap
    # store writes, and a restart reads it through this same path.
    assert parse(spec.to_json()) == spec

    assert client.put(f"/v1/projects/{body['project_id']}", json=body).status_code == 204


def test_another_providers_config_is_refused_by_this_one(client: TestClient) -> None:
    """The common/provider split, proved from the other side: the local provider's request is a
    valid spec in every part the contract owns, and this provider still refuses it — its `config`
    is not one the published registration schema accepts."""
    body = fixture("apply-project.local.request.json")
    with pytest.raises(ContractError) as raised:
        parse(body)
    assert raised.value.code == "invalid_spec"
    assert raised.value.field is not None
    assert raised.value.field.startswith("/revisions/0/config")

    answer = client.put(f"/v1/projects/{body['project_id']}", json=body)
    assert answer.status_code == 400
    assert answer.json()["error"]["code"] == "invalid_spec"


def test_the_body_must_agree_with_the_url(client: TestClient) -> None:
    body = fixture("apply-project.kubernetes.request.json")
    answer = client.put("/v1/projects/other", json=body)
    assert answer.status_code == 409
    assert answer.json()["error"] == {
        "code": "conflict",
        "message": "the body names project 'travel' but the URL names 'other'",
        "provider": PROVIDER_ID,
        "field": "/project_id",
    }


# ---- The error envelope ----------------------------------------------------------------------


def test_the_error_envelope_is_the_documented_shape() -> None:
    documented = fixture("error.unsupported-field.response.json")["error"]
    ours = ContractError("unsupported_field", documented["message"], field=documented["field"]).envelope()["error"]
    assert set(ours) == set(documented)
    assert {key: type(value) for key, value in ours.items()} == {key: type(value) for key, value in documented.items()}
    # `provider` is the answering provider's own id — the fixture shows the local one refusing.
    assert ours["provider"] == PROVIDER_ID


def test_a_missing_project_is_not_found(client: TestClient) -> None:
    for path in ("/v1/projects/absent/instances", "/v1/projects/absent/status"):
        answer = client.get(path)
        assert answer.status_code == 404
        assert answer.json()["error"]["code"] == "not_found"
        assert answer.json()["error"]["provider"] == PROVIDER_ID


# ---- The two observation responses: shape, not equality ---------------------------------------


def test_list_instances_has_the_documented_shape(client: TestClient) -> None:
    body = fixture("apply-project.kubernetes.request.json")
    client.put(f"/v1/projects/{body['project_id']}", json=body)
    documented = fixture("list-instances.response.json")

    answer = client.get(f"/v1/projects/{body['project_id']}/instances").json()
    assert set(answer) == set(documented)
    assert answer["instances"], "the applied revision's replicas should be reported"
    for instance in answer["instances"]:
        assert set(instance) == set(documented["instances"][0])
        assert isinstance(instance["instance_id"], str)
        assert isinstance(instance["revision_id"], str)
        assert isinstance(instance["replica"], int) and not isinstance(instance["replica"], bool)
        assert isinstance(instance["endpoint"], str)
        assert isinstance(instance["ready"], bool)
        assert instance["status"] in INSTANCE_STATUSES
    for instance in documented["instances"]:
        assert instance["status"] in INSTANCE_STATUSES


def test_project_status_has_the_documented_shape(client: TestClient) -> None:
    body = fixture("apply-project.kubernetes.request.json")
    client.put(f"/v1/projects/{body['project_id']}", json=body)
    documented = fixture("get-project-status.response.json")

    answer = client.get(f"/v1/projects/{body['project_id']}/status").json()
    assert set(answer) == set(documented)
    assert answer["state"] in PROJECT_STATES
    assert documented["state"] in PROJECT_STATES
    # `image` is optional — reported once a pod exists for the revision — so a revision entry is a
    # subset of the fullest documented one and a superset of the leanest.
    fullest = max((set(entry) for entry in documented["revisions"]), key=len)
    leanest = min((set(entry) for entry in documented["revisions"]), key=len)
    for entry in answer["revisions"]:
        assert leanest <= set(entry) <= fullest
        assert isinstance(entry["revision_id"], str)
        assert isinstance(entry["desired"], int) and not isinstance(entry["desired"], bool)
        assert isinstance(entry["ready"], int) and not isinstance(entry["ready"], bool)


def test_delete_is_safe_to_repeat(client: TestClient) -> None:
    body = fixture("apply-project.kubernetes.request.json")
    client.put(f"/v1/projects/{body['project_id']}", json=body)
    for _ in range(2):
        assert client.delete(f"/v1/projects/{body['project_id']}").status_code == 204


# ---- The two env lists ------------------------------------------------------------------------


def test_the_provider_applies_the_documented_three() -> None:
    """The contract keeps three lists and they are not the same list. This provider refuses the three
    per-instance names a spec cannot carry; two more are the launcher's own, delivered *in* the
    spec's `env`, and refusing them here would break every real registration."""
    documented = fixture("reserved-env.json")
    assert RESERVED_ENV == set(documented["provider_applies"])
    assert set(documented["provider_applies"]) < set(documented["registration_refuses"])

    launcher_supplied = set(documented["registration_refuses"]) - set(documented["provider_applies"])
    body = fixture("apply-project.kubernetes.request.json")
    body["revisions"][0]["env"] = dict.fromkeys(launcher_supplied, "supplied-by-the-launcher")
    assert parse(body).revisions[0].env == body["revisions"][0]["env"]


@pytest.mark.parametrize("key", cases("provider_applies", expected=3))
def test_a_spec_cannot_declare_an_instances_own_identity(key: str) -> None:
    body = fixture("apply-project.kubernetes.request.json")
    body["revisions"][0]["env"] = {key: "forged"}
    with pytest.raises(ContractError) as raised:
        parse(body)
    assert raised.value.code == "invalid_spec"
    assert raised.value.field == f"/revisions/0/env/{key}"


def test_addressing_is_the_documented_list() -> None:
    """Where an instance listens is this provider's alone (ADR 0066): a third list, refused by both
    sides and supplied by neither, so it overlaps neither of the other two."""
    documented = fixture("reserved-env.json")
    assert ADDRESSING_ENV == set(documented["addressing_refuses"])
    assert ADDRESSING_ENV.isdisjoint(documented["registration_refuses"])


@pytest.mark.parametrize("key", cases("addressing_refuses", expected=3))
def test_a_spec_cannot_move_where_an_instance_listens(client: TestClient, key: str) -> None:
    body = fixture("apply-project.kubernetes.request.json")
    body["revisions"][0]["env"] = {key: "8102"}
    with pytest.raises(ContractError) as raised:
        parse(body)
    assert raised.value.code == "invalid_spec"
    assert raised.value.field == f"/revisions/0/env/{key}"

    answer = client.put(f"/v1/projects/{body['project_id']}", json=body)
    assert answer.status_code == 400
    assert answer.json()["error"]["field"] == f"/revisions/0/env/{key}"


def _rendered(env: dict[str, str]) -> dict[str, str | None]:
    """What the container sees, for a revision carrying `env` — through the mapping rather than
    through `spec.py`, so a spec that never passed the refusal is what is being asked about."""
    body = fixture("apply-project.kubernetes.request.json")
    spec = parse(body)
    stable = spec.revisions[0]
    forged = RevisionSpec(
        revision_id=stable.revision_id,
        replicas=stable.replicas,
        env={**stable.env, **env},
        config=stable.config,
    )
    settings = MappingSettings(namespace=NAMESPACE, instance_port=INSTANCE_PORT)
    return {entry["name"]: entry.get("value") for entry in container_env(spec, forged, settings)}


def test_the_rendered_pod_listens_where_the_provider_says() -> None:
    """Belt to the refusal's braces: even handed a spec that names an address — one this provider
    never built, from a store written by an older version — the rendered container listens where
    the namespace says. `AGUI_UDS` is dropped rather than overwritten: a pod answering on a socket
    is unreachable through its Service, which is the same failure by another route."""
    rendered = _rendered({"PORT": "8102", "AGUI_PORT": "8102", "AGUI_UDS": "/tmp/agent.sock"})
    assert rendered["PORT"] == str(INSTANCE_PORT)
    assert rendered["AGUI_PORT"] == str(INSTANCE_PORT)
    assert "AGUI_UDS" not in rendered


def test_layer_one_is_still_overridable() -> None:
    """The other half of ADR 0066, and the half a careless ordering change would break: addressing
    moved above the spec's `env`, and nothing else did. `BASE_URL` is computed for the common case
    and a deployment fronted differently replaces it; `RAGBITS_STATE_DIR` is a default; `AGUI_HOST`
    selects an interface rather than a reachable address, so it stays the operator's to set."""
    rendered = _rendered(
        {"AGUI_HOST": "127.0.0.1", "BASE_URL": "https://front.example.com/travel/", "RAGBITS_STATE_DIR": "/srv/travel"}
    )
    assert rendered["AGUI_HOST"] == "127.0.0.1"
    assert rendered["BASE_URL"] == "https://front.example.com/travel/"
    assert rendered["RAGBITS_STATE_DIR"] == "/srv/travel"


def test_identity_is_never_taken_from_the_spec() -> None:
    """Layer 4 is above the spec too, and it is not a value the mapping merges: the three come from
    the pod's own metadata, so a spec naming one cannot even be rendered into the container."""
    entries = {
        entry["name"]: entry
        for entry in container_env(
            parse(fixture("apply-project.kubernetes.request.json")),
            RevisionSpec(revision_id="stable", replicas=1, env={}, config={}),
            MappingSettings(namespace=NAMESPACE, instance_port=INSTANCE_PORT),
        )
    }
    for key in fixture("reserved-env.json")["provider_applies"]:
        assert "valueFrom" in entries[key] or entries[key].get("value") is not None
    assert "valueFrom" in entries["RAGBITS_INSTANCE_ID"]


# ---- The common half's own rules ---------------------------------------------------------------


def _at(body: Any) -> str | None:
    with pytest.raises(ContractError) as raised:
        ProjectSpec.from_json(body)
    assert raised.value.code == "invalid_spec"
    return raised.value.field


def test_a_project_id_is_a_dns_label() -> None:
    body = fixture("apply-project.kubernetes.request.json")
    body["project_id"] = "Travel"
    assert _at(body) == "/project_id"


def test_an_instance_id_stays_within_the_dns_bound() -> None:
    body = fixture("apply-project.kubernetes.request.json")
    body["revisions"][0]["revision_id"] = "r" * 60
    assert _at(body) == "/revisions/0/revision_id"


def test_a_revision_is_declared_once() -> None:
    body = fixture("apply-project.kubernetes.request.json")
    body["revisions"].append(dict(body["revisions"][0]))
    assert _at(body) == "/revisions/1/revision_id"


def test_a_revision_runs_at_least_one_replica() -> None:
    body = fixture("apply-project.kubernetes.request.json")
    body["revisions"][0]["replicas"] = 0
    assert _at(body) == "/revisions/0/replicas"


def test_env_is_a_flat_map_of_strings() -> None:
    body = fixture("apply-project.kubernetes.request.json")
    body["revisions"][0]["env"] = {"LOG_LEVEL": 3}
    assert _at(body) == "/revisions/0/env"


def test_a_source_kind_version_one_accepted_is_named_as_removed() -> None:
    body = fixture("apply-project.kubernetes.request.json")
    body["revisions"][0]["config"]["source"] = {"kind": "git", "url": "https://example.com/travel.git"}
    assert _at(body) == "/revisions/0/config/source/kind"


def test_an_unknown_field_is_ignored_not_refused() -> None:
    """Version 2 tolerates what it does not know: adding a field is not a version change, so a
    launcher newer than this provider must still be understood (`v1.md` § Versioning)."""
    body = fixture("apply-project.kubernetes.request.json")
    body["invented_later"] = {"by": "a newer launcher"}
    body["revisions"][0]["also_invented"] = True
    assert parse(body).desired == {"stable": 2}


# ---- Version 3: `contract/execution-provider/v3/` -------------------------------------------------
#
# The Kubernetes and local providers do not speak version 3 yet (migration plan T17 / T18). What is
# held here is the *fixture set itself* and the Python side of the versioning rule: every v3
# fixture validates against its schema, the lists both implementations will read agree with the
# constants `rb2.contracts` embeds, the three modes and the concurrent-ensure scenario are
# covered, and a version integer that is not 3 is refused in the documented sentence.

from jsonschema import Draft202012Validator  # noqa: E402
from rb2 import contracts  # noqa: E402
from referencing import Registry, Resource  # noqa: E402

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
    assert versions["current"] == contracts.EXECUTION_PROVIDER_VERSION == CONTRACT_VERSION == 2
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
