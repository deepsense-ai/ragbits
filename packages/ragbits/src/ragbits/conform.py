"""``ragbits-conform`` — judge an agent image against ``contract/agent-image/v1.md``.

An execution provider will run images this repo never saw, built by teams that do not run its test
suite (@nb/adr/0031). What those images owe is written down; this is the part that checks it, meant to
run as a gate in *their* build pipeline:

    ragbits-conform --image travel-agent:1.4.2

The contract's Conformance table is the list of checks, and :data:`CHECKS` implements exactly its
ids — ``tests/test_conform.py`` compares the two sets, so neither side can grow a requirement the
other does not know about. Read that table for what each id means; the functions here only say how it
is established.

Three checks need the image itself (a container started without the launcher's public key, and the
image's own labels). Under ``--url``, where a pipeline manages the container, they are reported as
skipped — a gate that silently drops what it cannot do is worse than one that says so.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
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


@dataclass
class Target:
    """What a check is given: how to reach the image, and who it thinks it is."""

    base_url: str
    instance: str
    launcher: Launcher
    get: Callable[[str, str, Mapping[str, str] | None], Response] = http_get
    #: Set when the runner started the container itself; the three image-only checks need it.
    image: str | None = None
    docker: str = "docker"

    def fetch(self, path: str, headers: Mapping[str, str] | None = None) -> Response:
        return self.get(self.base_url, path, headers)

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
    # Published on loopback only: every check dials 127.0.0.1, and a bare `port:port` binds
    # 0.0.0.0 *through* the host firewall — exposing the agent under test, which needs no
    # launcher token for its chat routes, to the network for the length of the run.
    argv = [docker, "run", "--rm", "--detach", "--publish", f"127.0.0.1:{port}:{port}"]
    for key, value in env.items():
        argv += ["--env", f"{key}={value}"]
    started = _docker(*argv, "--", image)
    if started.returncode != 0:
        raise SystemExit(f"could not start {image}:\n{started.stderr.strip()}")
    container = started.stdout.strip()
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
