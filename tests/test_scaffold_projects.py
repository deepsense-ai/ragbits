"""What `ragbits init` generates, built and booted — and the branded example made from it.

The launcher's own tests (`launcher/ragbits/src/scaffold.rs`) prove the templates *render*; nothing
proved a rendered project *runs*. That gap shipped a Claude template importing a helper that had
moved, so every scaffolded Claude project died on its first import. Here each framework's project
is rendered from the same embedded templates into a scratch directory and served in a fresh
interpreter, the way `uv run server.py` would, with:

- every optional extension switched off (``RAGBITS_DISABLE_EXTENSIONS`` naming all installed ones),
  since a project generated with nothing but ``ragbits`` and its adapter has none of them;
- no model credential in the environment, since a fresh project has none until `.env` is filled.

A project may start from recipes (`recipes/README.md`), alone and together. Those are added here by the
rules `launcher/ragbits/src/recipes.rs` follows, and every selection is served the same way.

`examples/branded_starter` is the same template after branding through configuration alone, so it
is booted by the same driver and checked for what the shared chat UI will render.
"""

from __future__ import annotations

import ast
import base64
import itertools
import json
import os
import re
import shutil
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


#: Each recipe's manifest by its id, in list order.
RECIPES = dict(
    sorted(
        ((path.parent.name, tomllib.loads(path.read_text())) for path in REPO_ROOT.glob("recipes/*/recipe.toml")),
        key=lambda recipe: recipe[1]["order"],
    )
)
#: Those `ragbits init` offers. The others need edits it cannot make, and are only pages.
OFFERED = [recipe for recipe, manifest in RECIPES.items() if manifest.get("init", True)]
RECIPE_VARIABLES = {variable["name"]: variable for m in RECIPES.values() for variable in m.get("env", [])}


def _marked(text: str, with_recipes: bool) -> str:
    """`recipes::resolve_markers`: the template lines meant for this project, without their markers."""
    keep, drop = "  # ragbits:recipes", "  # ragbits:no-recipes"
    if not with_recipes:
        keep, drop = drop, keep
    return "".join(line.replace(keep, "") for line in text.splitlines(True) if not line.rstrip("\n").endswith(drop))


def _recipe_files(recipe: str) -> dict[str, Path]:
    """What a recipe adds to `recipes/`, by its path there."""
    root = REPO_ROOT / "recipes" / recipe
    found = [path for path in root.rglob("*") if path.is_file() and "__pycache__" not in path.parts]
    return {
        path.relative_to(root).as_posix(): path
        for path in found
        if path.name not in ("recipe.toml", "page.md") and not path.name.startswith(".")
    }


def _add_recipes(project: Path, picked: list[str]) -> None:
    """The files and the manifest values, as `recipes::files` and `recipes::config` add them."""
    manifests = [RECIPES[recipe] for recipe in RECIPES if recipe in picked]
    copied = {"__init__.py": TEMPLATES / "recipes/__init__.py.tmpl"}
    for recipe in picked:
        copied |= _recipe_files(recipe)
    for name, source in copied.items():
        (project / "recipes" / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, project / "recipes" / name)

    extensions = [f"rb2-{extension.replace('_', '-')}" for m in manifests for extension in m["extensions"]]
    added = dict.fromkeys(extensions + [dependency for m in manifests for dependency in m["dependencies"]])
    pyproject = (project / "pyproject.toml").read_text()
    adapter = re.search(r'    "rb2-adapters-[^"]*",\n', pyproject)[0]
    lines = "".join(f"    {json.dumps(dependency)},\n" for dependency in added)
    (project / "pyproject.toml").write_text(pyproject.replace(adapter, adapter + lines, 1))

    welcome = manifests[0]["welcome"]
    if len(manifests) > 1:
        turns = itertools.zip_longest(*(m["welcome"]["conversation_starters"] for m in manifests))
        welcome = {
            "title": "What can I help with?",
            "message": " ".join(m["welcome"]["message"] for m in manifests),
            "conversation_starters": [starter for turn in turns for starter in turn if starter][:4],
        }
    starters = "".join(f"        {json.dumps(s, ensure_ascii=False)},\n" for s in welcome["conversation_starters"])
    config = (project / "config.py").read_text()
    for field, value in {
        "title: str": json.dumps(welcome["title"], ensure_ascii=False),
        "message: str": json.dumps(welcome["message"], ensure_ascii=False),
        "conversation_starters: list[str]": f"[\n{starters}    ]",
    }.items():
        start = config.index(f"    {field} = ") + len(f"    {field} = ")
        config = config[:start] + value + config[config.index('\n    """', start) :]
    for variable in {v["name"]: v for m in manifests for v in m.get("env", [])}.values():
        mark = ", rb2.Secret()" if variable["secret"] else ""
        field = (
            f"""    {variable["name"].lower()}: Annotated[str | None, rb2.Env("{variable["name"]}"){mark}] = None\n"""
        )
        field += f'    """{variable["description"]}"""\n'
        anchor, added = "    welcome: Welcome\n", f"{field}\n"
        if variable["secret"]:
            anchor, added = "\n\nclass Config(", f"\n{field}"
        config = config.replace(anchor, added + anchor, 1)
    (project / "config.py").write_text(config)


def render(name: str, framework: str, target: Path, recipes: list[str] | None = None) -> Path:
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
        text = _marked(source.read_text(), bool(recipes))
        for placeholder in set(re.findall(r"\{\{(\w+)\}\}", text)):
            assert placeholder in values, f"{source.name} uses {{{{{placeholder}}}}}, which this test does not render"
            text = text.replace(f"{{{{{placeholder}}}}}", values[placeholder])
        (target / rendered_name).parent.mkdir(parents=True, exist_ok=True)
        (target / rendered_name).write_text(text)
    if recipes:
        _add_recipes(target, recipes)
    return target


# Run in a fresh interpreter from the project's own directory: `server` and `agent` are top-level
# modules there, as under `uv run server.py`, and must not collide with the suite's own imports.
_DRIVER = r"""
import json, os, socket, sys
from rb2.core.extension import discover_extensions
keep = os.environ.get("KEEP_EXTENSIONS", "").split(",")
os.environ["RAGBITS_DISABLE_EXTENSIONS"] = ",".join(sorted(set(discover_extensions()) - set(keep)))

connect = socket.socket.connect
def refuse(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        raise RuntimeError(f"the offline test refuses a connection to {address}")
    return connect(self, address)
socket.socket.connect = refuse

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
        elif path.startswith(("TURN", "PDF ")):
            kind, _, text = path.partition(" ")
            text = content = text or "hello"
            if kind == "PDF":
                source = {"type": "data", "value": os.environ["PROBE_PDF"], "mimeType": "application/pdf"}
                content = [{"type": "text", "text": text}, {"type": "document", "source": source}]
            body = {
                "threadId": path, "runId": path, "tools": [], "context": [], "state": None,
                "messages": [{"id": text, "role": "user", "content": content}], "forwardedProps": {},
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
    bundled = sorted({name for name in env.get("KEEP_EXTENSIONS", "").split(",") if name})
    (dist / "ragbits-ui.json").write_text(json.dumps({"plugins": bundled}))
    clean = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY") and not k.startswith("RAGBITS_")}
    for variable in RECIPE_VARIABLES:
        clean.pop(variable, None)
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
    return {name for source in project.glob("*.py") for name in _imports(source)}


def _imports(source: Path) -> set[str]:
    names: set[str] = set()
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


def _selections() -> list:
    """For every framework: each recipe that supports it, each pair, and all of them."""
    cases = []
    for framework in sorted(FRAMEWORKS):
        offered = [recipe for recipe in OFFERED if framework in RECIPES[recipe]["frameworks"]]
        sizes = sorted({1, 2, len(offered)})
        picks = [list(pick) for size in sizes for pick in itertools.combinations(offered, size)]
        cases += [pytest.param(framework, pick, id=f"{framework}-{'+'.join(pick)}") for pick in picks]
    return cases


def _run(project: Path, code: str, **env: str) -> dict:
    """What `code` prints as JSON on its last line, run in the project with no credential."""
    clean = {
        k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_MODEL")) and k not in RECIPE_VARIABLES
    }
    clean["RAGBITS_DB_PATH"] = str(project.parent / "probe.redb")
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=project, env=clean | env, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return json.loads(done.stdout.splitlines()[-1])


_AGENT_PROBE = """
import asyncio, inspect, json, os
os.environ.setdefault("RAGBITS_AUTH_DISABLED", "1")
import recipes

class Recorder:
    configured = []
    def configure(self, extensions): self.configured += [extension.id for extension in extensions]
    def __getattr__(self, name): return lambda *args, **kwargs: self

try:
    import agent
except ModuleNotFoundError:
    import server
    text, tools = server.adapter.system_prompt, [tool.name for tool in server.adapter.tools]
else:
    if hasattr(agent, "build_agent"):
        built = agent.build_agent()
        text, tools = built.instructions, [tool.name for tool in built.tools]
    else:
        text, tools = agent.INSTRUCTIONS, list(agent.agent._function_toolset.tools)
for tool in recipes.tools():  # a value no real caller would send: a tool answers, it does not raise
    made_up = {"int": 0, "float": 0.0, "bool": False}
    answer = tool(**{name: made_up.get(p.annotation, "a") for name, p in inspect.signature(tool).parameters.items()})
    assert asyncio.run(answer) if inspect.iscoroutine(answer) else answer
recorder = Recorder()
recipes.setup(recorder)
print(json.dumps({
    "missing": [m.__name__ for m in recipes.MODULES if getattr(m, "INSTRUCTIONS", "") not in text],
    "modules": [m.__name__ for m in recipes.MODULES],
    "expected": [tool.__name__ for tool in recipes.tools()], "tools": tools, "configured": recorder.configured,
}))
"""


def _edit_server(project: Path, recipe: str, framework: str) -> None:
    """Make the edit the recipe's page tells people to make, as the page writes it."""
    page = (REPO_ROOT / "recipes" / recipe / "page.md").read_text()
    under = page.split(f"### {FRAMEWORKS[framework][0]}", 1)[1]
    diff = re.search(r'^```diff title="server.py"\n(.*?)^```$', under, re.M | re.S)[1].replace("my-agent", project.name)
    server = (project / "server.py").read_text()
    for hunk in diff.split("@@\n"):
        before = "".join(line[1:] for line in hunk.splitlines(True) if line[0] in " -")
        after = "".join(line[1:] for line in hunk.splitlines(True) if line[0] in " +")
        assert server.count(before) == 1, f"server.py does not hold what the page changes:\n{before}"
        server = server.replace(before, after)
    (project / "server.py").write_text(server)


def test_the_recipes_are_found():
    """A guard on the guard: with no manifest found, the tests below would have no case."""
    assert {"chat-with-pdfs", "help-centre"} <= set(RECIPES)


@pytest.mark.parametrize("framework", sorted(FRAMEWORKS))
def test_without_recipes_a_project_has_no_trace_of_them(framework, tmp_path):
    project = render("my-agent", framework, tmp_path / "my-agent")
    for path in project.rglob("*"):
        assert "recipe" not in path.name
        assert path.is_dir() or "recipe" not in path.read_text().replace(str(REPO_ROOT), "").lower(), path


@pytest.mark.parametrize(("framework", "picked"), _selections())
def test_a_project_with_recipes_boots_offline_with_all_they_add(framework, picked, tmp_path):
    project = render("my-agent", framework, tmp_path / "my-agent", picked)
    manifests = [RECIPES[recipe] for recipe in picked]
    offline = {v["name"]: v["offline"] for m in manifests for v in m.get("env", []) if "offline" in v}
    starter = f"TURN {manifests[0]['welcome']['conversation_starters'][0]}"
    pydantic = framework == "pydantic_ai"
    if pydantic:
        offline["PYDANTIC_AI_MODEL"] = "test"

    probed = _run(project, _AGENT_PROBE, **offline)
    assert probed["modules"] == sorted(f"recipes.{recipe.replace('-', '_')}" for recipe in picked)
    assert probed["missing"] == [], "their instructions reach the agent"
    assert set(probed["expected"]) <= set(probed["tools"])
    assert len(probed["configured"]) == len(set(probed["configured"])), "two recipes configure one extension"
    offered = {fid for fid, _, _ in _rust_table("EXTENSIONS")}
    assert not offered & set(probed["configured"]), "a recipe configures an extension that has a file"

    keep = ",".join(extension for m in manifests for extension in m["extensions"])
    result = boot(project, tmp_path, *([starter] if pydantic else []), KEEP_EXTENSIONS=keep, **offline)
    assert result["health"] == 200
    ui = result["config"]["ui"]
    firsts = [m["welcome"]["conversation_starters"][0] for m in manifests][:4]
    assert ui["conversation_starters"][: len(firsts)] == firsts
    assert ui["welcome"]["title"] == (manifests[0]["welcome"]["title"] if len(picked) == 1 else "What can I help with?")
    if pydantic:
        text, _ = reply(result[starter])
        assert "Demo reply" in text and "RUN_ERROR" not in result[starter][1]


@pytest.mark.parametrize("picked", [["help-centre"], ["chat-with-pdfs", "help-centre"]], ids="+".join)
def test_offline_a_help_centre_question_searches_the_faq(picked, tmp_path):
    """The search is real although the model is not: the card and the reply show what it found."""
    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent", picked)
    returns, unknown = "TURN How long do I have to return something?", "TURN Do you have a shop in Oslo?"

    result = boot(project, tmp_path, returns, unknown, PYDANTIC_AI_MODEL="test")

    text, calls = reply(result[returns])
    assert [(c["name"], json.loads(c["args"])) for c in calls] == [
        ("search_help_centre", {"query": returns.removeprefix("TURN ")})
    ]
    # From the project's own file: rewording an entry must not stop a recipe from being published.
    faq = (project / "recipes/help_centre_data/faq.md").read_text(encoding="utf-8")
    found = faq.partition("\n## Returns\n")[2].strip().splitlines()[0]
    assert found and found in calls[0]["result"]
    assert "Demo reply" in text and found in text and "No model is connected" in text
    text, _ = reply(result[unknown])
    assert "Demo reply" in text and "Nothing matches" in text


@pytest.mark.parametrize("picked", [["chat-with-pdfs"], ["chat-with-pdfs", "help-centre"]], ids="+".join)
def test_offline_an_attached_pdf_arrives_and_is_not_said_to_be_read(picked, tmp_path):
    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent", picked)
    question = "Summarise the attached PDF in five bullet points."
    pdf = b"%PDF-1.4 a few bytes"

    result = boot(
        project,
        tmp_path,
        f"PDF {question}",
        f"TURN {question}",
        PYDANTIC_AI_MODEL="test",
        PROBE_PDF=base64.b64encode(pdf).decode(),
    )

    limits = result["config"]["ui"]["upload_limits"]
    assert limits["allowed_mime_types"] == ["application/pdf"] and limits["max_count"] == 5
    text, calls = reply(result[f"PDF {question}"])
    assert calls == []
    assert "Demo reply" in text and f"application/pdf, {len(pdf)} bytes" in text and "no model read it" in text
    text, calls = reply(result[f"TURN {question}"])
    assert calls == [] and "No file is attached" in text


def test_the_mcp_recipe_calls_only_the_tools_it_may(tmp_path):
    """Against a real MCP server on this machine: its tools, the allow list, a failing tool, a server that is gone."""
    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent", ["connect-mcp-server"])
    probe = """
import asyncio, json, os, socket, threading, time
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

server = FastMCP("shop")
@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def stock(item: str) -> str:
    return f"7 of {item}"
@server.tool()
def order(item: str) -> str:
    return f"ordered {item}"
@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def broken() -> str:
    raise ValueError("out of order")
with socket.socket() as free:
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
running = uvicorn.Server(uvicorn.Config(server.streamable_http_app(), port=port, log_level="error"))
serving = threading.Thread(target=running.run, daemon=True)
serving.start()
while not running.started:
    time.sleep(0.05)
if "MCP_SERVER_URL" not in os.environ:
    os.environ["MCP_SERVER_URL"] = f"http://127.0.0.1:{port}/mcp"

from recipes.connect_mcp_server import call_mcp_tool, list_mcp_tools
async def main():
    print(json.dumps({
        "listed": await list_mcp_tools(),
        "stock": await call_mcp_tool("stock", '{"item": "lamps"}'),
        "order": await call_mcp_tool("order", '{"item": "lamps"}'),
        "broken": await call_mcp_tool("broken", "{}"),
        "bad": await call_mcp_tool("stock", "lamps"),
    }))
asyncio.run(main())
# Python can crash on its way out while another thread still serves.
running.should_exit = True
serving.join(timeout=5)
"""
    out = _run(project, probe)
    assert {tool["name"] for tool in out["listed"]["tools"]} == {"stock", "broken"}, "read-only tools by default"
    assert out["listed"]["tools"][0]["input_schema"]["required"] == ["item"]
    assert out["stock"] == {"result": "7 of lamps"}
    assert "not allowed" in out["order"]["error"]
    assert "out of order" in out["broken"]["error"] and "JSON object" in out["bad"]["error"]

    out = _run(project, probe, MCP_ALLOWED_TOOLS="order")
    assert [tool["name"] for tool in out["listed"]["tools"]] == ["order"]
    assert out["order"] == {"result": "ordered lamps"} and "not allowed" in out["stock"]["error"]

    assert "ConnectError" in _run(project, probe, MCP_SERVER_URL="http://127.0.0.1:1/mcp")["listed"]["error"]
    assert "MCP_SERVER_URL" in _run(project, probe, MCP_SERVER_URL="")["listed"]["error"]


def test_the_document_search_finds_by_vector_and_refuses_what_is_far(tmp_path):
    """The whole path with the embedding call replaced: index at the start, search, cut-off, edit, re-index."""
    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent", ["search-docs"])
    probe = """
import asyncio, json, os
os.environ["RAGBITS_AUTH_DISABLED"] = "1"
import rb2
from recipes import search_docs as recipe

calls = []
async def embed(self, texts):  # one direction for each subject, and one for everything else
    calls.append(len(texts))
    subjects = [("home",), ("abroad", "another country"), ("laptop", "equipment")]
    found = [[float(any(w in t.lower() for w in words)) for words in subjects] for t in texts]
    return [[*f, float(not any(f)), *[0.0] * (recipe.DIMENSIONS - 4)] for f in found]
recipe.OpenAIEmbeddings.embed_documents = embed

import server
from fastapi.testclient import TestClient
with TestClient(server.app.fastapi()) as client:
    ask = lambda text: client.portal.call(recipe.search_docs, text)
    out = {"desk": ask("Who pays for my home desk?"), "indexed": sum(calls)}
    # Sick leave shares the last direction, so take the passage away from the question instead.
    recipe.MIN_SCORE = 1.1
    out["far"] = ask("Who pays for my home desk?")
    recipe.INDEX = "docs-edited"
    recipe.MIN_SCORE = 0.3
    out["edited"] = ask("Who pays for my home desk?")
    out["indexes"] = [i.id for i in client.portal.call(recipe._store.indexes, rb2.config.default_tenant())]
print(json.dumps(out))
"""
    out = _run(project, probe, OPENAI_API_KEY="not-a-key")
    assert [p["source"] for p in out["desk"]["passages"]] == ["handbook.md, Home office"]
    assert "400 EUR" in out["desk"]["passages"][0]["text"]
    assert out["indexed"] == 5, "four passages once, and the question"
    assert out["far"] == {"passages": [], "note": "Nothing in the documents is close to this question."}
    assert out["edited"] == out["desk"] and out["indexes"] == ["docs-edited"], "the outdated index is deleted"


def test_the_memory_recipe_carries_a_request_into_the_next_conversation(tmp_path):
    from cryptography.fernet import Fernet

    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent", ["remember-people"])
    probe = """
import asyncio, json, os
os.environ["RAGBITS_AUTH_DISABLED"] = "1"
from pydantic_ai.models.function import FunctionModel
import agent, server
from rb2.testing import TestClient

seen = []
async def stream(messages, info):
    seen.append(str(messages) + str(info.instructions))
    yield "ok"
agent.agent.model = FunctionModel(stream_function=stream)

async def main():
    async with TestClient(server.app, user_id="maya", database="m.redb") as maya:
        first = (await maya.send("Remember that I prefer bullet points.")).raise_for_error()
        (await maya.send("Hello")).raise_for_error()
    async with TestClient(server.app, user_id="tom", database="m.redb") as tom:
        (await tom.send("Hello")).raise_for_error()
    print(json.dumps({"saved": len(first.custom("memory.saved")), "seen": ["prefer bullet points" in s for s in seen]}))
asyncio.run(main())
"""
    out = _run(project, probe, RAGBITS_MEMORY_KEY=Fernet.generate_key().decode())
    assert out == {"saved": 1, "seen": [True, True, False]}, "in Maya's next conversation, and not in Tom's"


def test_the_cost_recipe_prices_each_answer_and_warns_above_the_limit(tmp_path):
    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent", ["track-answer-cost"])
    probe = """
import asyncio, json, logging
from datetime import datetime, timezone
from types import SimpleNamespace
from recipes import track_answer_cost as recipe

lines = []
handler = logging.Handler()
handler.emit = lambda record: lines.append([record.levelname, record.getMessage()])
recipe.logger.addHandler(handler)
recipe.logger.setLevel("INFO")
call = {"provider": "openai", "model": "gpt-4o-mini", "input_tokens": 1_000_000, "output_tokens": 0,
        "at": datetime.now(timezone.utc)}
async def answer(limit, calls):
    ctx = SimpleNamespace(conversation_id="c1", llm_calls=calls)
    await recipe.CostHooks(limit).after_commit(ctx, 0, None)
asyncio.run(answer(None, [call]))
asyncio.run(answer(0.01, [call, call]))
asyncio.run(answer(0.01, [call, {**call, "model": "nobody-knows"}]))
print(json.dumps(lines))
"""
    plain, dear, unpriced = _run(project, probe)
    assert plain[0] == "INFO" and "$0.1500 for 1 model calls (gpt-4o-mini)" in plain[1]
    assert dear[0] == "WARNING" and "$0.3000" in dear[1] and "conversation c1, turn 0" in dear[1]
    assert unpriced[0] == "INFO" and "unpriced" in unpriced[1], "never a sum that leaves a call out"

    result = boot(project, tmp_path, "TURN", KEEP_EXTENSIONS="analytics", PYDANTIC_AI_MODEL="test")
    assert "analytics" in result["config"]["features"]


_ANSWER_LIKE_A_MODEL = """
import agent
from pydantic_ai.models.function import FunctionModel
async def stream(messages, info):
    asked = str(messages[-1].parts[-1].content)
    seen.append(str(messages) + str(info.instructions))
    yield answers(asked)
seen = []
agent.agent.model = FunctionModel(stream_function=stream)
"""


def test_the_evaluation_recipe_plays_its_scenarios_against_the_projects_own_agent(tmp_path):
    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent", ["evaluate-agent"])
    probe = (
        """
import asyncio, json, os
os.environ["RAGBITS_AUTH_DISABLED"] = "1"
answers = lambda asked: "Warsaw." if "capital" in asked else "The Vistula."
"""
        + _ANSWER_LIKE_A_MODEL
        + """
import server
from recipes import evaluate_agent as recipe
from rb2.evaluations import Conversation, Message
judge, words = recipe.METRICS
talk = Conversation("t", "c", (Message("user", "Hi there you"), Message("assistant", "One two"),
                               Message("assistant", "One two three four")), ())
out = {"passed": asyncio.run(recipe.play_scenarios(server.app)), "memory": "capital" in seen[-1]}
answers = lambda asked: "I cannot say."
out["wrong"] = asyncio.run(recipe.play_scenarios(server.app))
out["judge"] = [judge.id, judge.judge.describe()["ready"]]
out["words"] = [asyncio.run(words.measure(talk)), asyncio.run(words.measure(Conversation("t", "c", (), ())))]

# In the server the target runs in the background, on a database of its own.
from fastapi.testclient import TestClient
from rb2.simulations import RunRequest, TargetRequest
answers = lambda asked: "Warsaw."
recipe._client = None
with TestClient(server.app.fastapi()) as client:
    for _ in range(100):  # until the background task has opened it
        if recipe._client is not None and recipe._client._runtime is not None:
            break
        client.portal.call(asyncio.sleep, 0.05)
    ask = TargetRequest(run_id="r", conversation_id="simulated-1", turn_index=0, message="Hi", history=())
    out["served"] = client.portal.call(recipe._ask_this_agent, ask).text
    out["recorded"] = client.get("/api/conversations/replay?conversation_id=simulated-1").status_code
print(json.dumps(out))
"""
    )
    out = _run(project, probe)
    assert out["passed"] is True and out["memory"] is True, "one conversation, with the agent's memory"
    assert out["wrong"] is False
    assert out["judge"] == ["llm_judge.helpful", False] and out["words"] == [3.0, 0.0]
    assert out["served"] == "Warsaw." and out["recorded"] == 404, "a rehearsal is no real conversation"
    result = boot(project, tmp_path, KEEP_EXTENSIONS="analytics,evaluations,feedback,simulations")
    assert {"analytics", "evaluations", "simulations"} <= set(result["config"]["features"])


def test_the_private_recipe_stores_nothing_readable(tmp_path):
    """Down to the bytes of the database file, and with the console asking as an administrator would."""
    from cryptography.fernet import Fernet

    project = render("my-agent", "pydantic_ai", tmp_path / "my-agent", ["private-chats"])
    probe = (
        """
import asyncio, json, os, pathlib
os.environ["RAGBITS_AUTH_DISABLED"] = "1"
os.environ["PYDANTIC_AI_MODEL"] = "test"
answers = lambda asked: "Written to maya@example.com about the zebra."
"""
        + _ANSWER_LIKE_A_MODEL.replace("yield answers(asked)", "yield 'Sent to maya@exa'; yield 'mple.com, zebra.'")
        + """
import server
from fastapi.testclient import TestClient
from recipes import private_chats as recipe
text = "I am maya@example.com, +48 601 234 567, card 4111 1111 1111 1111. My zebra is ill."
def talk(built):
    with TestClient(built) as client:
        body = {"threadId": "t1", "runId": "r1", "tools": [], "context": [], "state": None, "forwardedProps": {},
                "messages": [{"id": "m1", "role": "user", "content": text}]}
        live = client.post("/agui", json=body).text
        return live, client.get("/api/conversations/replay?conversation_id=t1").text
live, stored = talk(recipe.build(server.app))
raw = b"".join(path.read_bytes() for path in pathlib.Path(".ragbits").rglob("*") if path.is_file())
out = {"finished": "RUN_FINISHED" in live, "live": "maya@exa" in live, "stored": stored,
       "raw": [word in raw for word in (b"zebra", b"maya")], "size": len(raw),
       "withheld": server.app.conversations_withheld()}
print(json.dumps(out))
"""
    )
    out = _run(project, probe, CHATS_KEY=Fernet.generate_key().decode())
    assert out["finished"] and out["live"], "the person still sees their own words as they stream"
    assert "zebra" in out["stored"] and "[email]" in out["stored"], "readable by its owner, and masked"
    assert "[phone]" in out["stored"] and "[card]" in out["stored"]
    assert not re.search(r"maya@|601 234|4111", out["stored"]), out["stored"]
    assert out["raw"] == [False, False] and out["size"] > 1000
    assert out["withheld"]

    refused = """
import json, os
os.environ["RAGBITS_AUTH_DISABLED"] = "1"
import server
from fastapi.testclient import TestClient
from recipes import private_chats as recipe
try:
    with TestClient(recipe.build(server.app)) as client:
        print(json.dumps(client.get("/api/conversations/replay?conversation_id=t1").text))
except (Exception, SystemExit) as error:
    print(json.dumps(str(error)))
"""
    assert "not written with this CHATS_KEY" in _run(project, refused, CHATS_KEY=Fernet.generate_key().decode())
    assert "CHATS_KEY is not set" in _run(project, refused)


@pytest.mark.parametrize("framework", RECIPES["choose-model"]["frameworks"])
def test_the_model_recipe_answers_each_turn_on_the_chosen_model(framework, tmp_path):
    project = render("my-agent", framework, tmp_path / "my-agent", ["choose-model"])
    _edit_server(project, "choose-model", framework)
    probe = """
import json, os
os.environ["RAGBITS_AUTH_DISABLED"] = "1"
import server
from fastapi.testclient import TestClient
from recipes.choose_model import MODELS, Choices, with_choice
assert set(MODELS) == set(Choices.model_json_schema()["properties"]["model"]["enum"])
MODELS["Fast"] = "openai:gpt-4.1-nano" if os.path.exists("demo.py") else "gpt-4.1-nano"
native = server.app.agents()["my-agent"]
build = server.chosen_agent
name = lambda agent: getattr(agent.model, "model_name", agent.model)
with TestClient(server.app.fastapi()) as client:
    form = client.get("/api/config").json()["features"]["settings"]
    saved = client.put("/api/settings", json={"values": {"model": "Fast"}}).status_code
    refused = client.put("/api/settings", json={"values": {"model": "gpt-99"}}).status_code
print(json.dumps({"names": [name(build({"model": c})) for c in ("Fast", "Standard", "gone")] + [name(build({}))],
                  "tools": hasattr(build({"model": "Fast"}), "instructions"), "form": "Thorough" in json.dumps(form),
                  "saved": [saved, refused]}))
"""
    out = _run(project, probe, OPENAI_API_KEY="not-a-key")
    default = MODEL_SETTINGS[framework][1]
    assert out["names"][0].endswith("gpt-4.1-nano")
    assert {name.split(":")[-1] for name in out["names"][1:]} == {default.split(":")[-1]}, (
        "the shared agent is unchanged"
    )
    assert out["tools"] and out["form"] and out["saved"][0] == 200 and out["saved"][1] == 422


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_the_sign_in_recipe_closes_the_chat_and_names_the_admins(framework, tmp_path):
    project = render("my-agent", framework, tmp_path / "my-agent", ["add-sign-in"])
    probe = """
import json
from types import SimpleNamespace
import server
from fastapi.testclient import TestClient
from recipes.add_sign_in import console_role
who = lambda email: console_role(SimpleNamespace(email=email))
with TestClient(server.app.fastapi()) as client:
    body = {"threadId": "t", "runId": "r", "tools": [], "context": [], "state": None, "forwardedProps": {},
            "messages": [{"id": "m", "role": "user", "content": "hi"}]}
    print(json.dumps({"chat": client.post("/agui", json=body).status_code,
                      "roles": [who("Ada@acme.example"), who("tom@acme.example"), who(None)]}))
"""
    out = _run(project, probe, CONSOLE_ADMINS="ada@acme.example, ", RAGBITS_AUTH_DISABLED="")
    assert out == {"chat": 401, "roles": ["admin", None, None]}


@pytest.mark.parametrize("recipe", RECIPES)
def test_a_recipe_declares_what_it_imports_and_shows_what_it_adds(recipe):
    manifest, files = RECIPES[recipe], _recipe_files(recipe)
    declared = " ".join([*manifest["dependencies"], *manifest["extensions"]]).replace("-", "_").lower()
    # `server` is the project's own, and the server runs on uvicorn.
    allowed = set(sys.stdlib_module_names) | {"rb2", "config", "dotenv", "pydantic", "server", "uvicorn"}
    for name, path in files.items():
        if name.endswith(".py"):
            unknown = {module for module in _imports(path) if module not in allowed and module not in declared}
            assert not unknown, f"{name} imports {unknown}, which its dependencies do not cover"

    page = (REPO_ROOT / "recipes" / recipe / "page.md").read_text()
    assert set(re.findall(r'^```\S+ file="([^"]+)"$', page, re.M)) == set(files)
    assert all(variable["name"] in page for variable in manifest.get("env", []) if variable["required"])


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
