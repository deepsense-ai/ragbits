"""Cancellation propagation across the pod boundary (ADR 0026, PR #95 item 28).

With the local provider, cancellation is free by construction: a client disconnect unwinds the proxy's
response future and a stop is a signal to the child's process group. Behind the Kubernetes provider
the same two promises cross a pod boundary and become weaker guarantees that have to be proven:

* **Disconnect** — the user stops a run; the launcher drops its upstream connection; the only thing
  that reaches the pod is a closed TCP socket. The run behind it must stop and be recorded
  ``cancelled`` (the constitution: "user cancellation propagates to the work").
* **Termination** — a revision is removed or rolled; the kubelet sends SIGTERM to PID 1, waits
  ``terminationGracePeriodSeconds`` and then SIGKILLs. A run mid-stream must be torn down and
  recorded *inside* the grace period: a process still streaming when the SIGKILL lands loses the
  turn ("a failed or cancelled turn is still a recorded turn").

Both run against the real reference agent image (``infra/docker/agent``) in a real container, which is
what a pod is once the API server is out of the picture: PID 1 semantics, a published port, SIGTERM
then SIGKILL after the grace period (``docker stop --time`` is the kubelet's sequence verbatim). The
grace period is the provider's own default, so the test moves when the mapping does.

Opt-in: set ``RAGBITS_E2E_AGENT_IMAGE`` to the image to test (``mise run test:pod-boundary`` builds the
reference image and runs this). Everything else in ``tests/`` stays service-free.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from rb2.conform import container_env, http_get
from rb2.db import Database
from rb2.history.tables import CONVERSATIONS
from rb2.provider_kubernetes.mapping import MappingSettings

IMAGE = os.environ.get("RAGBITS_E2E_AGENT_IMAGE")
DOCKER = os.environ.get("RAGBITS_E2E_DOCKER", "docker")
TENANT = "e2e-tenant"
SERVER = Path(__file__).with_name("pod_boundary_server.py")
GRACE_S = MappingSettings(namespace="e2e", instance_port=8000).termination_grace_s  # the StatefulSet's default
BOOT_S = 60.0

pytestmark = pytest.mark.skipif(
    not IMAGE or shutil.which(DOCKER) is None,
    reason="set RAGBITS_E2E_AGENT_IMAGE to a built reference agent image (and have docker on PATH)",
)


def _docker(*argv: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run([DOCKER, *argv], capture_output=True, text=True, timeout=timeout, check=False)


@dataclass
class Instance:
    container: str
    port: int
    state: Path

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def marker(self, name: str) -> str | None:
        path = self.state / name
        return path.read_text() if path.exists() else None

    def logs(self) -> str:
        return _docker("logs", "--tail", "40", self.container).stderr


@pytest.fixture
def instance(tmp_path: Path) -> Iterator[Instance]:
    """The reference image, running as a provider would run it, with the probe agent mounted in."""
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    state = tmp_path / "state"
    state.mkdir()
    env = container_env(port, "e2e-0", public_key=None)
    env.pop("RAGBITS_LAUNCHER")  # no launcher in front: the test is the launcher
    env.update({"RAGBITS_AUTH_DISABLED": "1", "RAGBITS_TENANT_ID": TENANT, "RAGBITS_STATE_DIR": "/var/lib/agent"})
    # Run as whoever runs the suite, not the image's uid 1000: the claim is a bind mount, so a
    # database the container creates has to be readable back on the host at the end of the test —
    # which is where this reads the recorded turn from. Without it the suite only works for a
    # developer who happens to be uid 1000.
    argv = ["run", "--detach", "--user", f"{os.getuid()}:{os.getgid()}"]
    argv += ["--publish", f"127.0.0.1:{port}:{port}"]
    argv += ["--volume", f"{SERVER}:/app/server.py:ro", "--volume", f"{state}:/var/lib/agent"]
    for key, value in env.items():
        argv += ["--env", f"{key}={value}"]
    started = _docker(*argv, "--", IMAGE)
    assert started.returncode == 0, started.stderr
    container = started.stdout.strip()
    try:
        deadline = time.monotonic() + BOOT_S
        while time.monotonic() < deadline:
            try:
                if http_get(f"http://127.0.0.1:{port}", "/health").status == 200:
                    break
            except OSError:
                pass
            time.sleep(0.2)
        else:
            pytest.fail(f"{IMAGE} never answered /health:\n{_docker('logs', container).stderr}")
        yield Instance(container, port, state)
    finally:
        _docker("rm", "--force", container)


class Stream:
    """One ``/agui`` run held open on a raw socket, so the test decides exactly when the client
    side goes away — the way the launcher's proxy drops its upstream when the user's stream drops."""

    def __init__(self, instance: Instance, conversation_id: str) -> None:
        payload = {
            "threadId": conversation_id,
            "runId": "run-1",
            "messages": [{"id": "u1", "role": "user", "content": "stream forever"}],
            "tools": [],
            "context": [],
            "state": None,
            "forwardedProps": {"agent": "forever"},
        }
        self.conn = http.client.HTTPConnection("127.0.0.1", instance.port, timeout=10)
        self.conn.request("POST", "/agui", body=json.dumps(payload), headers={"content-type": "application/json"})
        self.response = self.conn.getresponse()
        assert self.response.status == 200, self.response.read()

    def read_until_streaming(self, ticks: int = 3) -> None:
        seen = 0
        while seen < ticks:
            chunk = self.response.read1(4096)
            assert chunk, "stream ended before the agent was mid-generation"
            seen += chunk.count(b"tick")

    def drop(self) -> None:
        self.conn.sock.close()
        self.conn.close()


def _await(predicate, *, deadline: float, every: float = 0.1) -> bool:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(every)
    return False


def _conversation(instance: Instance, conversation_id: str) -> dict | None:
    query = urllib.parse.urlencode({"conversation_id": conversation_id})
    response = http_get(instance.base_url, f"/api/conversations/replay?{query}")
    return response.json() if response.status == 200 else None


def _ticks_stopped(instance: Instance) -> bool:
    before = instance.marker("ticks")
    time.sleep(0.3)
    return before == instance.marker("ticks")


def test_a_dropped_client_stream_stops_the_work_in_the_pod(instance: Instance) -> None:
    """Disconnect path: only a closed socket crosses the boundary, and that is enough."""
    conversation_id = f"conv-{uuid.uuid4().hex[:8]}"
    stream = Stream(instance, conversation_id)
    stream.read_until_streaming()
    stream.drop()

    assert _await(lambda: instance.marker("torn-down") is not None, deadline=5.0), (
        f"the agent's teardown never completed after the client left:\n{instance.logs()}"
    )
    assert _ticks_stopped(instance), "the agent kept generating for a stream nobody reads"
    assert _await(lambda: (_conversation(instance, conversation_id) or {}).get("status") == "cancelled", deadline=5.0)
    recorded = _conversation(instance, conversation_id)
    assert recorded is not None and [turn["turn_index"] for turn in recorded["turns"]] == [0]
    assert not any(event["type"] == "RUN_FINISHED" for event in recorded["turns"][0]["events"])
    # and the instance is still serving — one user's stop is not everyone's outage
    assert http_get(instance.base_url, "/health").status == 200


def test_sigterm_mid_stream_tears_the_run_down_inside_the_grace_period(instance: Instance) -> None:
    """Termination path: what a removed or rolled revision does to a run in flight."""
    conversation_id = f"conv-{uuid.uuid4().hex[:8]}"
    stream = Stream(instance, conversation_id)
    stream.read_until_streaming()

    # The kubelet's sequence for a pod of this StatefulSet: SIGTERM to PID 1, SIGKILL after the
    # grace period. The client keeps its stream open throughout — a user mid-conversation does.
    started = time.monotonic()
    stopped = _docker("stop", "--time", str(GRACE_S), instance.container, timeout=GRACE_S + 30)
    took = time.monotonic() - started
    assert stopped.returncode == 0, stopped.stderr
    stream.drop()

    exit_code = int(_docker("inspect", "--format", "{{.State.ExitCode}}", instance.container).stdout.strip())
    logs = instance.logs()
    assert exit_code != 137, f"SIGKILLed after the {GRACE_S}s grace period, the run still in flight:\n{logs}"
    assert took < GRACE_S, f"exit took {took:.1f}s against a {GRACE_S}s grace period:\n{logs}"
    assert exit_code == 0, f"exited {exit_code}:\n{logs}"

    torn_down = instance.marker("torn-down")
    assert torn_down is not None, f"the agent's teardown never completed before the process exited:\n{logs}"
    assert instance.marker("ticks") == str(json.loads(torn_down)["ticks"]), "the agent generated past its teardown"

    # The turn survived as a record — read back from the claim, which is what outlives the pod.
    with Database.open(instance.state / "ragbits.redb").read() as view:
        row = view.get(CONVERSATIONS, (TENANT, conversation_id))
    assert row is not None, "the interrupted turn left no conversation row"
    assert row["status"] == "cancelled", f"the interrupted turn was recorded as {row['status']!r}, not 'cancelled'"
