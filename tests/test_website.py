"""Static release and development hosting checks. Run with uv run --group website pytest tests/test_website.py."""

import json
import os
import re
import select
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


def write_recipe(root, name, frameworks, **changes):
    recipe = {"id": name, "title": name.title(), "goal": "g", "order": 1, "outfit": "reader"}
    recipe["explain"] = ["What it does.", "It's all."]
    recipe |= {"frameworks": frameworks} | changes
    (root / name).mkdir(parents=True)
    # JSON strings, numbers and lists of strings are TOML too.
    (root / name / "recipe.toml").write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in recipe.items()))


@pytest.fixture
def recipes(tmp_path):
    root = tmp_path / "recipes"
    write_recipe(root, "help-centre", ["pydantic_ai", "openai_agents"], order=2, outfit="support")
    write_recipe(root, "chat-with-pdfs", ["pydantic_ai"], order=1)
    write_recipe(root, "mcp-tools", ["claude_agent"], order=3)
    return root


def test_recipe_list(website, recipes, tmp_path):
    rows = website.recipe_list(recipes).splitlines()
    assert [row.split("|")[0] for row in rows] == ["chat-with-pdfs", "help-centre", "mcp-tools"]
    assert rows[0] == "chat-with-pdfs|pydantic_ai|reader|Chat-With-Pdfs|What it does.|It's all."
    assert website.recipe_list(recipes / "missing") == ""
    # The manifests in this repository, held to what the installer can draw.
    website.build(tmp_path / "out")
    listed = [row.split("|") for row in (tmp_path / "out/recipes.txt").read_text().splitlines()]
    assert {row[0] for row in listed} == {path.parent.name for path in website.RECIPES.glob("*/recipe.toml")}
    # An outfit without artwork would show the plain rabbit.
    drawn = set(re.findall(r"^    (\w+)\) outfit=", (website.WEBSITE / "init").read_text(), re.M))
    assert drawn == {"reader", "support", "slack", "builder"}
    assert {row[2] for row in listed} <= drawn


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "other"},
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
    ],
)
def test_undrawable_recipe(website, tmp_path, changes):
    write_recipe(tmp_path, "bad", **{"frameworks": ["pydantic_ai"], **changes})
    with pytest.raises(ValueError):
        website.recipe_list(tmp_path)


def test_scripted_recipes(website, installer, recipes, tmp_path):
    run, project, _ = installer
    listing = tmp_path / "public/recipes.txt"
    listing.unlink()
    missing = run(check=False, RAGBITS_INIT_RECIPES="help-centre")
    assert missing.returncode and "no recipe list" in missing.stderr
    listing.write_text(website.recipe_list(recipes))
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
        website.recipe_list(recipes).replace("What it", "\x1b[2JWhat it")
        + f"$(id)|a|b|c|d\nwide|x|y|{'w' * 99}|{'z' * 99}\n"
    )
    script = (website.WEBSITE / "init").read_text()
    path = tmp_path / "picker.sh"
    path.write_text(
        script.removesuffix('main "$@"\n')
        + f"""
curl() {{ [[ "$*" == *" http://site/recipes.txt" ]] && cat "{tmp_path}/recipes.txt"; }}
FRAMEWORK={framework} FANCY=1 PROTO==http DIST_URL=http://site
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
