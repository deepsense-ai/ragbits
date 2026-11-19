"""`contract/agent-image/v2/` — the fixtures for version 2 and the Python side of its rules.

`ragbits-conform` does not judge a version 2 image yet (the runner grows the `role.*`, `env.*` and
`runtime.token.*` checks in the migration plan's T14). What is held here is the fixture set: the
role vocabulary and environment lists `rb2.contracts` embeds equal the fixture both providers
will read; the health shapes carry what the contract requires and no secret; the runtime-token
fixture verifies under its published key with the documented claims; the conformance-id fixture is
consistent with the v1 table and the v2 table; and a version integer is classified the documented way.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from rb2 import contracts

CONTRACT = Path(__file__).resolve().parents[1] / "contract" / "agent-image"
V2 = CONTRACT / "v2"


def v2(name: str) -> Any:
    return json.loads((V2 / name).read_text(encoding="utf-8"))


def conformance_ids(document: Path) -> list[str]:
    table = document.read_text(encoding="utf-8").split("## Conformance", 1)[1].split("## What is not settled", 1)[0]
    return re.findall(r"^\| `([a-z.\-]+)` \|", table, flags=re.M)


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---- versions --------------------------------------------------------------------------------------


def test_the_version_is_the_integer() -> None:
    versions = v2("versions.json")
    assert versions["current"] == contracts.AGENT_IMAGE_VERSION == 2
    assert set(versions["supported"]) == set(contracts.SUPPORTED_IMAGE_VERSIONS) == {1, 2}
    assert versions["fixture_dir"] == "v2"
    assert versions["mismatch_message"] == contracts.IMAGE_MISMATCH
    assert versions["unsupported_message"] == contracts.IMAGE_UNSUPPORTED
    for name in ("health.host.response.json", "health.agent.response.json", "health.standalone.response.json"):
        assert v2(name)["contract_version"] == 2
    assert contracts.fixture_dir("agent-image", 1) == CONTRACT / "v1"
    assert contracts.fixture_dir("agent-image", 2) == V2


def test_an_image_version_is_classified_the_documented_way() -> None:
    assert contracts.check_image_version(None, base_url="http://image") == 1, "no field is a version 1 image"
    assert contracts.check_image_version(2, base_url="http://image") == 2
    assert contracts.check_image_version(1, base_url="http://image", required=1) == 1
    with pytest.raises(contracts.ContractVersionMismatch) as mismatch:
        contracts.check_image_version(1, base_url="http://image", required=2, caller="host")
    assert (
        str(mismatch.value)
        == "image at http://image reports agent-image contract version 1; this host requires version 2"
    )
    with pytest.raises(contracts.UnsupportedContractVersion) as unsupported:
        contracts.check_image_version(3, base_url="http://image")
    assert str(unsupported.value) == "agent-image contract version 3 is not supported by this build (supported: [1, 2])"
    with pytest.raises(contracts.ContractError):
        contracts.check_image_version("2", base_url="http://image")


# ---- roles and environment ---------------------------------------------------------------------------


def test_roles_env_agrees_with_the_python_constants() -> None:
    roles = v2("roles-env.json")
    assert tuple(roles["roles"]) == contracts.ROLES
    assert roles["role_variable"] == contracts.ROLE_VARIABLE
    assert roles["default_role"] == contracts.ROLE_STANDALONE
    assert tuple(roles["agent_refuses"]) == contracts.AGENT_REFUSES
    assert tuple(roles["agent_refuses_prefixes"]) == contracts.AGENT_REFUSES_PREFIXES
    assert tuple(roles["agent_only"]) == contracts.AGENT_ONLY
    # The provider contract's list is the same list: one rule, written once, read twice.
    provider = json.loads(
        (CONTRACT.parent / "execution-provider" / "v3" / "reserved-env.json").read_text(encoding="utf-8")
    )
    assert provider["agent_refuses"] == roles["agent_refuses"]
    assert provider["agent_refuses_prefixes"] == roles["agent_refuses_prefixes"]


def test_host_only_and_agent_only_do_not_overlap_except_the_mode() -> None:
    roles = v2("roles-env.json")
    overlap = set(roles["host_only"]) & set(roles["agent_only"])
    assert overlap == {"RAGBITS_EXECUTION_MODE"}, "both roles need to know the mode; nothing else is shared"
    assert set(roles["agent_refuses"]) & set(roles["agent_only"]) == set()
    assert set(roles["common"]) & set(roles["agent_refuses"]) == set()
    # Every database or launcher-credential variable a host may hold is one an agent refuses.
    secrets = {
        name
        for name in roles["host_only"]
        if name.startswith(("RAGBITS_DB_", "RAGBITS_POSTGRES_"))
        or name
        in {
            "RAGBITS_PROJECT_TOKEN",
            "RAGBITS_LAUNCHER_URL",
            "RAGBITS_LAUNCHER_PUBLIC_KEY",
            "RAGBITS_ENCRYPTION_KEY",
            "RAGBITS_STATE_DIR",
            "RAGBITS_STORAGE_AUTHORITY",
        }
    }
    assert secrets <= set(roles["agent_refuses"])
    assert set(roles["legacy_standalone_only"]) & set(roles["host_only"]) == set()


def test_role_from_env() -> None:
    assert contracts.role_from_env({}) == "standalone"
    assert contracts.role_from_env({"RAGBITS_ROLE": "host"}) == "host"
    assert contracts.role_from_env({"RAGBITS_ROLE": " Agent "}) == "agent"
    with pytest.raises(contracts.ContractError):
        contracts.role_from_env({"RAGBITS_ROLE": "worker"})


@pytest.mark.parametrize("name", contracts.AGENT_REFUSES)
def test_an_agent_refuses_each_listed_variable(name: str) -> None:
    env = {
        "RAGBITS_RUNTIME_ID": "r",
        "RAGBITS_RUNTIME_GENERATION": "1",
        "RAGBITS_RUNTIME_TOKEN": "t",
        "RAGBITS_HOST_URL": "http://h",
        name: "",
    }
    assert contracts.agent_env_violations(env) == [name], "an empty value still counts"
    with pytest.raises(contracts.ContractError) as caught:
        contracts.check_role_environment("agent", env)
    assert name in str(caught.value)


def test_an_agent_refuses_the_prefixed_families() -> None:
    env = {
        "RAGBITS_DB_ANYTHING": "x",
        "RAGBITS_POSTGRES_HOST": "x",
        "PGSSLKEY": "x",
        "PATH": "/usr/bin",
        "RAGBITS_MODEL": "gpt",
    }
    assert contracts.agent_env_violations(env) == ["PGSSLKEY", "RAGBITS_DB_ANYTHING", "RAGBITS_POSTGRES_HOST"]


def test_an_agent_needs_its_identity_and_a_host_must_not_have_one() -> None:
    clean = {
        "RAGBITS_RUNTIME_ID": "r",
        "RAGBITS_RUNTIME_GENERATION": "1",
        "RAGBITS_RUNTIME_TOKEN": "t",
        "RAGBITS_HOST_URL": "unix:///run/host.sock",
        "RAGBITS_SCRATCH_DIR": "/tmp/s",
    }
    contracts.check_role_environment("agent", clean)
    with pytest.raises(contracts.ContractError) as caught:
        contracts.check_role_environment("agent", {"RAGBITS_RUNTIME_ID": "r"})
    assert "RAGBITS_HOST_URL" in str(caught.value) and "RAGBITS_RUNTIME_TOKEN" in str(caught.value)
    contracts.check_role_environment(
        "host", {"RAGBITS_POSTGRES_DSN": "postgresql://x", "RAGBITS_EXECUTION_MODE": "user"}
    )
    contracts.check_role_environment("standalone", {"RAGBITS_DB_PATH": "/x.redb", "RAGBITS_AGGREGATE_URL": "http://l"})
    with pytest.raises(contracts.ContractError) as caught:
        contracts.check_role_environment("host", {"RAGBITS_RUNTIME_TOKEN": "t"})
    assert "wrong role" in str(caught.value)
    with pytest.raises(contracts.ContractError):
        contracts.check_role_environment("worker", {})


# ---- health --------------------------------------------------------------------------------------


def test_health_shapes_carry_the_role_and_no_secret() -> None:
    host = v2("health.host.response.json")
    assert host["status"] == "ok" and host["role"] == "host" and isinstance(host["instance"], str)
    assert set(host["storage"]) == {"backend", "authority"}, "/health names the engine, never a path or a DSN"
    agent = v2("health.agent.response.json")
    assert agent["role"] == "agent" and agent["instance"] is None
    assert {"runtime", "generation", "mode", "registered"} <= set(agent)
    assert "storage" not in agent
    standalone = v2("health.standalone.response.json")
    assert standalone["role"] == "standalone" and standalone["storage"]["authority"] == "instance"
    for name in ("health.host.response.json", "health.agent.response.json", "health.standalone.response.json"):
        text = (V2 / name).read_text(encoding="utf-8")
        assert "postgresql://" not in text and "/ragbits." not in text and "RAGBITS_" not in text


# ---- registration --------------------------------------------------------------------------------


def test_registration_names_the_runtime_its_generation_and_its_version() -> None:
    request = v2("register-runtime.request.json")
    assert {
        "runtime_id",
        "scope_id",
        "generation",
        "mode",
        "revision",
        "contract_version",
        "ragbits_version",
        "max_active_turns",
    } <= set(request)
    assert request["contract_version"] == 2 and request["runtime_id"].startswith(request["scope_id"])
    assert request["runtime_id"] == f"{request['scope_id']}-g{request['generation']}-0"
    accepted = v2("register-runtime.response.json")
    assert accepted["accepted"] is True and accepted["runtime_id"] == request["runtime_id"]
    stale = v2("register-runtime.stale.response.json")
    assert stale["accepted"] is False and stale["code"] == "stale_generation"
    assert stale["current_generation"] > request["generation"]


# ---- the runtime token -----------------------------------------------------------------------------


def test_the_runtime_token_fixture_verifies_with_the_documented_claims() -> None:
    fixture = v2("runtime-token.example.json")
    token = fixture["token"]
    prefix, payload, signature = token.split(".")
    assert prefix == "ragbits1"
    key = Ed25519PublicKey.from_public_bytes(b64url_decode(fixture["public_key"]))
    key.verify(b64url_decode(signature), f"ragbits1.{payload}".encode("ascii"))
    claims = json.loads(b64url_decode(payload))
    assert claims == fixture["claims"]
    assert claims["aud"] == "host" and claims["scope"] == "runtime"
    assert {"sub", "runtime", "generation", "exp"} <= set(claims)
    assert claims["runtime"] == v2("register-runtime.request.json")["scope_id"]
    assert claims["generation"] == v2("register-runtime.request.json")["generation"]
    # The version prefix is signed, so a later format cannot replay this one.
    with pytest.raises(InvalidSignature):
        key.verify(b64url_decode(signature), f"ragbits2.{payload}".encode("ascii"))
    # The claims are serialized the way the launcher token's are: compact, sorted keys.
    assert b64url_decode(payload) == json.dumps(claims, separators=(",", ":"), sort_keys=True).encode()


def test_the_runtime_token_is_not_a_launcher_token() -> None:
    launcher = json.loads((CONTRACT / "v1" / "launcher-token.example.json").read_text(encoding="utf-8"))["claims"]
    runtime = v2("runtime-token.example.json")["claims"]
    assert launcher["aud"] != runtime["aud"] and launcher["scope"] != runtime["scope"]
    assert "runtime" not in launcher and "generation" not in launcher


# ---- conformance ---------------------------------------------------------------------------------------


def test_the_v2_conformance_table_is_v1_plus_the_recorded_changes() -> None:
    v1_ids = conformance_ids(CONTRACT / "v1.md")
    v2_ids = conformance_ids(CONTRACT / "v2.md")
    recorded = v2("conformance-ids.json")
    assert set(recorded["inherited_from_v1"]) | set(recorded["renamed"]) == set(v1_ids)
    assert set(recorded["renamed"].values()) <= set(recorded["added"])
    assert set(v2_ids) == set(recorded["inherited_from_v1"]) | set(recorded["added"])
    assert len(v2_ids) == len(set(v2_ids)), "an id appears once"
    assert v2_ids[0] == "listen.port" and v2_ids[1] == "health.ok"


def test_the_v1_conformance_table_is_untouched_by_the_banner() -> None:
    """`tests/test_conform.py` still compares the runner with v1's table; the historical banner
    must not have changed what it parses."""
    from rb2.conform import CHECKS

    assert list(CHECKS) == conformance_ids(CONTRACT / "v1.md")
