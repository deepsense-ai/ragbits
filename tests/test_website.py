"""Static release and development hosting checks. Run with uv run --group website pytest tests/test_website.py."""

import hashlib
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

import pytest


@pytest.fixture
def website(monkeypatch):
    pytest.importorskip("markdown", reason="requires the website dependency group")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "bin"))
    import build_website

    return build_website


@pytest.mark.parametrize("ref", ["", "/main", "refs//v2", "v2/", "a/../b", "foo.lock", "x?y", 'x"y', "x%2fy", "a#b"])
def test_invalid_ref(website, tmp_path, ref):
    with pytest.raises(ValueError):
        website.build(tmp_path, source_ref=ref)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "origin",
    ["https://", "ftp://example.org", "https://a@b", "https://a/sub", "http://a:70000", "http://a$(id)", "https://a\n"],
)
def test_invalid_origin(website, tmp_path, origin):
    with pytest.raises(ValueError):
        website.build(tmp_path, dist_url=origin)
    assert not list(tmp_path.iterdir())


def test_rendered_links(website, tmp_path):
    website.build(tmp_path)
    reference = Path("skills/ragbits-extension-authoring/references/parts.md")
    assert (tmp_path / reference).read_bytes() == (website.ROOT / reference).read_bytes()
    assert (tmp_path / "init").read_bytes() == (website.WEBSITE / "init").read_bytes()
    (tmp_path / "install.sh").write_text("stale")
    default = {p.name: p.read_text() for p in tmp_path.glob("*.html")}
    website.build(tmp_path, source_ref="release/v2", dist_url="https://docs.example.org/")
    assert not (tmp_path / "install.sh").exists()
    script = (tmp_path / "init").read_text()
    assert "@DIST_URL@" not in script
    assert "${RAGBITS_DIST_URL:-https://docs.example.org}" in script

    assert "/blob/main/" not in (tmp_path / "assets/site.js").read_text()
    # Published section links need a target even before the client builds the table of contents.
    anchors = {name: set(re.findall(r'\sid="([^"]+)"', page)) for name, page in default.items()}
    kinds = set()
    for name, original in default.items():
        page = (tmp_path / name).read_text()
        expected = original
        for kind in ("tree", "blob"):
            base = f"https://github.com/deepsense-ai/ragbits/{kind}/"
            expected = expected.replace(base + "main/", base + "release/v2/")
        assert page == expected, name
        for link in re.findall(r'(?:href|src|data-skill)="([^"]+)"', page):
            url = urlsplit(link)
            source = re.fullmatch(r"/deepsense-ai/ragbits/(tree|blob)/release/v2/(.+)", url.path)
            if url.netloc == "github.com" and source:
                kinds.add(source[1])
                target = website.ROOT / source[2]
                assert target.is_dir() if source[1] == "tree" else target.is_file()
            elif not url.scheme and not url.netloc:
                target = tmp_path / (url.path.lstrip("/") if url.path else name)
                if target.is_dir():
                    target /= "index.html"
                assert target.is_file(), (name, link)
                if url.fragment and target.suffix == ".html":
                    assert unquote(url.fragment) in anchors[target.name], (name, link)
    assert kinds == {"tree", "blob"}


@contextmanager
def serve(directory, handler=SimpleHTTPRequestHandler):
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(handler, directory=str(directory))) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def test_dev_installer(website, tmp_path):
    import serve_website

    with serve(tmp_path, serve_website.Handler) as origin:
        url = f"{origin}/init"
        headers = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "docs.example.org:8443"}
        with urlopen(Request(url, headers=headers), timeout=5) as response:
            script = response.read()
            assert b"https://docs.example.org:8443" in script and b"@DIST_URL@" not in script
        with pytest.raises(HTTPError) as error:
            urlopen(Request(url, headers={"Host": "$(id)"}), timeout=5)
        assert error.value.code == 400


@pytest.fixture
def installer(website, tmp_path):
    import build_site

    # Exercise the script against a static root without external downloads or an agent session.
    root = tmp_path / "public"
    for platform in build_site.PLATFORMS:
        (tmp_path / f"ragbits-{platform}").write_text(
            '#!/bin/sh\necho "$@" >> "$HOME/calls"\n'
            'if [ "$1" = init ]; then echo "$RAGBITS_DIST_URL" > .env.example; cp .env.example .env; fi\n'
        )
    (tmp_path / "rb2-0.1-py3-none-any.whl").write_bytes(b"fixture")
    chat = tmp_path / "chat"
    chat.mkdir()
    (chat / "index.html").write_text("chat")
    build_site.build(root, tmp_path, tmp_path, chat, strict=True)
    (tmp_path / "uv").write_text("#!/bin/sh\necho uv fixture\n")
    (tmp_path / "uv").chmod(0o755)
    project = tmp_path / "project"
    project.mkdir()
    with serve(root) as origin:
        website.build(root, source_ref="a" * 40, dist_url=origin)
        env = {
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "RAGBITS_INIT_PLAIN": "1",
            "RAGBITS_INIT_NO_AGENT": "1",
            "RAGBITS_INIT_FRAMEWORK": "pydantic_ai",
            "RAGBITS_NO_UV": "1",
        }

        def run(*args, check=True, **settings):
            return subprocess.run(
                ["bash", "-s", "--", *args],
                input=(root / "init").read_text(),
                cwd=project,
                env={**env, **settings},
                check=check,
                timeout=30,
                text=True,
                capture_output=True,
                start_new_session=True,
            )

        yield run, project, origin


def test_static_install(installer, tmp_path):
    run, project, origin = installer
    for path in ["simple/", "simple/rb2/", "wheels/rb2-0.1-py3-none-any.whl", "extensions.json", "init"]:
        with urlopen(f"{origin}/{path}", timeout=5) as response:
            assert response.read()
    with pytest.raises(HTTPError) as error:
        urlopen(f"{origin}/install.sh", timeout=5)
    assert error.value.code == 404
    run("--install-only", RAGBITS_INIT_NO_AGENT="", RAGBITS_INIT_FRAMEWORK="invalid")
    assert not list(project.iterdir())
    assert not (tmp_path / "calls").exists()
    data = tmp_path / ".local/share/ragbits"
    assert (data / "dist-url").read_text().strip() == origin
    assert (data / "chat/index.html").read_text() == "chat"
    run(RAGBITS_INIT_NO_AGENT="")
    assert (project / ".env").read_text().strip() == origin


def test_announces_before_writing(installer, tmp_path):
    run, project, _ = installer
    tools = run("--install-only").stdout
    assert tools.index(f"{tmp_path}/.local/bin/ragbits") < tools.index("installing the ragbits CLI")
    assert f"{tmp_path}/.local/share/ragbits/chat" in tools
    assert "creates no project and starts no coding agent" in tools
    assert "shell profiles" not in tools  # uv is already there

    # The PATH a machine without uv has. Its installer is replaced: only our half is under test.
    (tmp_path / "uv").unlink()
    (tmp_path / "curl").write_text(
        """#!/bin/sh
case "$*" in
  *https://astral.sh/uv/install.sh*)
    for dest; do :; done
    echo 'echo "no-modify=$UV_NO_MODIFY_PATH" > "$HOME/uv-installer"' > "$dest"
    printf '#!/bin/sh\\n' > "$HOME/.local/bin/uv" && chmod +x "$HOME/.local/bin/uv" ;;
  *) exec /usr/bin/curl "$@" ;;
esac
"""
    )
    (tmp_path / "curl").chmod(0o755)
    skipped = run(check=False)
    assert skipped.returncode and "skipped (RAGBITS_NO_UV=1)" in skipped.stdout
    assert not (tmp_path / "uv-installer").exists()
    assert not list(project.iterdir())

    full = run(RAGBITS_NO_UV="", RAGBITS_INIT_NO_AGENT="", UV_NO_MODIFY_PATH="1").stdout
    assert full.index("may edit your shell profiles") < full.index("installing uv")
    assert full.index(f"creates a project in {project}") < full.index("installing the ragbits CLI")
    assert "open your coding agent (RAGBITS_INIT_NO_AGENT=1" in full
    assert (tmp_path / "uv-installer").read_text() == "no-modify=1\n"

    (project / "server.py").touch()
    again = run().stdout
    assert f"refreshes the ragbits skills of the project in {project}" in again
    assert "creates a project" not in again and "coding agent" not in again


@pytest.mark.parametrize(
    ("framework", "model", "key"),
    [
        ("pydantic_ai", "test", "PYDANTIC_AI_MODEL"),
        ("pydantic_ai", "anthropic:claude-haiku-4-5", "PYDANTIC_AI_MODEL"),
        ("openai_agents", "gpt-4o-mini", "OPENAI_AGENTS_MODEL"),
        ("claude_agent", "sonnet", "CLAUDE_AGENT_MODEL"),
    ],
)
def test_app_model(installer, tmp_path, framework, model, key):
    run, project, origin = installer
    (tmp_path / "claude").write_text("""#!/bin/sh
echo '{"loggedIn": true}'
""")
    (tmp_path / "claude").chmod(0o755)
    result = run(RAGBITS_INIT_FRAMEWORK=framework, RAGBITS_INIT_MODEL=model, OPENAI_API_KEY="fixture-secret")
    assert "fixture-secret" not in result.stdout + result.stderr
    assert (project / ".env").read_text().splitlines() == [origin, "", f"{key}={model}"]
    assert f"--framework {framework}" in (tmp_path / "calls").read_text()
    (project / "server.py").touch()
    run(RAGBITS_INIT_FRAMEWORK="invalid", RAGBITS_INIT_MODEL="ignored")
    assert (tmp_path / "calls").read_text().splitlines()[-1] == "skills"
    assert (project / ".env").read_text().endswith(f"{key}={model}\n")


@pytest.mark.parametrize("model", ["test\nOTHER=value", "openai:", "openai:$(id)", "gpt-4o-mini"])
def test_invalid_model_before_download(installer, tmp_path, model):
    run, project, _ = installer
    assert run(check=False, RAGBITS_INIT_MODEL=model).returncode
    assert not (tmp_path / ".local").exists()
    assert not list(project.iterdir())


def test_corrupt_chat_keeps_previous_install(installer, tmp_path):
    run, _, _ = installer
    run("--install-only")
    previous = tmp_path / ".local/bin/ragbits"
    previous.write_text("previous")
    (tmp_path / "public/chat/chat.tar.gz").write_bytes(b"corrupt")
    assert run("--install-only", check=False).returncode
    assert previous.read_text() == "previous"
    assert (tmp_path / ".local/share/ragbits/chat/index.html").read_text() == "chat"


def test_scripted_extensions(installer, tmp_path):
    run, project, _ = installer
    assert run(check=False, RAGBITS_INIT_EXTENSIONS="search,missing").returncode
    assert not (tmp_path / ".local").exists()
    run(RAGBITS_INIT_EXTENSIONS="feedback,search")
    assert "--extensions feedback,search" in (tmp_path / "calls").read_text()
    (project / "server.py").touch()
    run(RAGBITS_INIT_EXTENSIONS="onboarding")
    assert (tmp_path / "calls").read_text().splitlines()[-1] == "skills"


def write_recipe(root, name, **changes):
    recipe = {
        "id": name,
        "title": name.title(),
        "goal": "What it is for.",
        "order": 1,
        "requires": "2.0.0rc3",
        "frameworks": ["pydantic_ai"],
        "dependencies": [],
        "extensions": [],
        "explain": ["What it does.", "It's all."],
        "outfit": "reader",
        "welcome": {"title": "Hello", "message": "Ask me.", "conversation_starters": ["What can you do?"]},
    } | changes
    (root / name).mkdir(parents=True)
    # JSON strings, numbers and lists are TOML too.
    tables = [(name, value) for name, value in recipe.items() if isinstance(value, dict)]
    lines = [f"{key} = {json.dumps(value)}" for key, value in recipe.items() if not isinstance(value, dict)]
    for table, values in tables:
        lines += [f"[{table}]", *(f"{key} = {json.dumps(value)}" for key, value in values.items())]
    (root / name / "recipe.toml").write_text("\n".join(lines))
    (root / name / f"{name.replace('-', '_')}.py").write_bytes(b'"""A recipe."""\r\n')


@pytest.fixture
def recipes(tmp_path):
    root = tmp_path / "recipes"
    write_recipe(root, "help-centre", frameworks=["pydantic_ai", "openai_agents"], order=2, outfit="support")
    write_recipe(root, "chat-with-pdfs", requires="2.0.0rc2")
    write_recipe(root, "mcp-tools", frameworks=["pydantic_ai", "claude_agent"], order=3)
    return root


def recipe_lines(recipes, out):
    """The installer's list, with one recipe that does not support the default framework."""
    import recipe_files

    recipe_files.build(recipes, out)
    return (out / "recipes.txt").read_text().replace("pydantic_ai,claude_agent", "claude_agent")


def test_recipe_files(website, recipes, tmp_path):
    import recipe_files

    data = recipes / "help-centre/help_centre_data"
    data.mkdir()
    (data / "faq.md").write_text("Returns: 30 days, caf\u00e9")
    for left_behind in (".DS_Store", "__pycache__/x.pyc", "help_centre_data/.cache/x"):
        (recipes / "help-centre" / left_behind).parent.mkdir(exist_ok=True)
        (recipes / "help-centre" / left_behind).write_bytes(b"\xff")
    out, again = tmp_path / "v1", tmp_path / "again"
    assert recipe_files.build(recipes, out) == ["chat-with-pdfs", "help-centre", "mcp-tools"]
    recipe_files.build(recipes, again)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {p.name: p.read_bytes() for p in again.iterdir()}

    index = json.loads((out / "index.json").read_text())
    assert index["format"] == 1
    entry = index["recipes"][1]
    content = (out / entry["file"]).read_bytes()
    assert entry["sha256"] == hashlib.sha256(content).hexdigest() and entry["size"] == len(content)
    assert entry["file"] == f"help-centre-{entry['sha256'][:16]}.json"
    assert entry.keys() == {*recipe_files.LISTED, "file", "sha256", "size"}
    recipe = json.loads(content)
    assert (recipe["format"], recipe["id"], recipe["manifest"]["order"]) == (1, "help-centre", 2)
    assert recipe["files"] == {
        "recipes/help_centre.py": '"""A recipe."""\r\n',
        "recipes/help_centre_data/faq.md": "Returns: 30 days, caf\u00e9",
    }
    rows = (out / "recipes.txt").read_text().splitlines()
    assert rows[0] == "chat-with-pdfs|2.0.0rc2|pydantic_ai|reader|Chat-With-Pdfs|What it does.|It's all."

    assert recipe_files.build(recipes, tmp_path / "old", "2.0.0rc2") == ["chat-with-pdfs"]
    assert len(recipe_files.build(recipes, tmp_path / "new", "2.0.0")) == 3
    # A fix gets a new name, so the published file of the old one can stay.
    (data / "faq.md").write_text("Returns: 60 days")
    recipe_files.build(recipes, tmp_path / "fixed")
    assert len({p.name for p in (tmp_path / "fixed").iterdir()} - {p.name for p in out.iterdir()}) == 1


def test_the_recipes_in_this_repository(website, tmp_path):
    import recipe_files

    website.build(tmp_path)
    folders = {path.parent.name for path in website.RECIPES.glob("*/recipe.toml")}
    # An outfit without artwork would show the plain rabbit.
    drawn = set(re.findall(r"^    (\w+)\) outfit=", (website.WEBSITE / "init").read_text(), re.M))
    assert drawn == {"reader", "support", "slack", "builder"}
    recipe_files.build(website.RECIPES, tmp_path / "all")
    rows = [row.split("|") for row in (tmp_path / "all/recipes.txt").read_text().splitlines()]
    manifests = {data["id"]: data for data, _ in recipe_files.load(website.RECIPES)}
    offered = {id for id, data in manifests.items() if data.get("init", True)}
    assert manifests.keys() == folders and {row[0] for row in rows} == offered
    assert {data["outfit"] for data in manifests.values()} <= drawn
    if folders:
        # The first release with `ragbits init --recipes` is 2.0.0rc3: nothing may be offered to rc2.
        assert recipe_files.build(website.RECIPES, tmp_path / "rc2", "2.0.0rc2") == []
        assert (tmp_path / "rc2/recipes.txt").read_text() == ""
        assert json.loads((tmp_path / "rc2/index.json").read_text()) == {"format": 1, "recipes": []}


def test_each_recipe_is_a_page_for_people_and_a_file_for_agents(website, tmp_path):
    import recipe_pages

    website.build(tmp_path)
    recipes = recipe_pages.read(website.RECIPES)
    nav = json.loads(re.search(r"var RECIPES = (\[.*\]);", (tmp_path / "assets/site.js").read_text())[1])
    assert nav == [["recipes.html", "Overview"], *([f"recipe-{r.id}.html", r.manifest["title"]] for r in recipes)]
    overview, listed = (tmp_path / "recipes.html").read_text(), (tmp_path / "recipes.md").read_text()
    skill = (website.ROOT / "skills/ragbits-agent-setup/SKILL.md").read_text()
    for recipe in recipes:
        page = (tmp_path / f"recipe-{recipe.id}.html").read_text()
        agent = (tmp_path / f"recipe-{recipe.id}.md").read_text()
        assert f'href="recipe-{recipe.id}.html"' in overview and f"](recipe-{recipe.id}.md)" in listed
        assert f'<link rel="alternate" type="text/markdown" href="recipe-{recipe.id}.md">' in page
        assert recipe.manifest["goal"] in skill and f"| `{recipe.id}`" in skill
        assert re.search(r"stackoverflow\.com/questions/|news\.ycombinator\.com/item", recipe.sections["questions"])
        for question in recipe.questions:
            assert question in page.replace("&quot;", '"') and question in agent
        for name, text in recipe.files.items():
            assert f'data-file="{name}"' in page and text.rstrip() in agent, "whole files, unchanged"
        for variable in recipe.manifest.get("env", []):
            assert recipe_pages.field(variable) in agent
        for framework in recipe.manifest["frameworks"]:
            assert recipe_pages.wiring(framework) in agent
        assert "+recipes.setup(app)" in agent and "file=" not in re.sub(r"data-file=", "", page)
        assert not re.search(r"\.\./|\{\{|ragbits:(no-)?recipes", agent), "no path or marker of this repository"
        for target in re.findall(r"\]\(([^)#:\s]+)[^)]*\)", agent):
            assert (tmp_path / target).is_file() or target.startswith("http"), target


GOOD_PAGE = """## Goal {#goal}

x

## Questions this answers {#questions}

### Why?

Because.

## Run it {#run-it}

x

## How it works {#how-it-works}

```python file="help_centre.py"
```

## Test it {#test-it}

x

## Change it {#change-it}

x

## Limits {#limits}

x
"""


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("## Goal", "---\ntitle: x\n---\n## Goal"),
        ("## Test it {#test-it}\n\nx\n\n", ""),
        ("{#limits}", "{#limit}"),
        ("### Why?", "Why?"),
        ("```python file", "``` file"),
        ("help_centre.py", "recipe.toml"),
        ('.py"\n```', '.py"\npasted\n```'),
        ("Because.", "[a](../../website/pages/no-such-page.md)"),
        ("Because.", "[a](../no-such-recipe/page.md)"),
    ],
)
def test_a_recipe_page_that_breaks_the_format_is_refused(website, recipes, tmp_path, old, new):
    import recipe_pages

    (recipes / "chat-with-pdfs").rename(tmp_path / "a")
    (recipes / "mcp-tools").rename(tmp_path / "b")
    page = recipes / "help-centre/page.md"
    page.write_text(GOOD_PAGE)
    found = recipe_pages.read(recipes)
    recipe_pages.human(found[0], found)
    assert old in GOOD_PAGE
    page.write_text(GOOD_PAGE.replace(old, new, 1))
    with pytest.raises(ValueError):
        found = recipe_pages.read(recipes)
        recipe_pages.human(found[0], found)


def test_a_recipe_that_is_only_a_page_is_not_offered(website, recipes, tmp_path):
    import recipe_files

    write_recipe(recipes, "add-sign-in", order=9, init=False)
    assert "add-sign-in" not in recipe_files.build(recipes, tmp_path / "out")
    assert "add-sign-in" in [data["id"] for data, _ in recipe_files.load(recipes)]


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "other"},
        {"id": "bad-"},
        {"title": "x" * 23},
        {"title": "a|b"},
        {"title": "line\nRECIPES"},
        {"explain": ["x"]},
        {"explain": ["x", "x" * 49]},
        {"explain": ["x", "$(id)"]},
        {"explain": ["x", "caf\u00e9"]},
        {"explain": ["x"] * 4},
        {"explain": ["x", "\u001b[2J"]},
        {"outfit": "$(id)"},
        {"frameworks": []},
        {"frameworks": ["openai_agents"]},
        {"frameworks": ["pydantic_ai", "other"]},
        {"requires": "3.0.0"},
        {"requires": ">=2.0.0"},
        {"order": True},
        {"surprise": 1},
        {"welcome": {"title": "Hello", "message": "Ask me."}},
        {"welcome": {"title": "Hello", "message": "x" * 161, "conversation_starters": ["x"]}},
        {"env": [1]},
        {"goal": "a\u001b[2J"},
        {"goal": "a\u009b2J"},
        {"dependencies": [" "]},
        {"env": [{"name": "A", "description": "x", "required": True, "secret": True, "offline": "\u0007"}]},
    ],
)
def test_invalid_recipe(website, tmp_path, changes):
    import recipe_files

    write_recipe(tmp_path, "bad", **changes)
    with pytest.raises(ValueError):
        recipe_files.load(tmp_path)


def test_invalid_recipe_files(website, monkeypatch, tmp_path):
    import recipe_files

    for number, (path, content) in enumerate(
        [("server.py", b""), ("ok_data/a b.md", b""), ("ok_data/logo.png", b"\xff\xfe"), ("ok_data/link", None)]
    ):
        root = tmp_path / str(number)
        write_recipe(root, "ok")
        recipe_files.load(root)
        extra = root / "ok" / path
        extra.parent.mkdir(exist_ok=True)
        extra.symlink_to("/etc/hosts") if content is None else extra.write_bytes(content)
        with pytest.raises(ValueError):
            recipe_files.load(root)
    write_recipe(tmp_path / "large", "ok")
    (tmp_path / "large/ok/ok_data").mkdir()
    (tmp_path / "large/ok/ok_data/faq.md").write_text("x" * 1024 * 1024)
    with pytest.raises(ValueError, match="more than the launcher reads"):
        recipe_files.build(tmp_path / "large", tmp_path / "large-out")
    (tmp_path / "0/ok/server.py").unlink()
    (tmp_path / "0/ok/ok.py").unlink()
    with pytest.raises(ValueError, match=r"no ok\.py"):
        recipe_files.load(tmp_path / "0")
    # Not every file system can hold these two, so only the check sees them.
    clash = tmp_path / "clash"
    write_recipe(clash, "ok")
    names = [clash / "ok/ok.py", clash / "ok/ok_data/A.md", clash / "ok/ok_data/a.md/x"]
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: names)
    monkeypatch.setattr(Path, "read_bytes", lambda self: b"")
    with pytest.raises(ValueError, match="differ only in case"):
        recipe_files.project_files(clash / "ok")
    monkeypatch.undo()
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "bin"))
    # Any combination may be picked, so recipes must agree with each other.
    for number, change in enumerate([{"order": 1}, {"order": 2, "dependencies": ["PyPDF>=5"]}]):
        root = tmp_path / f"pair{number}"
        write_recipe(root, "one", dependencies=["pypdf>=4"])
        write_recipe(root, "two", **change)
        with pytest.raises(ValueError):
            recipe_files.load(root)


def test_scripted_recipes(website, installer, recipes, tmp_path):
    run, project, _ = installer
    published = tmp_path / "public/recipes/v1"
    shutil.rmtree(published, ignore_errors=True)
    missing = run(check=False, RAGBITS_INIT_RECIPES="help-centre")
    assert missing.returncode and "no recipe list" in missing.stderr
    listing = recipe_lines(recipes, published)
    (published / "recipes.txt").write_text(listing)
    for value, reason in [("help-centre,nope", "unknown recipe"), ("mcp-tools", "needs Claude Agent")]:
        failed = run(check=False, RAGBITS_INIT_RECIPES=value)
        assert failed.returncode and reason in failed.stderr
    assert not (tmp_path / ".local").exists()
    run(RAGBITS_INIT_RECIPES="help-centre,chat-with-pdfs", RAGBITS_INIT_EXTENSIONS="search")
    assert "--recipes help-centre,chat-with-pdfs --extensions search" in (tmp_path / "calls").read_text()
    (tmp_path / "calls").unlink()
    (project / ".env").unlink()
    (project / ".env.example").unlink()
    run()
    assert "--recipes" not in (tmp_path / "calls").read_text()


@pytest.mark.parametrize(
    ("release", "listing", "shown"),
    [
        ("2.0.0rc2", "demo|2.0.0rc3|pydantic_ai|reader|Demo|A|B\n", ""),  # published ahead of the release
        ("2.0.0rc2", "", ""),
        ("2.0.0rc3", "demo|2.0.0rc3|pydantic_ai|reader|Demo|A|B\n", "screen: demo"),
        ("2.0.0", "demo|2.0.0rc3|pydantic_ai|reader|Demo|A|B\n", "screen: demo"),
        ("2.0.0rc10", "demo|2.0.0rc9|pydantic_ai|reader|Demo|A|B\n", "screen: demo"),
        ("2.9.0", "demo|2.10.0rc1|pydantic_ai|reader|Demo|A|B\n", ""),
    ],
)
def test_the_screen_is_only_for_a_release_with_recipes(website, release, listing, shown):
    script = (website.WEBSITE / "init").read_text().removesuffix('main "$@"\n')
    script += """
curl() { printf %s "$LISTING"; }
recipe_screen() { echo "screen: ${R_ID[*]}"; }
FANCY=1 PROTO==https RECIPES_URL=https://site/recipes/v1
choose_recipes
"""
    env = {"PATH": "/usr/bin:/bin", "RELEASE": release, "LISTING": listing}
    done = subprocess.run(["bash", "-s"], input=script, env=env, capture_output=True, text=True)
    assert (done.returncode, done.stdout.strip()) == (0, shown), done.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
@pytest.mark.parametrize(
    ("framework", "keys", "expected"),
    [
        ("pydantic_ai", ["\r"], ""),
        ("pydantic_ai", ["\x1b[B", " ", "\r"], "help-centre"),
        ("pydantic_ai", [" ", "j", " ", "j", " ", "\r"], "chat-with-pdfs,help-centre"),  # the third is dimmed
        ("claude_agent", [" ", "j", "j", " ", "\r"], "mcp-tools"),
        ("pydantic_ai", [" ", "\x03"], None),
    ],
)
def test_recipe_screen(website, recipes, tmp_path, framework, keys, expected):
    import fcntl
    import pty
    import termios

    # What a site could send by mistake or malice: a control sequence, a bad id, text too wide to draw.
    (tmp_path / "recipes.txt").write_text(
        recipe_lines(recipes, tmp_path / "v1").replace("What it", "\x1b[2JWhat it")
        + "newer|2.0.0|pydantic_ai|y|Too new|z\nodd|x[$(id)]|pydantic_ai|y|Odd|z\n"
        + f"$(id)|2.0.0rc3|a|b|c|d\nwide|2.0.0rc2|x|y|{'w' * 99}|{'z' * 99}\n"
    )
    script = (website.WEBSITE / "init").read_text()
    path = tmp_path / "picker.sh"
    path.write_text(
        script.removesuffix('main "$@"\n')
        + f"""
curl() {{ [[ "$*" == *" http://site/recipes/v1/recipes.txt" ]] && cat "{tmp_path}/recipes.txt"; }}
FRAMEWORK={framework} FANCY=1 PROTO==http RECIPES_URL=http://site/recipes/v1 RELEASE=2.0.0rc3
ui_begin
echo READY
choose_recipes
[ "$FRAME" = "$F_SIT" ] && echo "SELECTED<$RECIPES>"
"""
    )
    primary, replica = pty.openpty()
    fcntl.ioctl(replica, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    process = subprocess.Popen(
        [sys.executable, "-c", TTY_CHILD, str(path)],
        stdin=replica,
        stdout=replica,
        stderr=replica,
        env={"PATH": "/usr/bin:/bin", "TERM": "xterm-256color", "LANG": "en_US.UTF-8", "COLORTERM": "truecolor"},
        start_new_session=True,
    )
    output = ""

    def read_until(text):
        nonlocal output
        deadline = time.monotonic() + 15
        while text not in output:
            assert time.monotonic() < deadline, output
            if select.select([primary], [], [], 0.1)[0]:
                output += os.read(primary, 65536).decode(errors="replace")
        before, output = output.split(text, 1)
        return before

    try:
        read_until("READY")
        shown = read_until("enter to continue")
        assert "[2JWhat it" in shown and "\x1b[2J" not in shown
        assert "Too new" not in shown and "Odd" not in shown
        assert "$(id)" not in shown and "w" * 22 in shown and "w" * 23 not in shown
        for key in keys:
            os.write(primary, key.encode())
            if key not in "\r\x03":
                read_until("enter to continue")
        if expected is not None:
            read_until(f"SELECTED<{expected}>")
        read_until("\x1b[?25h")
        read_until("RESTORED<130>" if expected is None else "RESTORED<0>")
    finally:
        # Closed first: a process cannot exit while its terminal still has output nobody reads.
        os.close(primary)
        os.close(replica)
        process.kill()
        process.wait(10)


# Bash with the pseudo-terminal as its controlling terminal, so /dev/tty and Ctrl-C work. The outer
# shell outlives the picker, to see how it left the terminal.
TTY_CHILD = '''
import fcntl, os, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
# A background job starts with SIGINT ignored, and bash cannot trap what it was started ignoring.
signal.signal(signal.SIGINT, signal.SIG_DFL)
script = """
trap : INT
# macOS marks a change of mode with pendin until the next read.
state() { stty -a | sed "s/-*pendin//"; }
before=$(state)
/bin/bash "$0"
rc=$?
[ "$before" = "$(state)" ] && echo "RESTORED<$rc>"
"""
os.execv("/bin/bash", ["bash", "-c", script, sys.argv[1]])
'''


def test_outfits(website):
    script = (website.WEBSITE / "init").read_text().removesuffix('main "$@"\n')
    result = subprocess.run(
        ["/bin/bash"],
        input=script
        + """
for TRUECOLOR in 0 1; do
  build_frames
  i=0
  for outfit in none reader support slack builder; do dress $i $outfit; i=$((i + 1)); done
  echo "${#FR[@]}"
  for ((i = 0; i < ${#FR[@]}; i++)); do printf '%s\\n' "${FR[$i]}"; done
done
""",
        check=True,
        timeout=20,
        text=True,
        capture_output=True,
    )
    assert not result.stderr
    lines = result.stdout.splitlines()
    frames = 6 + 2 * 5  # the usual frames, then each outfit with open and closed eyes
    for start in (0, 1 + frames * 9):
        assert lines[start] == str(frames * 9)
        drawn = lines[start + 1 : start + 1 + frames * 9]
        assert all(len(re.sub(r"\x1b\[[\d;]*m", "", line)) == 14 for line in drawn)
        assert len({"\n".join(drawn[i * 9 : i * 9 + 9]) for i in range(6, frames)}) == 10


def test_extension_menus(website, tmp_path):
    # Drive the actual menus with scripted indices and apply them to the launcher's templates.
    target = tmp_path / "extensions"
    target.mkdir()
    templates = website.ROOT / "launcher/ragbits/assets/templates/extensions"
    for template in templates.glob("*.py.tmpl"):
        (target / template.stem).write_bytes(template.read_bytes())
    script = (website.WEBSITE / "init").read_text().removesuffix('main "$@"\n')
    result = subprocess.run(
        ["bash"],
        input=script
        + """
FANCY=1
PROJECT_DIR="$PWD/new"
menu() {
  MENU_CHOICE=${answers:0:1}
  answers=${answers:1}
  [ -n "$MENU_CHOICE" ] || exit 9
}
answers=0
choose_extensions
test -z "$EXTENSIONS"
# Search (10), sharing (invites), ratings, bug reports (opt in), tour.
answers=1122202122030
choose_extensions
echo "$EXTENSIONS"
PROJECT_DIR=$PWD
configure_extensions
""",
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        check=True,
        timeout=5,
        text=True,
        capture_output=True,
    )
    assert result.stdout.strip() == "search,shares,feedback,bugreports,onboarding"
    assert "result_limit=10," in (target / "search.py").read_text()
    assert "org_links=False," in (target / "shares.py").read_text()
    assert "default_include_conversation=False," in (target / "bugreports.py").read_text()
