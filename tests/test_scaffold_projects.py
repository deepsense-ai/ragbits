"""What `ragbits init` generates, built and booted — and the branded example made from it.

The launcher's own tests (`launcher/ragbits/src/scaffold.rs`) prove the templates *render*; nothing
proved a rendered project *runs*. That gap shipped a Claude template importing a helper that had
moved, so every scaffolded Claude project died on its first import. Here each framework's project
is rendered from the same embedded templates into a scratch directory and served in a fresh
interpreter, the way `uv run server.py` would, with:

- every optional extension switched off (``RAGBITS_DISABLE_EXTENSIONS`` naming all installed ones),
  since a project generated with nothing but ``ragbits`` and its adapter has none of them;
- no model credential in the environment, since a fresh project has none until `.env` is filled.

`examples/branded_starter` is the same template after branding through configuration alone, so it
is booted by the same driver and checked for what the shared chat UI will render.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

try:  # 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.10, which this project still supports
    import tomli as tomllib

REPO_ROOT = Path(__file__).resolve().parents[1]
SCAFFOLD_RS = REPO_ROOT / "launcher/ragbits/src/scaffold.rs"
TEMPLATES = REPO_ROOT / "launcher/ragbits/assets/templates"
EXAMPLE = REPO_ROOT / "examples/branded_starter"


def _rust_table(name: str) -> list[tuple[str, str, str]]:
    """A `&[(&str, &str, &str)]` table out of scaffold.rs — read, not copied, so the frameworks and
    their model settings are named in one place."""
    body = re.search(rf"pub const {name}: &\[\(&str, &str, &str\)\] = &\[(.*?)\];", SCAFFOLD_RS.read_text(), re.S)
    assert body, f"scaffold.rs no longer declares {name}"
    return re.findall(r'\("([^"]*)", "([^"]*)", "([^"]*)"\)', body.group(1))


FRAMEWORKS = {fid: (display, slug) for fid, display, slug in _rust_table("FRAMEWORKS")}
MODEL_SETTINGS = {fid: (env, default) for fid, env, default in _rust_table("MODEL_SETTINGS")}

#: The importable name of each framework's SDK — the only third-party package a template may name
#: besides ragbits's own dependencies.
SDK_MODULE = {"pydantic_ai": "pydantic_ai", "openai_agents": "agents", "claude_agent": "claude_agent_sdk"}

#: Rendered name of each shared template, as `scaffold::templates` writes it.
SHARED = {
    "pyproject.toml.tmpl": "pyproject.toml",
    "env.example.tmpl": ".env.example",
    "gitignore.tmpl": ".gitignore",
    "config.py.tmpl": "config.py",
    "extensions/__init__.py.tmpl": "extensions/__init__.py",
}

#: The house style's annotation per framework, as `scaffold::house_style` writes it: editable only
#: where a turn reads it.
HOUSE_STYLE = {"claude_agent": "str"}
EDITABLE_HOUSE_STYLE = "Annotated[str, rb2.Editable()]"


def render(name: str, framework: str, target: Path) -> Path:
    """`scaffold::render`'s substitution, applied to the same embedded templates."""
    display, slug = FRAMEWORKS[framework]
    model_env, model_default = MODEL_SETTINGS[framework]
    values = {
        "name": name,
        "adapter_slug": slug,
        "ragbits_repo": str(REPO_ROOT),
        "framework_display": display,
        "model_env": model_env,
        "model_default": model_default,
        "house_style_type": HOUSE_STYLE.get(framework, EDITABLE_HOUSE_STYLE),
        "house_style_doc": "Added to the agent's instructions.",
    }
    sources = [(TEMPLATES / src, dst) for src, dst in SHARED.items()]
    sources += [(path, path.name.removesuffix(".tmpl")) for path in sorted((TEMPLATES / framework).glob("*.tmpl"))]
    target.mkdir(parents=True, exist_ok=True)
    for source, rendered_name in sources:
        text = source.read_text()
        for placeholder in set(re.findall(r"\{\{(\w+)\}\}", text)):
            assert placeholder in values, f"{source.name} uses {{{{{placeholder}}}}}, which this test does not render"
            text = text.replace(f"{{{{{placeholder}}}}}", values[placeholder])
        (target / rendered_name).parent.mkdir(parents=True, exist_ok=True)
        (target / rendered_name).write_text(text)
    return target


# Run in a fresh interpreter from the project's own directory: `server` and `agent` are top-level
# modules there, as under `uv run server.py`, and must not collide with the suite's own imports.
_DRIVER = r"""
import json, os, sys
from rb2.core.extension import discover_extensions
os.environ["RAGBITS_DISABLE_EXTENSIONS"] = ",".join(sorted(discover_extensions()))

from fastapi.testclient import TestClient
import server

built = server.app.fastapi()
out = {}
with TestClient(built) as client:
    out["health"] = client.get("/health").status_code
    out["config"] = client.get("/api/config").json()
    out["index"] = client.get("/").status_code
    for path in sys.argv[1:]:
        if path.startswith("CONSOLE "):
            response = client.get(path.removeprefix("CONSOLE "), headers=json.loads(os.environ["PROBE_HEADERS"]))
            out[path] = [response.status_code, response.json()]
        elif path.startswith("TURN"):
            text = path.removeprefix("TURN").strip() or "hello"
            body = {
                "threadId": text, "runId": text, "tools": [], "context": [], "state": None,
                "messages": [{"id": text, "role": "user", "content": text}], "forwardedProps": {},
            }
            response = client.post("/agui", json=body)
            out["turn"] = out[path] = [response.status_code, response.text]
        else:
            response = client.get(path)
            out[path] = [response.status_code, response.headers.get("content-type", "")]
print("RESULT " + json.dumps(out))
"""


def boot(project: Path, tmp_path: Path, *probes: str, **env: str) -> dict:
    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><title>host app</title>")
    clean = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY") and not k.startswith("RAGBITS_")}
    clean.update(
        RAGBITS_AUTH_DISABLED="1",
        RAGBITS_DB_PATH=str(tmp_path / "ragbits.redb"),
        RAGBITS_FRONTEND_DIST=str(dist),
        PYTHONPATH=str(project),
        **env,
    )
    done = subprocess.run(
        [sys.executable, "-c", _DRIVER, *probes],
        cwd=project,
        env=clean,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, f"{project.name} did not boot:\n{done.stderr[-4000:]}"
    line = next(line for line in done.stdout.splitlines() if line.startswith("RESULT "))
    return json.loads(line.removeprefix("RESULT "))


def reply(turn: list) -> tuple[str, list[dict]]:
    """A finished turn's text, and its tool calls as the chat shows them on their cards."""
    status, stream = turn
    assert status == 200
    events = [json.loads(line.removeprefix("data:")) for line in stream.splitlines() if line.startswith("data:")]
    assert events[-1]["type"] == "RUN_FINISHED", events[-1]
    calls = {e["toolCallId"]: {"name": e["toolCallName"], "args": ""} for e in events if e["type"] == "TOOL_CALL_START"}
    for event in events:
        if event["type"] == "TOOL_CALL_ARGS":
            calls[event["toolCallId"]]["args"] += event["delta"]
        elif event["type"] == "TOOL_CALL_RESULT":
            calls[event["toolCallId"]]["result"] = event["content"]
    return "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT"), list(calls.values())


def top_level_imports(project: Path) -> set[str]:
    names: set[str] = set()
    for source in project.glob("*.py"):
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names - {"__future__"}


def test_the_frameworks_are_read_from_the_launcher():
    """A guard on the guard: an emptied regex match would parametrize nothing and pass."""
    assert set(FRAMEWORKS) == set(MODEL_SETTINGS) == set(SDK_MODULE)


@pytest.mark.parametrize("framework", sorted(FRAMEWORKS))
def test_a_scaffolded_project_names_only_ragbits_its_adapter_and_its_sdk(framework, tmp_path):
    project = render("my-agent", framework, tmp_path / "my-agent")
    _, slug = FRAMEWORKS[framework]

    dependencies = tomllib.loads((project / "pyproject.toml").read_text())["project"]["dependencies"]
    assert dependencies == ["rb2", f"rb2-adapters-{slug}"]

    allowed = set(sys.stdlib_module_names) | {
        "rb2",
        f"ragbits_adapters_{slug}",
        SDK_MODULE[framework],
        "agent",  # the project's own modules
        "config",
        "demo",
        "extensions",
        "dotenv",  # python-dotenv, pydantic and uvicorn are `rb2` dependencies
        "pydantic",
        "uvicorn",
    }
    assert top_level_imports(project) <= allowed, top_level_imports(project) - allowed


@pytest.mark.parametrize("framework", sorted(FRAMEWORKS))
def test_a_scaffolded_project_boots_with_no_optional_extension_and_no_model_key(framework, tmp_path):
    project = render("my-agent", framework, tmp_path / "my-agent")

    result = boot(project, tmp_path)

    assert result["health"] == 200
    assert result["index"] == 200, "the web channel serves the host app it was handed"
    config = result["config"]
    # web is the channel the project adds; app_config serves the project's config.py.
    assert set(config["features"]) == {"web", "app_config"}, "an optional extension stayed on"
    assert config["authentication"]["enabled"] is False
    ui = config["ui"]
    assert ui["welcome"]["title"] == "my-agent is up"
    assert len(ui["conversation_starters"]) == 3
    assert ui["logo_url"] is None and ui["plugins"] == []


@pytest.mark.parametrize("framework", sorted(FRAMEWORKS))
def test_the_console_lists_the_scaffolded_app_config(framework, tmp_path):
    """config.py is served to the console: every value with its default, the limits bound to ragbits's
    own settings, and the secrets reported only as set or not."""
    from launcher_credential import Launcher

    project = render("my-agent", framework, tmp_path / "my-agent")
    launcher = Launcher()
    probe = "CONSOLE /api/console/config"

    result = boot(
        project,
        tmp_path,
        probe,
        RAGBITS_LAUNCHER_PUBLIC_KEY=launcher.public_key,
        RAGBITS_INSTANCE_ID=launcher.instance,
        PROBE_HEADERS=json.dumps(launcher.headers("config-read")),
    )

    status, listed = result[probe]
    assert status == 200
    assert [group["name"] for group in listed["groups"]] == ["welcome", "limits", "server", "secrets"]
    fields = {field["name"]: field for field in listed["fields"]}
    model_env, model_default = MODEL_SETTINGS[framework]
    assert (fields["model"]["env"], fields["model"]["value"]) == (model_env, model_default)
    assert fields["welcome.title"]["value"] == "my-agent is up"
    assert (
        fields["limits.turns_per_hour"]["editable"]
        and fields["limits.turns_per_hour"]["env"] == "RAGBITS_TURNS_PER_HOUR"
    )
    assert fields["house_style"]["editable"] is (framework != "claude_agent")
    assert fields["secrets.openai_api_key"]["secret"] and fields["secrets.openai_api_key"]["set"] is False


def test_the_app_configs_limits_are_ragbitss_own_defaults():
    """config.py restates ragbits's limits so a project sees and edits them in one place; a default
    changed in ragbits and not here would quietly change a scaffolded project's limit."""
    from rb2.core import config as core_config

    source = (TEMPLATES / "config.py.tmpl").read_text()
    expected = {
        "RAGBITS_TURNS_PER_HOUR": core_config.DEFAULT_TURNS_PER_HOUR,
        "RAGBITS_SHARE_ACTIONS_PER_HOUR": core_config.DEFAULT_SHARE_ACTIONS_PER_HOUR,
        "RAGBITS_SHARE_LOOKUPS_PER_HOUR": core_config.DEFAULT_SHARE_LOOKUPS_PER_HOUR,
        "RAGBITS_PENDING_SHARE_TTL_DAYS": core_config.DEFAULT_PENDING_SHARE_TTL_DAYS,
        "RAGBITS_MAX_REQUEST_BYTES": core_config.DEFAULT_MAX_REQUEST_BYTES,
        "RAGBITS_SSE_HEARTBEAT_S": core_config.DEFAULT_SSE_HEARTBEAT_S,
    }
    bound = {
        env: eval(default, {})  # noqa: S307 — a literal from our own template
        for env, default in re.findall(r'rb2\.Env\("(RAGBITS_[A-Z_]+)"\)[^\]]*\]\s*=\s*([^\n]+)', source)
        if env != "RAGBITS_FRONTEND_DIST"
    }
    assert bound == expected


@pytest.mark.parametrize("name", ["my-agent", "3d-search", "class", "app", "agent"])
def test_the_model_is_chosen_in_the_environment(tmp_path, name):
    """`PYDANTIC_AI_MODEL` selects the model with no code change: Pydantic AI's offline `test`
    model answers a real turn through the scaffolded server."""
    project = render(name, "pydantic_ai", tmp_path / name)

    result = boot(project, tmp_path, "TURN", PYDANTIC_AI_MODEL="test")

    status, stream = result["turn"]
    assert status == 200
    assert "RUN_FINISHED" in stream and "RUN_ERROR" not in stream


def test_the_offline_demo_says_what_it_is_and_shows_a_tool_call(tmp_path):
    """The first reply of a newcomer with no API key: readable, labelled a demo, streamed in pieces, and
    with a tool card when asked about an order."""
    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent")
    order, unknown = "TURN Where is order A-1042?", "TURN Where is order B-7000?"

    result = boot(project, tmp_path, "TURN", order, unknown, PYDANTIC_AI_MODEL="test")

    text, calls = reply(result["TURN"])
    assert "Demo reply" in text and "No model is connected" in text and "OPENAI_API_KEY" in text
    assert calls == []
    assert result["TURN"][1].count("TEXT_MESSAGE_CONTENT") > 10, "streamed, not sent whole"

    text, calls = reply(result[order])
    assert [(c["name"], json.loads(c["args"])) for c in calls] == [("sample_order_status", {"order_id": "A-1042"})]
    assert "Demo reply" in text and calls[0]["result"] in text and "shipped" in text

    text, calls = reply(result[unknown])
    assert len(calls) == 1 and "no such order" in text


def test_the_demo_stays_out_of_an_agent_with_a_real_model(tmp_path):
    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent")
    probe = "import agent; print(agent.agent.model, list(agent.agent._function_toolset.tools))"
    clean = {k: v for k, v in os.environ.items() if k != "PYDANTIC_AI_MODEL"}
    done = subprocess.run(
        [sys.executable, "-c", probe], cwd=project, env=clean, capture_output=True, text=True, timeout=60
    )
    assert done.stdout.strip() == "openai:gpt-4o-mini []", done.stderr[-2000:]


def test_the_branded_example_differs_from_the_scaffold_only_in_configuration(tmp_path):
    """The example is the `pydantic_ai` scaffold plus configuration — it imports nothing the
    scaffold does not, so what it shows is reachable from any generated project."""
    scaffold = render("branded-starter", "pydantic_ai", tmp_path / "scaffold")
    assert top_level_imports(EXAMPLE) <= top_level_imports(scaffold) | {"pathlib"}
    assert not list(EXAMPLE.rglob("*.tsx")) and not list(EXAMPLE.rglob("package.json")), "no forked frontend"


def test_the_branded_example_publishes_its_brand_to_the_shared_ui(tmp_path):
    result = boot(EXAMPLE, tmp_path, "/brand/logo.svg", "/api/themes/acme.css", "TURN", PYDANTIC_AI_MODEL="test")

    ui = result["config"]["ui"]
    assert ui["title"] == "Acme Helpdesk"
    assert ui["logo_url"] == "brand/logo.svg"
    status, content_type = result["/brand/logo.svg"]
    assert status == 200 and content_type.startswith("image/svg+xml"), "the logo URL resolves on the agent"
    status, content_type = result["/api/themes/acme.css"]
    assert status == 200 and content_type.startswith("text/css"), "the theme's stylesheet is served"
    assert ui["themes"]["available"] == ["acme-dark", "acme", "acme-system", "deepsense"]
    assert ui["themes"]["default"] == "acme-dark"
    assert ui["themes"]["custom"]["acme"] == {
        "label": "Acme",
        "extends": "deepsense",
        "dark": True,
        "stylesheet": "api/themes/acme.css",
    }
    assert ui["welcome"]["title"] == "How can we help?"
    assert ui["conversation_starters"][0] == "How do I reset my password?"
    # Every resolved extension announces itself, the channel, the theme and the app config included.
    assert set(result["config"]["features"]) == {"web", "acme", "app_config"}
    status, stream = result["turn"]
    assert status == 200 and "RUN_FINISHED" in stream
