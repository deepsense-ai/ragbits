"""Release checks for the exact tarballs exercised by the npm consumer smoke test."""

import io
import json
import tarfile
from pathlib import Path

import pytest


@pytest.fixture
def release(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "bin"))
    import release_npm

    monkeypatch.setattr(release_npm, "PACKAGES", {"agui"})
    return release_npm


def test_release_versions(release):
    assert release.release_version("2.0.0rc1", "v2.0.0rc1") == ("2.0.0-rc.1", "next")
    assert release.release_version("2.0.0rc2", "v2.0.0rc2") == ("2.0.0-rc.2", "latest")
    assert release.release_version("2.0.0rc3", "v2.0.0rc3") == ("2.0.0-rc.3", "next")
    assert release.release_version("2.1.0", "v2.1.0") == ("2.1.0", "latest")
    with pytest.raises(ValueError, match="does not match"):
        release.release_version("2.0.0rc2", "v2.0.0rc1")
    for version in ("1.0.0", "2.0.0-rc.1", "2.0.0.dev1", "2.0.0rc01"):
        with pytest.raises(ValueError):
            release.release_version(version, "")


def pack(directory, *, extra=None, readme="# @ragbits/agui", **overrides):
    manifest = {
        "name": "@ragbits/agui",
        "version": "2.0.0-rc.1",
        "repository": {"url": "git+ssh://git@github.com/deepsense-ai/ragbits.git"},
        "publishConfig": {"access": "public"},
        **overrides,
    }
    files = {"package/package.json": json.dumps(manifest), "package/dist/index.js": "", "package/dist/index.d.ts": ""}
    if readme is not None:
        files["package/README.md"] = readme
    if extra:
        files[extra] = "unexpected"
    path = directory / "ragbits-agui-2.0.0-rc.1.tgz"
    with tarfile.open(path, "w:gz") as archive:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content.encode())
            archive.addfile(entry, io.BytesIO(content.encode()))
    return path


def test_complete_package_set(release, tmp_path):
    directory = tmp_path / "npm"
    directory.mkdir()
    with pytest.raises(ValueError, match="Missing"):
        release.check(directory, tmp_path / "scan", "2.0.0-rc.1")
    path = pack(directory, scripts={"build": "node build.mjs", "prepare": "node prepare.mjs"})
    matrix = release.check(directory, tmp_path / "scan", "2.0.0-rc.1")
    assert [item["file"] for item in matrix] == [path.name]
    assert (tmp_path / "scan/agui/package/dist/index.js.txt").is_file()
    (directory / "other.tgz").touch()
    with pytest.raises(ValueError, match="other.tgz"):
        release.check(directory, tmp_path / "scan", "2.0.0-rc.1")


@pytest.mark.parametrize(
    "change",
    [
        {"private": True},
        {"name": "@ragbits/api-client"},
        {"version": "2.0.0"},
        {"scripts": {"postinstall": "echo unexpected"}},
        {"publishConfig": {"access": "public", "registry": "https://example.org"}},
        {"peerDependencies": {"@ragbits/agui": "workspace:*"}},
        {"extra": "package/.npmrc"},
        {"extra": "package/NOTES.md"},
        {"extra": "package/dist/README.md"},
        {"readme": None},
        {"readme": "\n"},
        {"extra": "package/dist/../../escape.js"},
    ],
)
def test_reject_unsafe_tarball(release, tmp_path, change):
    directory = tmp_path / "npm"
    directory.mkdir()
    pack(directory, **change)
    with pytest.raises(ValueError):
        release.check(directory, tmp_path / "scan", "2.0.0-rc.1")


def test_every_npm_package_has_a_readme():
    root = Path(__file__).resolve().parents[1]
    manifests = [
        *root.glob("channels/web/packages/*/package.json"),
        *root.glob("extensions/*/src/rb2/*/ui/package.json"),
    ]
    assert manifests
    for manifest in manifests:
        name = json.loads(manifest.read_text())["name"]
        readme = manifest.with_name("README.md")
        assert readme.is_file() and readme.read_text().startswith(f"# {name}\n"), name
