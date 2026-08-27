"""``ragbits-conform`` measured against the contract that defines it.

The first test is the one that matters: the contract's Conformance table is the list of requirements,
and the runner must implement exactly it. Without that, a conformance suite drifts into being a
different document from the contract it claims to enforce — passing images that no longer conform,
or failing them for something nobody wrote down.

The rest pin the judgement of individual checks against stubbed responses. Running against a real
image is not a unit test; `launcher/ragbits/assets/agent-image/Dockerfile` is what that is for.
"""

from __future__ import annotations

import re
from pathlib import Path

from rb2.conform import (
    CHECKS,
    LAUNCHER_ROUTE,
    TOKEN_HEADER,
    Launcher,
    Response,
    Target,
    check_frontend_asset,
    check_health_instance,
    check_launcher_unsigned,
    check_provenance_revision,
    container_env,
    report,
    run_checks,
)

CONTRACT = Path(__file__).resolve().parents[1] / "contract" / "agent-image" / "v1.md"


def contract_ids() -> list[str]:
    """The ids the contract's Conformance table lists, in document order."""
    table = CONTRACT.read_text().split("## Conformance", 1)[1]
    return re.findall(r"^\| `([a-z.\-]+)` \|", table, flags=re.M)


def _target(answers: dict[str, Response], *, image: str | None = None) -> Target:
    def get(base_url: str, path: str, headers=None) -> Response:
        assert base_url == "http://image"
        return answers.get(path, Response(404, b"", {}))

    return Target(
        base_url="http://image",
        instance="demo-0",
        launcher=Launcher(),
        get=get,
        image=image,
    )


def _json(payload: str, status: int = 200) -> Response:
    return Response(status, payload.encode(), {"content-type": "application/json"})


def test_the_runner_checks_exactly_what_the_contract_lists():
    assert list(CHECKS) == contract_ids()


def test_a_health_answer_naming_another_instance_fails():
    assert check_health_instance(_target({"/health": _json('{"status":"ok","instance":"demo-0"}')})).ok
    other = _target({"/health": _json('{"status":"ok","instance":"someone-else"}')})
    outcome = check_health_instance(other)
    assert outcome.ok is False and "someone-else" in outcome.detail


def test_the_asset_check_follows_the_document_it_read():
    served = {
        "/": Response(200, b'<script src="./assets/app-abc.js"></script>', {}),
        "/assets/app-abc.js": Response(200, b"//", {}),
    }
    assert check_frontend_asset(_target(served)).ok
    served["/assets/app-abc.js"] = Response(404, b"", {})
    assert check_frontend_asset(_target(served)).ok is False


def test_a_launcher_route_that_answers_an_unsigned_call_fails():
    assert check_launcher_unsigned(_target({LAUNCHER_ROUTE: Response(401, b"", {})})).ok
    served = _target({LAUNCHER_ROUTE: _json("[]")})
    assert check_launcher_unsigned(served).ok is False


def test_an_image_without_the_launcher_route_is_skipped_not_passed():
    """The property cannot be established, and saying so beats a green tick."""
    outcome = check_launcher_unsigned(_target({}))
    assert outcome.ok is None and LAUNCHER_ROUTE in outcome.detail


def test_the_image_only_checks_skip_when_there_is_no_image():
    outcome = check_provenance_revision(_target({}))
    assert outcome.ok is None and "--image" in outcome.detail


def test_a_check_that_raises_is_a_failure_not_a_crashed_run():
    def explode(base_url, path, headers=None):
        raise OSError("connection reset")

    target = Target(base_url="http://image", instance="demo-0", launcher=Launcher(), get=explode)
    results = run_checks(target)
    assert set(results) == set(CHECKS)
    assert results["health.ok"].ok is False and "connection reset" in results["health.ok"].detail


def test_the_report_exits_non_zero_only_on_a_failure(capsys):
    assert report({"a": check_launcher_unsigned(_target({LAUNCHER_ROUTE: Response(401, b"", {})}))}) == 0
    assert report({"a": check_launcher_unsigned(_target({LAUNCHER_ROUTE: _json("[]")}))}) == 1
    assert report({"a": check_provenance_revision(_target({}))}) == 0, "a skip is not a failure"
    assert "skipped: a" in capsys.readouterr().out


def test_the_container_environment_carries_what_the_contract_reserves():
    """A runner starting a container stands in for a provider, so it owes the same variables."""
    env = container_env(8199, "demo-0", "PUBKEY")
    assert env["AGUI_PORT"] == env["PORT"] == "8199"
    assert env["AGUI_HOST"] == "0.0.0.0", "a published container port is not reachable on loopback"
    assert env["RAGBITS_INSTANCE_ID"] == "demo-0"
    assert env["RAGBITS_LAUNCHER_PUBLIC_KEY"] == "PUBKEY"
    assert "RAGBITS_LAUNCHER_PUBLIC_KEY" not in container_env(8199, "demo-0", None)


def test_a_token_the_target_would_accept_is_minted_for_it():
    target = _target({})
    header = target.signed()[TOKEN_HEADER]
    assert header.startswith("ragbits1.")
    assert target.signed(aud="other")[TOKEN_HEADER] != header
