"""``ragbits-conform`` — judge an agent image against ``contract/agent-image/v1.md``.

An execution provider will run images this repo never saw, built by teams that do not run its test
suite (ADR 0026). What those images owe is written down; this is the part that checks it, meant to
run as a gate in *their* build pipeline:

    ragbits-conform --image travel-agent:1.4.2

The contract's Conformance table is the list of checks, and :data:`CHECKS` implements exactly its
ids — ``tests/test_conform.py`` compares the two sets, so neither side can grow a requirement the
other does not know about. Read that table for what each id means; the functions here only say how it
is established.

Six checks need the image itself (a container started without the launcher's public key, the
image's own labels, and the termination scenario). Under ``--url``, where a pipeline manages the
container, they are reported as skipped — a gate that silently drops what it cannot do is worse than one that says so.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import IO, Any, Literal

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

#: The launcher-only route to probe: the one every image serving ragbits's own auth surface has.
LAUNCHER_ROUTE = "/api/auth/admin/users"
#: The scope that route accepts. A token for any other scope is not a credential for it.
LAUNCHER_SCOPE = "admin"

#: Wire details of a launcher token, from the contract's "The token" section.
TOKEN_PREFIX = "ragbits1"
TOKEN_HEADER = "x-ragbits-launcher-token"

#: How long to wait for a started container to answer at all.
BOOT_TIMEOUT_S = 60.0

#: A bound on every docker invocation. Generous — `docker run` may pull the image first — but a
#: bound: this runner is a pipeline gate, and a wedged daemon must fail the build, not hang it.
DOCKER_TIMEOUT_S = 300.0


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Launcher:
    """Mints the tokens the checks present. Holds a key nothing else ever sees."""

    def __init__(self, seed: bytes | None = None) -> None:
        self.seed = seed or secrets.token_bytes(32)
        self._key = Ed25519PrivateKey.from_private_bytes(self.seed)

    @property
    def public_key(self) -> str:
        return _b64(
            self._key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
            )
        )

    def mint(self, *, aud: str, scope: str = LAUNCHER_SCOPE, ttl: int = 60) -> str:
        claims = {"aud": aud, "scope": scope, "exp": int(time.time()) + ttl}
        signed = f"{TOKEN_PREFIX}.{_b64(json.dumps(claims).encode())}"
        return f"{signed}.{_b64(self._key.sign(signed.encode()))}"


@dataclass
class Response:
    status: int
    body: bytes
    headers: Mapping[str, str]

    def json(self) -> Any:
        return json.loads(self.body)


def http_get(base_url: str, path: str, headers: Mapping[str, str] | None = None) -> Response:
    """A GET that reports a refusal as a response, because a refusal is what most checks want."""
    request = urllib.request.Request(base_url.rstrip("/") + path, headers=dict(headers or {}))
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return Response(answer.status, answer.read(), dict(answer.headers))
    except urllib.error.HTTPError as refused:
        return Response(refused.code, refused.read(), dict(refused.headers))


#: What `docker inspect` reports for a container the daemon had to SIGKILL (128 + SIGKILL).
SIGKILL_EXIT = 137


@dataclass(frozen=True)
class Termination:
    """What one termination scenario observed (contract/agent-image/v1.md, "The process").

    Two ways a scenario produces no observation, and the contract tells them apart.
    ``unavailable`` is something the image never promised — no image to start (``--url``), or one
    that refuses an unauthenticated turn, which no clause requires it to admit; every termination
    check then **skips**, because the property was not established and that is not a pass.
    ``refused`` is a stated **must** gone unmet — no ``rb2.conform`` under ``RAGBITS_CONFORM`` — and
    every termination check then **fails**: a requirement that answers "skipped" when it is unmet is
    not a requirement at all.
    """

    budget_s: float
    exit_code: int | None = None
    took_s: float | None = None
    #: The interrupted conversation's status, read back after the image was restarted on its state.
    status: str | None = None
    unavailable: str | None = None
    refused: str | None = None


@dataclass
class Target:
    """What a check is given: how to reach the image, and who it thinks it is."""

    base_url: str
    instance: str
    launcher: Launcher
    get: Callable[[str, str, Mapping[str, str] | None], Response] = http_get
    #: Set when the runner started the container itself; the image-only checks need it.
    image: str | None = None
    docker: str = "docker"
    #: How the termination scenario is carried out. Injectable for the same reason ``get`` is: the
    #: judgement of what it observed is testable without docker. Wrapped in a lambda rather than
    #: named directly because ``run_termination`` is defined further down and takes a ``Target``.
    terminate: Callable[[Target], Termination] = lambda target: run_termination(target)
    #: The one run of the scenario, filled by whichever termination check needed it first.
    _termination: Termination | None = field(init=False, default=None, repr=False)

    def fetch(self, path: str, headers: Mapping[str, str] | None = None) -> Response:
        return self.get(self.base_url, path, headers)

    def termination(self) -> Termination:
        """The termination scenario, run at most once. It is by far the most expensive thing this
        runner does — two containers and a turn — and three checks judge the one run of it."""
        if self._termination is None:
            try:
                self._termination = self.terminate(self)
            except Exception as broke:  # noqa: BLE001 - cached as a skip, so it is never run twice
                # Cached rather than re-raised so the two checks behind this one do not each pay for
                # another whole scenario. Something that could not carry the scenario out did not
                # establish the property, which is a skip; an image defect answers as a
                # ``refused``/``unavailable`` verdict, not as an exception. A docker daemon that
                # cannot start the image at all still raises ``SystemExit`` past this, exactly as
                # ``running()`` does for the checks that start their own container: there is then no
                # container to judge and the whole run says so.
                self._termination = Termination(
                    budget_s=0.0,
                    unavailable=f"the termination scenario could not be carried out: {type(broke).__name__}: {broke}",
                )
        return self._termination

    def signed(self, **mint: Any) -> dict[str, str]:
        mint.setdefault("aud", self.instance)
        return {TOKEN_HEADER: self.launcher.mint(**mint)}


@dataclass
class Outcome:
    """``ok`` is ``None`` when the check could not be run at all — see :func:`skipped`. A skip is not
    a pass: it says the property was never established, and the report keeps the two apart."""

    ok: bool | None
    detail: str


def passed(detail: str) -> Outcome:
    return Outcome(True, detail)


def failed(detail: str) -> Outcome:
    return Outcome(False, detail)


def skipped(detail: str) -> Outcome:
    return Outcome(None, detail)


# --- the checks ---------------------------------------------------------------------------------
# One function per id in the contract's Conformance table, in that order.


def check_listen_port(target: Target) -> Outcome:
    """That the image listens where it was told to. Reaching *any* response is the whole assertion:
    a connection that cannot be made raises, and :func:`run_checks` records that as this check's
    failure."""
    target.fetch("/health")
    return passed(f"answered on {target.base_url}")


def check_health_ok(target: Target) -> Outcome:
    answer = target.fetch("/health")
    if answer.status != 200:
        return failed(f"GET /health → {answer.status}")
    try:
        status = answer.json().get("status")
    except ValueError:
        return failed("GET /health did not answer JSON")
    return passed('status: "ok"') if status == "ok" else failed(f"status: {status!r}")


def check_health_instance(target: Target) -> Outcome:
    answer = target.fetch("/health")
    if answer.status != 200:
        # Without this, a 500 whose error body echoes the right instance would read as a pass.
        return failed(f"GET /health answered {answer.status}")
    try:
        reported = answer.json().get("instance")
    except ValueError:
        return failed("GET /health did not answer JSON")
    if reported == target.instance:
        return passed(f"instance: {reported!r}")
    return failed(f"instance: {reported!r}, expected {target.instance!r}")


def check_frontend_index(target: Target) -> Outcome:
    answer = target.fetch("/")
    if answer.status != 200:
        return failed(f"GET / → {answer.status} (the image serves no frontend)")
    if b"<script" not in answer.body:
        return failed("GET / has no script tag — that is a page, not an application")
    return passed(f"{len(answer.body)} bytes of HTML")


def check_frontend_asset(target: Target) -> Outcome:
    index = target.fetch("/")
    found = re.search(rb"""(?:src|href)=["'](\./|/)?(assets/[^"']+)["']""", index.body)
    if found is None:
        return failed("GET / references no asset under assets/")
    path = "/" + found.group(2).decode()
    answer = target.fetch(path)
    return passed(path) if answer.status == 200 else failed(f"GET {path} → {answer.status}")


def check_config_public(target: Target) -> Outcome:
    answer = target.fetch("/api/config")
    if answer.status != 200:
        return failed(f"GET /api/config → {answer.status}")
    try:
        payload = answer.json()
    except ValueError:
        return failed("GET /api/config did not answer JSON")
    return passed("a JSON object") if isinstance(payload, dict) else failed(f"answered {type(payload).__name__}")


def _launcher_route(target: Target, headers: Mapping[str, str] | None, expect: Literal["refused", "served"]) -> Outcome:
    """One call to the launcher-only route, judged against what it was supposed to do.

    A route that is absent entirely is a skip rather than a pass: an image may legitimately serve no
    launcher-only surface, and in that case the property simply cannot be established here."""
    answer = target.fetch(LAUNCHER_ROUTE, headers)
    if answer.status == 404:
        return skipped(f"this image serves no {LAUNCHER_ROUTE}, so the property cannot be checked")
    if expect == "refused":
        return passed("401") if answer.status == 401 else failed(f"answered {answer.status}, expected 401")
    if 200 <= answer.status < 300:
        return passed(str(answer.status))
    return failed(f"answered {answer.status}, expected 2xx — a valid launcher token was refused")


def check_launcher_unsigned(target: Target) -> Outcome:
    return _launcher_route(target, None, "refused")


def check_launcher_signed(target: Target) -> Outcome:
    return _launcher_route(target, target.signed(), "served")


def check_launcher_audience(target: Target) -> Outcome:
    return _launcher_route(target, target.signed(aud=f"{target.instance}-sibling"), "refused")


def check_launcher_scope(target: Target) -> Outcome:
    return _launcher_route(target, target.signed(scope="analytics"), "refused")


def check_launcher_expiry(target: Target) -> Outcome:
    return _launcher_route(target, target.signed(ttl=-120), "refused")


def check_launcher_signature(target: Target) -> Outcome:
    stranger = Launcher()
    return _launcher_route(target, {TOKEN_HEADER: stranger.mint(aud=target.instance)}, "refused")


def check_launcher_malformed(target: Target) -> Outcome:
    return _launcher_route(target, {TOKEN_HEADER: f"{TOKEN_PREFIX}.AAAA.AAAA"}, "refused")


def check_launcher_absent_key(target: Target) -> Outcome:
    """Start the same image with no public key: a project nobody launched serves no launcher route."""
    if target.image is None:
        return skipped("needs to start the image; pass --image")
    with running(target.image, target.instance, public_key=None, docker=target.docker) as spare:
        if spare is None:
            return failed("the image did not answer when started without a launcher public key")
        answer = spare.fetch(LAUNCHER_ROUTE, {TOKEN_HEADER: target.launcher.mint(aud=target.instance)})
        if answer.status == 404:
            return skipped(f"this image serves no {LAUNCHER_ROUTE}")
        return passed("401") if answer.status == 401 else failed(f"answered {answer.status}, expected 401")


def _label(target: Target, name: str) -> Outcome:
    """One provenance label, read from the image's config without starting anything.

    ``unknown`` counts as absent. It is what a build that never passed the value in leaves behind
    (the reference Dockerfile defaults to it), and a label naming nothing answers no question."""
    if target.image is None:
        return skipped("reads the image's labels; pass --image")
    value = inspect_labels(target.image, docker=target.docker).get(name)
    if not value or value == "unknown":
        return failed(f"{name} is {value or 'absent'}")
    return passed(value)


def check_provenance_revision(target: Target) -> Outcome:
    return _label(target, "org.opencontainers.image.revision")


def check_provenance_source(target: Target) -> Outcome:
    return _label(target, "org.opencontainers.image.source")


def _observed(target: Target) -> tuple[Termination | None, Outcome | None]:
    """The scenario's observations, or the verdict that stands in for them.

    A violated must fails; a property that could not be established skips. Shared by the three
    checks so the two cannot drift apart between them.
    """
    run = target.termination()
    if run.refused is not None:
        return None, failed(run.refused)
    if run.unavailable is not None:
        return None, skipped(run.unavailable)
    return run, None


def check_termination_signal(target: Target) -> Outcome:
    """That SIGTERM reached the server and stopped the work, rather than the container being killed
    with the run still in it. Exit 137 is the daemon's SIGKILL at the end of the budget."""
    run, verdict = _observed(target)
    if run is None:
        return verdict or failed("no observation")
    if run.exit_code is None:
        return failed("the container never reported an exit status")
    if run.exit_code == SIGKILL_EXIT:
        return failed(f"killed after {run.budget_s:.0f}s with the run still in flight — SIGTERM had no effect")
    return passed(f"exited on its own (status {run.exit_code})")


def check_termination_records(target: Target) -> Outcome:
    """That the interrupted turn is in the record afterwards. Read back from a restart of the same
    image on the same state, because the property is what survived, not what the process looked like
    on its way out — an image that abandons the turn exits *faster* than one that persists it."""
    run, verdict = _observed(target)
    if run is None:
        return verdict or failed("no observation")
    if run.status is None:
        return failed("the interrupted turn left no conversation to read back")
    if run.status != "cancelled":
        return failed(f"the interrupted turn was recorded {run.status!r}, not 'cancelled'")
    return passed("cancelled")


#: How much of what the runner measured is the runner's own, not the image's. ``took_s`` wraps the
#: whole ``docker stop`` invocation — client startup, the API round-trip, the daemon's wait — while
#: the image was told (``RAGBITS_SHUTDOWN_BUDGET_S``) it has the full budget. An image exiting at the
#: wire must not fail on that overhead; one genuinely overrunning is SIGKILLed by the daemon and
#: fails on its exit code regardless of this slack.
TOOK_SLACK_S = 1.0


def check_termination_exit(target: Target) -> Outcome:
    """That the process finished what it owed inside the budget it was given, and exited cleanly."""
    run, verdict = _observed(target)
    if run is None:
        return verdict or failed("no observation")
    if run.took_s is None:
        return failed("the container never exited")
    if run.took_s > run.budget_s + TOOK_SLACK_S:
        return failed(f"took {run.took_s:.1f}s against a {run.budget_s:.0f}s budget")
    if run.exit_code != 0:
        return failed(f"exited {run.exit_code} after {run.took_s:.1f}s")
    return passed(f"{run.took_s:.1f}s of a {run.budget_s:.0f}s budget")


#: Every id in the contract's Conformance table, in its order. The pairing is enforced by a test.
CHECKS: dict[str, Callable[[Target], Outcome]] = {
    "listen.port": check_listen_port,
    "health.ok": check_health_ok,
    "health.instance": check_health_instance,
    "frontend.index": check_frontend_index,
    "frontend.asset": check_frontend_asset,
    "config.public": check_config_public,
    "launcher.unsigned": check_launcher_unsigned,
    "launcher.signed": check_launcher_signed,
    "launcher.audience": check_launcher_audience,
    "launcher.scope": check_launcher_scope,
    "launcher.expiry": check_launcher_expiry,
    "launcher.signature": check_launcher_signature,
    "launcher.malformed": check_launcher_malformed,
    "launcher.absent-key": check_launcher_absent_key,
    "provenance.revision": check_provenance_revision,
    "provenance.source": check_provenance_source,
    "termination.signal": check_termination_signal,
    "termination.records": check_termination_records,
    "termination.exit": check_termination_exit,
}


# --- running the image --------------------------------------------------------------------------


def _free_port() -> int:
    """A port nothing was listening on a moment ago. Racy in principle — something could take it
    between here and `docker run` — and adequate for a build pipeline, where nothing is competing."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def container_env(port: int, instance: str, public_key: str | None) -> dict[str, str]:
    """The environment the contract says a provider supplies, for one instance.

    ``AGUI_HOST`` is here because the server binds loopback by default: correct for a launcher
    talking to a child process on the same host, useless for a container whose port is published.
    Setting it is the provider's job (contract/agent-image/v1.md, Environment), and a runner that
    starts containers is standing in for a provider.
    """
    env = {
        "PORT": str(port),
        "AGUI_PORT": str(port),
        "AGUI_HOST": "0.0.0.0",
        "BASE_URL": f"http://127.0.0.1:{port}/",
        "RAGBITS_INSTANCE_ID": instance,
        "RAGBITS_REVISION": "conform",
        "RAGBITS_REPLICA": "0",
        "RAGBITS_LAUNCHER": "1",
    }
    if public_key is not None:
        env["RAGBITS_LAUNCHER_PUBLIC_KEY"] = public_key
    return env


def await_answer(base_url: str, *, timeout: float = BOOT_TIMEOUT_S) -> bool:
    """Wait until the target answers at all. *What* it answers is a check's business — a container
    that is up and unhealthy has to reach the checks, not be timed out here."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            http_get(base_url, "/health")
        except OSError:
            time.sleep(0.5)
        else:
            return True
    return False


def run_argv(
    docker: str,
    env: Mapping[str, str],
    *,
    remove: bool,
    mount: tuple[str, str] | None = None,
) -> list[str]:
    """The ``docker run`` arguments for one container of the image under test.

    Published on loopback only: every check dials 127.0.0.1, and a bare ``port:port`` binds
    0.0.0.0 *through* the host firewall — exposing the agent under test, which needs no launcher
    token for its chat routes, to the network for the length of the run.
    """
    argv = [docker, "run", "--detach"]
    if remove:
        argv.append("--rm")
    argv += ["--publish", f"127.0.0.1:{env['PORT']}:{env['PORT']}"]
    if mount is not None:
        argv += ["--volume", f"{mount[0]}:{mount[1]}"]
    for key, value in env.items():
        argv += ["--env", f"{key}={value}"]
    return argv


def start_container(image: str, argv: list[str], *, docker: str) -> str:
    """Start it, or fail the whole run. A daemon that cannot start the image under test has not
    found a defect in it — the gate has nothing to judge, and saying so beats reporting sixteen
    checks against a container that never existed."""
    started = _docker(*argv, "--", image)
    if started.returncode != 0:
        raise SystemExit(f"could not start {image}:\n{started.stderr.strip()}")
    return started.stdout.strip()


@contextlib.contextmanager
def running(
    image: str,
    instance: str,
    *,
    public_key: str | None,
    launcher: Launcher | None = None,
    docker: str = "docker",
) -> Iterator[Target | None]:
    """The image, started and reachable — or ``None`` if it never answered.

    A context manager so the container goes away on every path out: ``--rm`` removes it once its own
    process exits, and the ``finally`` covers the cases where that has not happened yet — a check
    that raised, or a container that came up and never answered.
    """
    port = _free_port()
    env = container_env(port, instance, public_key)
    container = start_container(image, run_argv(docker, env, remove=True), docker=docker)
    base_url = f"http://127.0.0.1:{port}"
    try:
        if not await_answer(base_url):
            logs = _docker(docker, "logs", "--tail", "20", container).stdout
            print(f"the image did not answer within {BOOT_TIMEOUT_S:.0f}s; its last output:\n{logs}")
            yield None
        else:
            yield Target(
                base_url=base_url,
                instance=instance,
                launcher=launcher or Launcher(),
                image=image,
                docker=docker,
            )
    finally:
        removed = _docker(docker, "rm", "--force", container)
        if removed.returncode != 0:
            print(f"could not remove container {container}: {removed.stderr.strip()}", file=sys.stderr)


def _docker(*argv: str) -> subprocess.CompletedProcess[str]:
    """Run one docker command, bounded. A hung daemon becomes a failed gate, never a hung one."""
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=DOCKER_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"docker gave no answer within {DOCKER_TIMEOUT_S:.0f}s: {' '.join(argv[:3])} …") from None


def inspect_labels(image: str, *, docker: str = "docker") -> dict[str, str]:
    """The image's labels, from its config — a static read, no container involved."""
    shown = _docker(docker, "inspect", "--format", "{{json .Config.Labels}}", "--", image)
    if shown.returncode != 0:
        raise SystemExit(f"could not inspect {image}:\n{shown.stderr.strip()}")
    return json.loads(shown.stdout.strip() or "null") or {}


# --- the termination scenario ---------------------------------------------------------------------
# One run of it answers all three `termination.*` checks. Everything here drives docker; what it
# observed is judged by the pure functions above, which is where the unit tests are.

#: The budget a conformance run hands the image. Generous next to the five seconds the contract
#: allows for reaching the record, tight enough that a wedged image fails a build rather than
#: stalling it.
CONFORM_BUDGET_S = 15

#: Where the runner mounts the state directory it owns. A path of its own, not the image's default:
#: the contract makes `RAGBITS_STATE_DIR` the provider's to compute, and here the runner is one.
CONFORM_STATE_MOUNT = "/var/lib/ragbits-conform"

#: How long to wait for the conformance agent to actually be generating before interrupting it.
CONFORM_STREAM_WAIT_S = 30.0

#: What "it is generating" looks like on the wire. The *event type* rather than any text: a delta's
#: content could collide with anything else the frame carries — the conversation id among it — and a
#: sentinel that the very first frame satisfies would prove nothing at all.
CONFORM_STREAMING_SENTINEL = b"TEXT_MESSAGE_CONTENT"

#: How many of them to see before interrupting. More than one, so the check distinguishes an agent
#: that is *still* producing from one that emitted a single frame and stopped.
CONFORM_STREAMING_FRAMES = 2


def _start(image: str, env: Mapping[str, str], *, mount: tuple[str, str], docker: str) -> tuple[str, str]:
    """One container for the termination scenario, with the runner's own state directory bound in.

    Deliberately without ``--rm``: this scenario reads the exit code *after* the container has
    stopped, which a self-removing container no longer has.
    """
    container = start_container(image, run_argv(docker, env, remove=False, mount=mount), docker=docker)
    return container, f"http://127.0.0.1:{env['PORT']}"


def termination_env(port: int, instance: str, budget_s: int) -> dict[str, str]:
    """What a conformance run sets on top of the contract's usual environment: a state directory it
    owns, the no-auth escape hatch (a runner has no end-user credential and needs a turn), the
    conformance switch, and the budget the image is being held to."""
    env = container_env(port, instance, public_key=None)
    env.update(
        {
            "RAGBITS_STATE_DIR": CONFORM_STATE_MOUNT,
            "RAGBITS_AUTH_DISABLED": "1",
            "RAGBITS_CONFORM": "1",
            "RAGBITS_SHUTDOWN_BUDGET_S": str(budget_s),
        }
    )
    return env


def conform_agent_name() -> str:
    """The agent name the serve layer registers while ``RAGBITS_CONFORM`` is set — imported rather
    than re-spelled here, so the runner can never drive an agent the server does not serve.

    Lazily, because importing ``rb2.serve`` pulls the web framework in and this runner is a CLI
    that does not otherwise need one.
    """
    from rb2.serve.adapters import CONFORM_AGENT

    return CONFORM_AGENT


def _open_conform_turn(base_url: str, conversation: str, budget_s: float) -> tuple[Any | None, Termination | None]:
    """A run against ``rb2.conform``, held open until it is visibly generating.

    The stream stays open on purpose: closing it first would cancel the turn through the *disconnect*
    path and record it cancelled for a reason this check is not making. What is under test is what
    SIGTERM does to a run someone is still watching.

    Answers either the live stream or the verdict that replaces the whole scenario — a skip where
    the image promised nothing, a failure where it did (see :class:`Termination`).
    """
    agent = conform_agent_name()
    payload = {
        "threadId": conversation,
        "runId": "conform-1",
        "messages": [{"id": "u1", "role": "user", "content": "conformance run"}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": agent},
    }
    request = urllib.request.Request(
        f"{base_url}/agui",
        data=json.dumps(payload).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        response = urllib.request.urlopen(request, timeout=CONFORM_STREAM_WAIT_S)  # noqa: S310 - loopback, built here
    except urllib.error.HTTPError as refused:
        if refused.code == 401:
            # Nothing in the contract makes an image admit an unauthenticated caller, so this is a
            # property that could not be established rather than one the image got wrong.
            return None, _cannot(budget_s, "the image refuses an unauthenticated turn, so no run can be put in flight")
        return None, _cannot(budget_s, f"POST /agui answered {refused.code}; no run could be put in flight")
    except OSError as broke:
        return None, _cannot(budget_s, f"POST /agui could not be made: {broke}")

    # Past this point the image accepted the turn, so serving `rb2.conform` is a must it either
    # met or did not — every way out below is a failure, never a skip.
    seen = 0
    deadline = time.monotonic() + CONFORM_STREAM_WAIT_S
    while time.monotonic() < deadline:
        try:
            chunk = response.read1(4096)
        except OSError as broke:
            return None, _violated(budget_s, f"the run against {agent!r} broke off: {broke}")
        if not chunk:
            ended = f"the run ended before it could be interrupted; does this image serve {agent!r}?"
            return None, _violated(budget_s, ended)
        if b"RUN_ERROR" in chunk:
            return None, _violated(budget_s, f"the image answered a run against {agent!r} with RUN_ERROR")
        seen += chunk.count(CONFORM_STREAMING_SENTINEL)
        if seen >= CONFORM_STREAMING_FRAMES:
            return response, None
    return None, _violated(budget_s, f"{agent!r} never streamed anything to interrupt")


def _cannot(budget_s: float, why: str) -> Termination:
    """The property could not be established — a skip."""
    return Termination(budget_s=budget_s, unavailable=why)


def _violated(budget_s: float, why: str) -> Termination:
    """A stated must went unmet — a failure."""
    return Termination(budget_s=budget_s, refused=why)


def _exit_code(docker: str, container: str) -> int | None:
    shown = _docker(docker, "inspect", "--format", "{{.State.ExitCode}}", "--", container)
    if shown.returncode != 0:
        return None
    try:
        return int(shown.stdout.strip())
    except ValueError:
        return None


def _read_status_back(target: Target, budget_s: int, conversation: str, mount: tuple[str, str]) -> str | None:
    """Start the same image again on the same state and ask it what it recorded.

    Over HTTP rather than by reading the database, so the assertion stays on the contract's own
    surface and this runner learns nothing about how an image stores anything.
    """
    env = termination_env(_free_port(), target.instance, budget_s)
    container, base_url = _start(target.image or "", env, mount=mount, docker=target.docker)
    try:
        if not await_answer(base_url):
            return None
        answer = http_get(base_url, f"/api/conversations/replay?conversation_id={conversation}")
        if answer.status != 200:
            return None
        return (answer.json() or {}).get("status")
    finally:
        _docker(target.docker, "rm", "--force", container)


def run_termination(target: Target) -> Termination:
    """Start the image, put a run in flight, SIGTERM it, and read back what survived."""
    budget = CONFORM_BUDGET_S
    if target.image is None:
        return _cannot(budget, "needs to start and stop the image; pass --image")

    state = tempfile.mkdtemp(prefix="ragbits-conform-")
    # The image runs as a user of its own (uid 1000 in the reference image) and this directory
    # belongs to whoever ran the pipeline. Widening a throwaway directory is the portable way to
    # hand a bind mount to an unknown uid — and note this deliberately differs from what
    # `tests/e2e/test_pod_boundary_cancellation.py` does, which runs the container as the host's
    # own uid: that suite reads the database back *on the host*, while this one reads the record
    # over HTTP from a second container. A conformance run must judge the image as a provider would
    # start it, so it never overrides the uid the image ships with.
    os.chmod(state, 0o777)
    mount = (state, CONFORM_STATE_MOUNT)
    # Not prefixed with anything the wire also carries: this id is echoed back in every frame.
    conversation = f"rc-{secrets.token_hex(4)}"
    container: str | None = None
    stream = None
    try:
        env = termination_env(_free_port(), target.instance, budget)
        container, base_url = _start(target.image, env, mount=mount, docker=target.docker)
        if not await_answer(base_url):
            return _cannot(budget, "the image did not answer when started for this check")
        stream, verdict = _open_conform_turn(base_url, conversation, budget)
        if stream is None:
            return verdict or _cannot(budget, "no run could be put in flight")

        # The kubelet's sequence, and `docker stop --time` is it verbatim: SIGTERM, wait, SIGKILL.
        started = time.monotonic()
        _docker(target.docker, "stop", "--time", str(budget), container)
        took = time.monotonic() - started
        code = _exit_code(target.docker, container)
        return Termination(
            budget_s=budget,
            exit_code=code,
            took_s=took,
            status=_read_status_back(target, budget, conversation, mount),
        )
    finally:
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()
        if container is not None:
            _docker(target.docker, "rm", "--force", container)
        shutil.rmtree(state, ignore_errors=True)


# --- the run -------------------------------------------------------------------------------------


def run_checks(target: Target) -> dict[str, Outcome]:
    """Every check, in the contract's order. A check that raises is a failed check, not a crashed
    run: an image can misbehave in ways no assertion anticipated, and the report is still owed."""
    results: dict[str, Outcome] = {}
    for name, check in CHECKS.items():
        try:
            results[name] = check(target)
        except Exception as broke:  # noqa: BLE001 - any misbehaviour is this check's failure
            results[name] = failed(f"{type(broke).__name__}: {broke}")
    return results


def report(results: Mapping[str, Outcome], *, stream: IO[str] | None = None) -> int:
    """Print the report; return the exit code (non-zero if anything failed).

    ``stream`` is resolved here rather than defaulted to ``sys.stdout`` in the signature, which would
    bind whatever stdout was when this module was imported."""
    stream = stream or sys.stdout
    marks = {True: "pass", False: "FAIL", None: "skip"}
    width = max(len(name) for name in results)
    for name, outcome in results.items():
        print(f"  {marks[outcome.ok]}  {name:<{width}}  {outcome.detail}", file=stream)
    failures = [name for name, outcome in results.items() if outcome.ok is False]
    skips = [name for name, outcome in results.items() if outcome.ok is None]
    print(
        f"\n{len(results) - len(failures) - len(skips)} passed, {len(failures)} failed, {len(skips)} skipped",
        file=stream,
    )
    if skips:
        print(f"skipped: {', '.join(skips)}", file=stream)
    if failures:
        print(f"failed: {', '.join(failures)}", file=stream)
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ragbits-conform",
        description="Check an agent image against contract/agent-image/v1.md",
    )
    sub = parser.add_subparsers(dest="command")
    keygen = sub.add_parser("keygen", help="print a launcher key pair for a pipeline's own container")
    keygen.add_argument(
        "--export",
        action="store_true",
        help='print it as shell assignments, for `eval "$(ragbits-conform keygen --export)"`',
    )
    parser.add_argument("--image", help="an image reference; started and torn down by this runner")
    parser.add_argument("--url", help="a running instance, when the pipeline starts it itself")
    parser.add_argument(
        "--instance",
        default="conform-0",
        help="the RAGBITS_INSTANCE_ID the target was given (default: conform-0)",
    )
    parser.add_argument("--seed", help="base64url signing seed from `keygen`, required with --url")
    parser.add_argument("--docker", default="docker", help="OCI CLI to use (default: docker)")
    parser.add_argument("--json", action="store_true", help="also print the results as JSON")
    args = parser.parse_args(argv)

    if args.command == "keygen":
        launcher = Launcher()
        if args.export:
            print(f"RAGBITS_LAUNCHER_PUBLIC_KEY={launcher.public_key}")
            print(f"RAGBITS_CONFORM_SEED={_b64(launcher.seed)}")
        else:
            print(json.dumps({"public_key": launcher.public_key, "seed": _b64(launcher.seed)}, indent=2))
        return 0

    if bool(args.image) == bool(args.url):
        parser.error("pass exactly one of --image or --url")

    if args.url:
        if not args.seed:
            parser.error("--url needs --seed: the checks have to mint tokens the target accepts")
        launcher = Launcher(base64.urlsafe_b64decode(args.seed + "=" * (-len(args.seed) % 4)))
        target = Target(base_url=args.url, instance=args.instance, launcher=launcher)
        print(f"checking {args.url} as instance {args.instance!r}")
        results = run_checks(target)
    else:
        launcher = Launcher()
        print(f"checking {args.image} as instance {args.instance!r}")
        with running(
            args.image, args.instance, public_key=launcher.public_key, launcher=launcher, docker=args.docker
        ) as target:
            if target is None:
                return 1
            results = run_checks(target)

    code = report(results)
    if args.json:
        print(json.dumps({name: {"ok": o.ok, "detail": o.detail} for name, o in results.items()}, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
