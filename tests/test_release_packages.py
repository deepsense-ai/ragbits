"""Contract between the native build matrix and the PyPI release gate."""

import re
from pathlib import Path

import pytest


@pytest.fixture
def release(tmp_path, tmp_path_factory, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "bin"))
    import release_packages

    projects = {name: (tmp_path_factory.mktemp(name), {"version": "2.0.0rc1"}) for name in ("rb2", "rb2-db")}
    monkeypatch.setattr(release_packages, "workspace_projects", lambda: projects)
    for filename in ("rb2-2.0.0rc1.tar.gz", "rb2_db-2.0.0rc1.tar.gz", "rb2-2.0.0rc1-py3-none-any.whl"):
        (tmp_path / filename).touch()
    for platform in (
        "macosx_11_0_arm64",
        "macosx_10_12_x86_64",
        "manylinux_2_28_x86_64",
        "manylinux_2_28_aarch64",
        "musllinux_1_2_x86_64",
        "musllinux_1_2_aarch64",
    ):
        (tmp_path / f"rb2_db-2.0.0rc1-cp310-abi3-{platform}.whl").touch()
    return release_packages.check


def test_release_requires_matching_tag_and_every_file(release, tmp_path):
    release(tmp_path, "v2.0.0rc1")
    with pytest.raises(ValueError, match="does not match"):
        release(tmp_path, "v2.0.0")
    for path in list(tmp_path.iterdir()):
        path.unlink()
        with pytest.raises(ValueError, match="Missing"):
            release(tmp_path)
        path.touch()


@pytest.mark.parametrize(
    "extra",
    [
        "rb2_db-2.0.0rc1-cp310-abi3-linux_x86_64.whl",
        "rb2_db-2.0.0rc1-cp310-abi3-macosx_12_0_arm64.whl",
        "rb2-0.0.1-py3-none-any.whl",
        "other-2.0.0rc1.tar.gz",
    ],
)
def test_release_rejects_foreign_stale_or_duplicate_uploads(release, tmp_path, extra):
    (tmp_path / extra).touch()
    with pytest.raises(ValueError):
        release(tmp_path)


def test_release_requires_runtime_assets_in_web_surface_wheels(release, tmp_path):
    from zipfile import ZipFile

    import release_packages

    ui = release_packages.workspace_projects()["rb2"][0] / "src/rb2/probe/ui"
    ui.mkdir(parents=True)
    (ui / "package.json").write_text("{}")
    path = tmp_path / "rb2-2.0.0rc1-py3-none-any.whl"
    with ZipFile(path, "w") as wheel:
        wheel.writestr("rb2/probe/ui/dist/runtime/manifest.json", '{"apiVersion":1}')
    with pytest.raises(ValueError, match="lacks index.js"):
        release(tmp_path)
    with ZipFile(path, "a") as wheel:
        wheel.writestr("rb2/probe/ui/dist/runtime/index.js", "export default {name:'probe'}")
    release(tmp_path)


def test_first_party_requirements_allow_current_version_and_exclude_next_major(monkeypatch):
    from packaging.requirements import Requirement

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "bin"))
    from build_site import workspace_projects

    projects = workspace_projects()
    for name, (_, project) in projects.items():
        groups = [project.get("dependencies", []), *project.get("optional-dependencies", {}).values()]
        for dependencies in groups:
            for requirement in map(Requirement, dependencies):
                if requirement.name in projects:
                    versions = requirement.specifier
                    assert projects[requirement.name][1]["version"] in versions, (name, requirement)
                    assert "1.99.0" not in versions and "3.0.0" not in versions, (name, requirement)


ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "https://github.com/deepsense-ai/ragbits"


def workspace(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "bin"))
    from build_site import workspace_projects

    return workspace_projects()


def broken_link(url: str) -> bool:
    """Whether a link to our own site or repository names a page or path that is not in this tree."""
    if match := re.match(r"https://ragbits\.dev/([\w-]+)\.html", url):
        return not (ROOT / f"website/pages/{match[1]}.md").is_file()
    if match := re.match(rf"{REPOSITORY}/(?:tree|blob)/main/([^#?]+)", url):
        return not (ROOT / match[1]).exists()
    return False


def test_every_package_has_a_complete_pypi_page(monkeypatch):
    for name, (directory, project) in workspace(monkeypatch).items():
        assert project["description"].strip(), name
        assert project["keywords"], name
        urls = project["urls"]
        assert urls["Homepage"] == "https://ragbits.dev", name
        assert urls["Documentation"].startswith("https://ragbits.dev/"), name
        assert urls["Source"] == f"{REPOSITORY}/tree/main/{directory.relative_to(ROOT).as_posix()}", name
        assert urls["Issues"] == f"{REPOSITORY}/issues", name
        assert urls["Changelog"] == f"{REPOSITORY}/blob/main/CHANGELOG.md", name
        assert not [url for url in urls.values() if broken_link(url)], name

        classifiers = project["classifiers"]
        assert len(set(classifiers)) == len(classifiers), name
        assert "Development Status :: 4 - Beta" in classifiers, name
        # The license is an SPDX expression, which PyPI refuses beside a license classifier.
        assert project["license"] == "MIT", name
        assert not [item for item in classifiers if item.startswith("License ::")], name
        minors = [
            int(m[1]) for c in classifiers if (m := re.fullmatch(r"Programming Language :: Python :: 3\.(\d+)", c))
        ]
        assert project["requires-python"] == f">=3.{min(minors)}", name


def test_every_package_readme_reads_well_outside_the_repository(monkeypatch):
    # PyPI and npm render the README on their own page, where a relative link leads nowhere.
    readmes = [directory / project["readme"] for directory, project in workspace(monkeypatch).values()]
    readmes += ROOT.glob("channels/web/packages/*/README.md")
    readmes += ROOT.glob("extensions/*/src/rb2/*/ui/README.md")
    for path in readmes:
        text = path.read_text()
        # A title alone, or a title and one line, is not a description.
        assert len(text.split()) >= 30, path
        prose = re.sub(r"^(```|~~~).*?^\1", "", text, flags=re.MULTILINE | re.DOTALL)
        for target in re.findall(r"\]\(([^)\s]+)\)", prose):
            assert target.startswith(("https://", "#")), (path, target)
            assert not broken_link(target), (path, target)
