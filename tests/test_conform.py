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

from ag_ui.core import EventType, RunAgentInput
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
from rb2.core.adapter import TurnContext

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


class _ProjectAdapter:
    """Stands in for whatever agent the image under test actually serves."""

    sdk = "mine"

    def stream(self, ctx):  # pragma: no cover - never run; only its presence is asserted
        raise AssertionError("the project's own agent is not what a conformance run drives")


def test_the_conformance_agent_is_served_only_under_the_switch(monkeypatch):
    """The contract's process section: while ``RAGBITS_CONFORM`` is set an image serves
    ``rb2.conform`` beside its own agents, and without it the agent does not exist at all."""
    from rb2.serve.adapters import CONFORM_AGENT, resolve_adapters

    project = {"mine": _ProjectAdapter()}

    monkeypatch.delenv("RAGBITS_CONFORM", raising=False)
    assert list(resolve_adapters(dict(project))) == ["mine"]

    monkeypatch.setenv("RAGBITS_CONFORM", "1")
    assert set(resolve_adapters(dict(project))) == {"mine", CONFORM_AGENT}


def _conform_context() -> TurnContext:
    return TurnContext(
        tenant_id="conform-tenant",
        conversation_id="conform-1",
        run_input=RunAgentInput(
            thread_id="conform-1",
            run_id="r1",
            messages=[],
            tools=[],
            context=[],
            state=None,
            forwarded_props=None,
        ),
    )


async def test_the_conformance_agent_streams_until_something_cancels_it():
    """What makes it interruptible: it opens a run and keeps producing, so a conformance run always
    has a turn in flight to send SIGTERM into. A run that ended on its own would be a race."""
    from rb2.serve.adapters import ConformAdapter

    stream = ConformAdapter().stream(_conform_context())
    seen = [await anext(stream) for _ in range(6)]

    assert seen[0].type == EventType.RUN_STARTED
    assert not any(event.type == EventType.RUN_FINISHED for event in seen), (
        "the run ended by itself — there would be nothing left to interrupt"
    )
    await stream.aclose()  # what a cancelled turn does to it; must not hang


async def test_the_conformance_agent_ends_itself_if_nobody_interrupts_it():
    """The backstop: a pipeline that died holding the stream must not leave a container generating
    forever. The run closes cleanly, so what it leaves behind is a finished turn, not a torn one."""
    from rb2.serve.adapters import ConformAdapter

    seen = [event async for event in ConformAdapter(limit_s=0.0).stream(_conform_context())]

    assert [event.type for event in seen][-1] == EventType.RUN_FINISHED
    assert [event.type for event in seen][0] == EventType.RUN_STARTED


def _terminated(**observed) -> Target:
    """A target whose termination scenario already happened, so the judgement can be tested without
    docker — the same way ``_target`` fabricates HTTP answers."""
    from rb2.conform import Termination

    run = Termination(budget_s=10.0, **observed)
    return Target(base_url="http://image", instance="demo-0", launcher=Launcher(), terminate=lambda _: run)


def test_a_prompt_exit_that_recorded_nothing_fails_on_the_record():
    """The reason the runner reads the record back at all. A server whose SIGTERM handler exits
    immediately looks *better* than a correct one from outside — it is faster and its status is 0 —
    so exit alone would grade the two the wrong way round."""
    from rb2.conform import check_termination_exit, check_termination_records, check_termination_signal

    dropped = _terminated(exit_code=0, took_s=0.0, status="active")
    assert check_termination_signal(dropped).ok, "it did react to the signal; that much is true"
    assert check_termination_exit(dropped).ok, "and it exited well inside the budget"
    outcome = check_termination_records(dropped)
    assert outcome.ok is False and "active" in outcome.detail


def test_a_clean_teardown_passes_all_three():
    from rb2.conform import check_termination_exit, check_termination_records, check_termination_signal

    clean = _terminated(exit_code=0, took_s=1.2, status="cancelled")
    assert all(
        check(clean).ok for check in (check_termination_signal, check_termination_records, check_termination_exit)
    )


def test_a_container_killed_at_the_end_of_the_budget_fails_the_signal():
    """The regression the reference image's SIGTERM chaining exists to prevent: a server that waits
    for its open streams is still generating when the SIGKILL lands."""
    from rb2.conform import SIGKILL_EXIT, check_termination_exit, check_termination_signal

    killed = _terminated(exit_code=SIGKILL_EXIT, took_s=10.0, status=None)
    assert check_termination_signal(killed).ok is False
    assert check_termination_exit(killed).ok is False


def test_termination_is_skipped_when_there_is_no_image_to_stop():
    """Under ``--url`` the pipeline owns the container and the runner has only a URL."""
    from rb2.conform import check_termination_records, check_termination_signal

    without = Target(base_url="http://image", instance="demo-0", launcher=Launcher())
    for check in (check_termination_signal, check_termination_records):
        outcome = check(without)
        assert outcome.ok is None and "--image" in outcome.detail


def test_the_termination_scenario_runs_once_for_all_three_checks():
    """It starts two containers and drives a turn — by far the most expensive thing the runner does,
    and a cost the three judgements must share rather than repeat."""
    from rb2.conform import (
        Termination,
        check_termination_exit,
        check_termination_records,
        check_termination_signal,
    )

    runs = []

    def once(_target: Target) -> Termination:
        runs.append(1)
        return Termination(budget_s=10.0, exit_code=0, took_s=1.0, status="cancelled")

    target = Target(base_url="http://image", instance="demo-0", launcher=Launcher(), terminate=once)
    for check in (check_termination_signal, check_termination_records, check_termination_exit):
        assert check(target).ok
    assert len(runs) == 1


def test_a_scenario_that_could_not_be_carried_out_skips_rather_than_crashing_the_run():
    from rb2.conform import check_termination_records, check_termination_signal

    def broken(_target: Target):
        raise OSError("docker daemon is not running")

    target = Target(base_url="http://image", instance="demo-0", launcher=Launcher(), terminate=broken)
    outcome = check_termination_signal(target)
    assert outcome.ok is None and "docker daemon" in outcome.detail
    assert check_termination_records(target).ok is None


def test_an_image_that_serves_no_conformance_agent_fails_rather_than_skipping():
    """The contract makes serving `rb2.conform` under RAGBITS_CONFORM a **must**, and a requirement
    that answers "skipped" when it is unmet is not a requirement. This is the pinned-older-ragbits
    case the clause exists for: that image accepts the turn and has no such agent."""
    from rb2.conform import check_termination_exit, check_termination_records, check_termination_signal

    missing = _terminated(refused="the run ended before it could be interrupted; does this image serve 'rb2.conform'?")
    for check in (check_termination_signal, check_termination_records, check_termination_exit):
        outcome = check(missing)
        assert outcome.ok is False, f"{check.__name__} let a violated must through"
        assert "rb2.conform" in outcome.detail


def test_an_image_that_refuses_an_unauthenticated_turn_is_skipped_not_failed():
    """Nothing in the contract makes an image admit an unauthenticated caller, so a 401 leaves the
    property unestablished rather than violated — the same answer the launcher-route checks give."""
    from rb2.conform import check_termination_records, check_termination_signal

    unauthenticated = _terminated(
        unavailable="the image refuses an unauthenticated turn, so no run can be put in flight"
    )
    for check in (check_termination_signal, check_termination_records):
        assert check(unauthenticated).ok is None


def test_a_container_with_no_exit_status_is_not_a_pass():
    """`exit_code is None` means the runner never learned what happened; passing the signal check on
    it would grade an unknown as a success."""
    from rb2.conform import check_termination_signal

    assert check_termination_signal(_terminated(took_s=1.0, status="cancelled")).ok is False


def test_the_run_arguments_differ_only_where_the_two_callers_do():
    """One argv builder serves both containers this runner starts, so they cannot drift: the
    published port is loopback-only in each, and only the termination scenario keeps its container
    after it stops (it reads the exit code off it) and binds a state directory in."""
    from rb2.conform import run_argv

    env = container_env(8199, "demo-0", "PUBKEY")

    disposable = run_argv("docker", env, remove=True)
    assert disposable[:2] == ["docker", "run"]
    assert "--rm" in disposable
    assert "127.0.0.1:8199:8199" in disposable, "a bare port:port would publish through the host firewall"
    assert "RAGBITS_INSTANCE_ID=demo-0" in disposable
    assert "--volume" not in disposable

    kept = run_argv("docker", env, remove=False, mount=("/host/state", "/var/lib/ragbits-conform"))
    assert "--rm" not in kept, "a self-removing container has no exit code left to read"
    assert "/host/state:/var/lib/ragbits-conform" in kept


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
