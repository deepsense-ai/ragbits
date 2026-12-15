"""The launcher's shipped author-facing assets, checked against the API they teach.

`ragbits init` writes three things a person — or, more often now, their coding agent — reads before
writing a line of `server.py`: the project template, a managed `AGENTS.md` block, and the skills in
the repository's `skills/` (the launcher has none of its own). They are documentation that
ships as a *product surface*, and nothing else in the gate reads them.

So they drifted. `app.set_plugins([...])` survived the plugin list becoming derived from the
installed extensions, and `app.add_connection(...)` / `@app.connection_tools(...)`
survived being moved onto the connections extension — `AttributeError`s waiting for the first
person to follow the instructions, found by reading rather than by any check. These are the checks
that would have caught them, and the missing package sources alongside.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

try:  # 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.10, which this project still supports
    import tomli as tomllib

import rb2
from rb2.serve.application import RagbitsApp

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS = REPO_ROOT / "launcher/ragbits/assets"
SKILLS = ASSETS / "skills"
REPO_SKILLS = REPO_ROOT / "skills"
TEMPLATE = ASSETS / "templates/pyproject.toml.tmpl"

#: `app.foo(` / `rb2.foo(` as written in prose or a fenced example. Only *call* shapes: a
#: skill that says "there is deliberately no `set_plugins`" is naming the absence, which is the
#: opposite of a claim that it exists, and must not be read as one. The lookbehind keeps the `app.`
#: inside `rb2.foo(` from being read as a call on the application object.
_CALL = re.compile(r"(?<![\w.])(app|rb2)\.([a-zA-Z_][a-zA-Z0-9_]*)\(")

_NAMESPACES = {"app": RagbitsApp, "rb2": rb2}


def _asset_files() -> list[Path]:
    return sorted(
        p
        for root in (SKILLS, REPO_SKILLS)
        for p in root.rglob("*")
        if p.is_file() and p.suffix != ".json" and p.name != ".DS_Store"
    )


def test_the_shipped_skills_are_where_this_expects_them():
    """A guard on the guard: a moved assets directory must fail loudly, not silently pass."""
    names = {p.name for p in _asset_files()}
    assert "AGENTS.md.tmpl" in names
    assert "SKILL.md" in names
    assert TEMPLATE.is_file()


@pytest.mark.parametrize("asset", _asset_files(), ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_every_api_the_shipped_assets_teach_still_exists(asset):
    missing = [
        f"{namespace}.{name}"
        for namespace, name in _CALL.findall(asset.read_text())
        if not hasattr(_NAMESPACES[namespace], name)
    ]
    assert not missing, (
        f"{asset.relative_to(REPO_ROOT)} tells an author to call {', '.join(missing)}, "
        "which does not exist — a scaffolded project would raise AttributeError on first run"
    )


def _sources(pyproject_text: str) -> set[str]:
    return set(tomllib.loads(pyproject_text)["tool"]["uv"]["sources"])


def _render_template(slug: str = "pydantic", extension_dependencies: str = "") -> str:
    template = TEMPLATE.read_text()
    adapter_dependency = '    "rb2-adapters-{{adapter_slug}}",\n'
    assert adapter_dependency in template, "pyproject.toml.tmpl lost its adapter dependency line"
    return (
        template.replace(adapter_dependency, adapter_dependency + extension_dependencies, 1)
        .replace("{{name}}", "probe")
        .replace("{{adapter_slug}}", slug)
        .replace("{{ragbits_repo}}", str(REPO_ROOT))
    )


def test_a_scaffolded_project_can_resolve_every_first_party_distribution():
    """Installing a feature *is* turning it on, so `uv add rb2-feedback` has to work — and
    until these distributions release there is no index to resolve them from. A
    scaffolded project is not a workspace member, so it carries its own path sources, and one
    missing entry is a documented feature an author cannot install.

    uv does resolve a path package's *own* sources transitively, which is why `rb2-db` was never
    missed. That covers dependencies of what is already installed and nothing else: a package
    nothing depends on yet — every optional feature, by definition — has to be named here.
    """
    rendered = _render_template()
    missing = _sources((REPO_ROOT / "pyproject.toml").read_text()) - _sources(rendered)

    assert not missing, (
        f"{TEMPLATE.relative_to(REPO_ROOT)} has no [tool.uv.sources] entry for "
        f"{', '.join(sorted(missing))} — `uv add` would look for them on an index they are not on"
    )


@pytest.mark.parametrize("extensions", [(), ("rb2-skills", "rb2-desktop")])
def test_the_template_renders_to_valid_toml_for_every_framework(extensions):
    """Every framework's slug, because the adapter slug is substituted into the template and a
    duplicate key (an explicit adapter source colliding with a rendered one) parses as an error."""
    for slug in ("pydantic", "claude", "openai", "ragbits"):
        rendered = _render_template(slug, "".join(f'    "{name}",\n' for name in extensions))
        assert "{{" not in rendered, f"unsubstituted placeholder for {slug}: {rendered}"
        parsed = tomllib.loads(rendered)
        assert f"rb2-adapters-{slug}" in parsed["project"]["dependencies"]
        assert set(extensions) <= set(parsed["project"]["dependencies"])


# --- the agent image's wheelhouse ----------------------------------------------------------------
#
# The image installs with `--find-links <wheelhouse>` against an index these distributions are not on,
# so what requirements.txt names and what the wheelhouse holds have to agree. The list used to be
# written out four times — mise twice, CI once, the image's README once — and had drifted into
# carrying a wheel nothing installs while `build.rs` refused one that mise built on purpose.


def _wheelhouse():
    import importlib.util

    spec = importlib.util.spec_from_file_location("wh", REPO_ROOT / "bin/build_agent_wheelhouse.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_wheelhouse_covers_everything_requirements_txt_asks_for():
    wh = _wheelhouse()
    packages = set(wh.wheelhouse_packages())
    first_party = wh.first_party()

    named = [name for name in wh.requested() if name in first_party]
    assert named, "requirements.txt names no first-party package — the derivation would build nothing"
    assert set(named) <= packages

    # ...and everything those depend on, transitively. `rb2` brings `rb2-db`, which
    # requirements.txt never names and the image cannot install without.
    for package in packages:
        for dependency in first_party[package]:
            if dependency in first_party:
                assert dependency in packages, f"{package} needs {dependency}, which is not built"


def test_requirements_txt_names_only_first_party_distributions():
    """`--find-links` adds the wheelhouse to the index, it does not replace it: a name with no wheel
    is fetched from PyPI. After the core was renamed to `rb2`, a leftover `ragbits` line built the
    reference image around the unrelated v1 framework of that name (and its CUDA build of torch)."""
    wh = _wheelhouse()
    assert wh.foreign() == []
    assert "rb2" in wh.requested()


def test_the_wheelhouse_builder_refuses_a_name_no_workspace_member_provides(tmp_path, monkeypatch, capsys):
    wh = _wheelhouse()
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("# the core\nragbits\nrb2-auth\n")
    monkeypatch.setattr(wh, "REQUIREMENTS", requirements)
    monkeypatch.setattr(wh, "ROOT", tmp_path)
    monkeypatch.setattr(wh, "first_party", lambda: {"rb2": [], "rb2-auth": []})

    assert wh.main(["build_agent_wheelhouse.py", str(tmp_path / "out")]) == 1
    assert "ragbits" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


# A native wheel built on the host is tagged for the host — macOS on a Mac — and the image is Linux:
# `uv pip install` in the image then finds no rb2-db wheel for its platform. So the native packages'
# wheels come from a container, built for the image's platform, and the builder refuses any other.

AARCH64_WHEEL = "rb2_db-0.1.0-cp310-abi3-manylinux_2_28_aarch64.whl"


def _fake_builds(monkeypatch, wh, *, container_leaves: list[str]) -> list[list[str]]:
    """Stand in for uv and docker: record every argv, have `uv build --wheel` drop a pure wheel and
    the container build drop `container_leaves` where its `--output` points."""
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        if argv[:3] == ["docker", "buildx", "build"]:
            output = next(arg for arg in argv if arg.startswith("type=local,dest="))
            dest = Path(output.split("dest=", 1)[1])
            dest.mkdir(parents=True, exist_ok=True)
            for name in container_leaves:
                (dest / name).write_bytes(b"")
        elif argv[:3] == ["uv", "build", "--wheel"]:
            out = Path(argv[argv.index("--out-dir") + 1])
            name = argv[argv.index("--package") + 1].replace("-", "_")
            (out / f"{name}-0.1.0-py3-none-any.whl").write_bytes(b"")
        return wh.subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(wh.subprocess, "run", run)
    return calls


def test_every_native_package_ships_the_recipe_for_its_linux_wheel():
    wh = _wheelhouse()
    native = wh.native_packages()

    assert "rb2-db" in native, "rb2-db is built with maturin; the builder no longer sees it as native"
    for name, directory in native.items():
        assert (directory / wh.LINUX_WHEEL_DOCKERFILE).is_file(), f"{name} has no {wh.LINUX_WHEEL_DOCKERFILE}"


def test_rb2_db_is_built_from_its_sdist_in_a_container_for_the_image_platform(tmp_path, monkeypatch):
    wh = _wheelhouse()
    calls = _fake_builds(monkeypatch, wh, container_leaves=[AARCH64_WHEEL])

    assert wh.main(["build_agent_wheelhouse.py", str(tmp_path), "--platform", "linux/arm64"]) == 0

    host_builds = [call[call.index("--package") + 1] for call in calls if call[:3] == ["uv", "build", "--wheel"]]
    assert "rb2-db" not in host_builds
    sdists = [call[call.index("--package") + 1] for call in calls if call[:3] == ["uv", "build", "--sdist"]]
    assert sdists == ["rb2-db"]
    (container,) = [call for call in calls if call[:3] == ["docker", "buildx", "build"]]
    assert container[container.index("--platform") + 1] == "linux/arm64"
    assert container[container.index("-f") + 1].endswith("core/rb2-db/linux-wheel.Dockerfile")
    assert (tmp_path / AARCH64_WHEEL).is_file()
    assert {f"{name.replace('-', '_')}-0.1.0-py3-none-any.whl" for name in host_builds} <= {
        path.name for path in tmp_path.glob("*.whl")
    }


@pytest.mark.parametrize(
    "container_leaves",
    [
        pytest.param(["rb2_db-0.1.0-cp310-abi3-manylinux_2_28_x86_64.whl"], id="another-cpu"),
        pytest.param(["rb2_db-0.1.0-cp310-abi3-macosx_11_0_arm64.whl"], id="host-tagged"),
        pytest.param([AARCH64_WHEEL, "rb2_db-0.2.0-cp310-abi3-manylinux_2_28_aarch64.whl"], id="two-wheels"),
        pytest.param([], id="none"),
    ],
)
def test_a_native_wheel_not_tagged_for_the_image_platform_is_refused(tmp_path, monkeypatch, capsys, container_leaves):
    wh = _wheelhouse()
    _fake_builds(monkeypatch, wh, container_leaves=container_leaves)

    assert wh.main(["build_agent_wheelhouse.py", str(tmp_path), "--platform", "linux/arm64"]) == 1
    assert "manylinux_2_28_aarch64" in capsys.readouterr().err
    assert not list(tmp_path.glob("rb2_db-*.whl"))


def test_without_docker_the_builder_stops_before_building_anything(tmp_path, monkeypatch, capsys):
    wh = _wheelhouse()
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(wh.subprocess, "run", run)

    assert wh.main(["build_agent_wheelhouse.py", str(tmp_path / "out")]) == 1
    assert "Docker" in capsys.readouterr().err
    assert calls == [["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]]
    assert not (tmp_path / "out").exists()


def test_nothing_still_spells_the_wheelhouse_list_by_hand():
    """The half that stops the copies coming back. A `uv build --wheel` naming a package in the places
    that build the image is a list that can drift from requirements.txt again — and builds rb2-db on
    the host, for the host's platform rather than the image's. The last one, a `ragbits:wheelhouse`
    task whose output nothing read, went unnoticed because this matched a path no longer used."""
    offenders = []
    for path in ("mise.toml", ".github/workflows/ci.yml", "launcher/ragbits/assets/agent-image/reference/README.md"):
        for number, line in enumerate((REPO_ROOT / path).read_text().splitlines(), start=1):
            if "uv build --wheel --package" in line:
                offenders.append(f"{path}:{number}: {line.strip()}")

    assert not offenders, "these name wheelhouse packages by hand:\n" + "\n".join(offenders)


def test_every_source_the_template_names_is_a_real_package_directory():
    """The template hardcodes tier paths (`core/`, `extensions/`, …). Moving a distribution between
    tiers cannot be caught by a rendered copy in someone else's project, so it is caught here."""
    sources = tomllib.loads(_render_template())["tool"]["uv"]["sources"]

    for name, spec in sorted(sources.items()):
        pyproject = Path(spec["path"]) / "pyproject.toml"
        assert pyproject.is_file(), f"{name} points at {spec['path']}, which has no pyproject.toml"
        declared = tomllib.loads(pyproject.read_text())["project"]["name"]
        assert declared == name, f"{name} points at {spec['path']}, which is {declared!r}"
