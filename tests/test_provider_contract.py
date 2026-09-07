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
